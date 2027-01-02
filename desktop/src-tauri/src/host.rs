use crate::{
    admission, bootstrap,
    deployment::Newest,
    policy,
    record::{Entry, Record},
    recovery::{self, Failure, Fault, Holder, Life, Wait, World},
    windows,
};
use std::{
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{Receiver, RecvTimeoutError, SyncSender},
        Arc, Mutex, MutexGuard,
    },
    time::{Duration, Instant, SystemTime},
};
use tauri::{AppHandle, Manager};

pub enum Action {
    Activate(Option<String>),
    RefreshPresentation(String, SyncSender<Result<String, &'static str>>),
    Prepared(Result<crate::servicing::PreparedUpdate, &'static str>),
    Quit,
}
pub struct Host {
    pub admitted: AtomicBool,
    pub unlock_pending: AtomicBool,
    pub stopped: AtomicBool,
    pub quitting: AtomicBool,
    pub update_check_active: AtomicBool,
    /// For the waiting document's status line: the startup phase that the service last reported,
    /// and whether this start has included an update.
    pub start_phase: Mutex<(&'static str, bool)>,
    /// What the failure page shows while the program doesn't run.
    pub failure: Mutex<Option<Shown>>,
    pub record: Mutex<Record>,
    /// The page of the app from before a restart.
    pub return_to: Mutex<Option<url::Url>>,
    pub servicing_cancel: Mutex<Option<crate::servicing_handoff::Cancellation>>,
    pub engine_acquisition: Arc<crate::engine_acquisition::Owner>,
    pub release: Option<crate::deployment::DesktopRelease>,
    pub actions: SyncSender<Action>,
}

/// A failure with its place in the record. The page reads it and has no say in it.
#[derive(Clone, serde::Serialize)]
pub struct Shown {
    #[serde(flatten)]
    failure: Failure,
    #[serde(flatten)]
    entry: Entry,
    /// The letter of the drive with the saved data.
    drive: Option<char>,
    /// Where its newest version comes from.
    newest: &'static str,
}

#[derive(serde::Serialize)]
pub struct Details {
    version: String,
    entries: Vec<String>,
    failure: Option<Shown>,
}

fn lock<T>(value: &Mutex<T>) -> MutexGuard<'_, T> {
    value.lock().unwrap_or_else(|error| error.into_inner())
}

impl Host {
    pub fn activate(&self, journey: Option<String>) {
        let _ = self.actions.try_send(Action::Activate(journey));
    }

    /// Where a page of the admitted app goes next: to the unlock card, or back to the page from
    /// before a restart.
    pub fn destination(&self, document: &url::Url) -> Option<url::Url> {
        if !self.admitted.load(Ordering::SeqCst)
            || self.quitting.load(Ordering::SeqCst)
            || !policy::app_page(document)
        {
            return None;
        }
        let returning = lock(&self.return_to).take();
        if self.unlock_pending.swap(false, Ordering::SeqCst) {
            return policy::unlock_view(document);
        }
        returning
    }

    pub fn present_destination(&self, window: &tauri::WebviewWindow, document: &url::Url) {
        let unlock = self.unlock_pending.load(Ordering::SeqCst);
        if let Some(target) = self.destination(document) {
            if target != *document && window.navigate(target).is_err() {
                self.unlock_pending.store(unlock, Ordering::SeqCst);
            }
        }
    }

    /// The script that tells the waiting document the phase last recorded. The script checks for
    /// itself that it runs in that document. The phase is one of the supervisor's fixed names.
    /// It is shown and grants nothing.
    pub fn start_phase_script(&self) -> Option<String> {
        if self.admitted.load(Ordering::SeqCst) {
            return None;
        }
        let (phase, updated) = *lock(&self.start_phase);
        Some(format!(
            "if(['http://tauri.localhost/index.html','http://tauri.localhost/'].includes(location.href))\
             window.dispatchEvent(new CustomEvent('desktop-start-phase',{{detail:{{phase:'{phase}',updated:{updated}}}}}))"
        ))
    }

    /// Whether the window stands on the page of a failure.
    pub fn failed(&self) -> bool {
        lock(&self.failure).is_some()
    }

    pub fn details(&self) -> Details {
        let record = lock(&self.record);
        Details {
            version: record.version().to_owned(),
            entries: record.last(),
            failure: lock(&self.failure).clone(),
        }
    }

    pub fn newest(&self) -> Newest<'_> {
        Newest::of(self.release.as_ref())
    }

    pub fn quit(&self) {
        self.quitting.store(true, Ordering::SeqCst);
        self.engine_acquisition.request_stop();
        if let Some(cancel) = lock(&self.servicing_cancel).as_ref() {
            cancel.signal();
        }
        self.admitted.store(false, Ordering::SeqCst);
        let _ = self.actions.try_send(Action::Quit);
    }

    /// Stop the service inside the one event a Windows session end delivers.
    /// Returns whether the supervisor reported the stop within the limit.
    pub fn quit_and_wait(&self, limit: Duration) -> bool {
        if self.stopped.load(Ordering::SeqCst) {
            return true;
        }
        self.quit();
        let deadline = Instant::now() + limit;
        while !self.stopped.load(Ordering::SeqCst) {
            if Instant::now() >= deadline {
                return false;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        true
    }
}

/// Queue one refresh of the status line on the UI thread. The refresh reads the recorded phase
/// there, so refreshes run one after another with the latest phase, and the caller never waits
/// for the window.
pub fn refresh_start_phase(app: &AppHandle, state: &Arc<Host>) {
    let (handle, state) = (app.clone(), state.clone());
    let _ = app.run_on_main_thread(move || {
        if let (Some(window), Some(script)) =
            (handle.get_webview_window("main"), state.start_phase_script())
        {
            let _ = window.eval(script.as_str());
        }
    });
}

/// Windows allows five seconds for the answer to a session end.
pub const SESSION_END_LIMIT: Duration = Duration::from_secs(4);

fn observe_servicing(window: &tauri::WebviewWindow, code: &'static str) {
    if let Ok(handle) = window.hwnd() {
        windows::observe_servicing(handle.0 as _, code);
    }
}

const TURN: Duration = Duration::from_millis(100);
const UPDATE_INTERVAL: Duration = Duration::from_secs(6 * 60 * 60);

/// What the recovery loop acts on: the window, the program and the record.
struct Desk {
    app: AppHandle,
    state: Arc<Host>,
    receiver: Receiver<Action>,
    journey: Option<String>,
    image: PathBuf,
    data: PathBuf,
    /// The program's own word for its end.
    ended: Option<(Fault, Entry)>,
    exit: Option<u32>,
    admitted: Option<Instant>,
    /// When the program said that the saved messages are open.
    open: Option<Instant>,
    /// The shell's own page that the window was sent to last. None while the app has the window.
    page: Option<&'static str>,
    /// The entry of the failure that was written last.
    written: Option<(&'static str, Entry)>,
    /// No update check before this after an update that failed.
    updates_after: Option<Instant>,
}

/// Without this call the app shows its start page for ever.
#[deny(dead_code)]
pub fn supervise(
    app: AppHandle,
    state: Arc<Host>,
    receiver: Receiver<Action>,
    journey: Option<String>,
    image: PathBuf,
    data: PathBuf,
) {
    let mut desk = Desk {
        app: app.clone(),
        state: state.clone(),
        receiver,
        journey,
        image,
        data,
        ended: None,
        exit: None,
        admitted: None,
        open: None,
        page: Some(policy::START_PAGE),
        written: None,
        updates_after: None,
    };
    let end = recovery::keep_up(&mut desk);
    let acquisition_drained = state.engine_acquisition.drain();
    state.stopped.store(true, Ordering::SeqCst);
    app.exit(if !acquisition_drained {
        1
    } else if end == recovery::End::Serviced && !state.quitting.load(Ordering::SeqCst) {
        crate::handoff_contract::EXIT_FOR_SERVICING as i32
    } else {
        0
    });
}

impl World for Desk {
    fn now(&self) -> Instant {
        windows::awake_now()
    }

    fn live(&mut self, restart: usize) -> Life {
        if restart > 0 {
            lock(&self.state.record).seen(SystemTime::now(), "restarted", "-", restart);
        }
        (self.ended, self.exit, self.written) = (None, None, None);
        (self.admitted, self.open) = (None, None);
        let end = self.start().map_err(|code| {
            if let Some((fault, entry)) = self.ended.take() {
                self.written = Some((fault.code, entry));
                return fault;
            }
            self.entry(code);
            Fault::from(code)
        });
        Life {
            admitted: self.admitted,
            open: self.open,
            end,
        }
    }

    fn holder(&mut self) -> Option<Holder> {
        windows::port_holder(&self.image)
    }

    fn missing(&mut self, needs: u64) -> u64 {
        windows::missing_room(&self.data, needs)
    }

    fn wait(&mut self, time: Duration) -> Wait {
        let end = windows::awake_now() + time;
        loop {
            if self.state.quitting.load(Ordering::SeqCst) {
                return Wait::Quit;
            }
            let left = end.saturating_duration_since(windows::awake_now());
            match self.receiver.recv_timeout(left.min(TURN)) {
                Ok(Action::Activate(None)) => return Wait::Opened,
                // A link only says where to go once the program runs again.
                Ok(Action::Activate(Some(journey))) => self.follow(journey),
                Ok(Action::RefreshPresentation(_, reply)) => {
                    let _ = reply.try_send(Err("desktop_admission_required"));
                }
                Ok(Action::Prepared(_)) => (),
                Ok(Action::Quit) | Err(RecvTimeoutError::Disconnected) => {
                    self.state.quit();
                    return Wait::Quit;
                }
                Err(RecvTimeoutError::Timeout) if left.is_zero() => return Wait::Over,
                Err(RecvTimeoutError::Timeout) => (),
            }
        }
    }

    fn stand(&mut self, failure: Option<Failure>) {
        let Some(failure) = failure else {
            *lock(&self.state.failure) = None;
            *lock(&self.state.start_phase) = ("starting", false);
            self.show(policy::START_PAGE);
            refresh_start_phase(&self.app, &self.state);
            return;
        };
        let entry = self.entry(failure.code);
        let shown = Shown {
            failure,
            entry,
            drive: drive(&self.data),
            newest: self.state.newest().name(),
        };
        if lock(&self.state.failure).replace(shown).is_none() {
            // The app was opened before this page was there, so that wasn't an answer to it.
            while self.wait(Duration::ZERO) == Wait::Opened {}
            self.show(policy::FAILURE_PAGE);
            if let Some(window) = self.window() {
                let _ = window.show();
            }
        } else if let Some(window) = self.window() {
            let _ = window.eval("window.dispatchEvent(new Event('desktop-failure'))");
        }
    }

    fn install(&mut self, code: &'static str) {
        let parent = self
            .window()
            .and_then(|window| {
                let _ = window.show();
                window.hwnd().ok()
            })
            .map_or(std::ptr::null_mut(), |handle| handle.0 as _);
        crate::prerequisite::show_failure(code, self.state.newest(), parent);
        self.state.quit();
    }
}

impl Desk {
    fn window(&self) -> Option<tauri::WebviewWindow> {
        self.app.get_webview_window("main")
    }

    /// Show one of the shell's own pages, and remember the page of the app that it replaces.
    fn show(&mut self, page: &'static str) {
        if self.page == Some(page) {
            return;
        }
        let Some(window) = self.window() else { return };
        self.page = Some(page);
        if let Some(current) = window.url().ok().filter(policy::app_page) {
            *lock(&self.state.return_to) = Some(current);
        }
        let _ = window.navigate(page.parse().expect("fixed URL"));
    }

    fn follow(&mut self, journey: String) {
        self.journey = Some(journey);
        *lock(&self.state.return_to) = None;
    }

    /// The record's entry for this failure, written once for as long as it lasts.
    fn entry(&mut self, code: &'static str) -> Entry {
        if let Some((written, entry)) = &self.written {
            if *written == code {
                return entry.clone();
            }
        }
        let detail = self
            .exit
            .take()
            .map_or("-".to_owned(), |code| format!("exit_{code}"));
        let entry = lock(&self.state.record).seen(SystemTime::now(), code, &detail, 1);
        self.written = Some((code, entry.clone()));
        entry
    }

    /// Write down what the program has reported, and when it had opened the saved messages.
    fn hear(&mut self, brain: &mut windows::Brain) {
        for report in brain.reports().unwrap_or_default() {
            let entry = lock(&self.state.record).reported(SystemTime::now(), &report);
            if let (true, None, Some((code, _))) =
                (report.ends, &self.ended, recovery::known(&report.code))
            {
                let needs = report.needs;
                self.ended = Some((Fault { code, needs }, entry));
            }
        }
        if brain.opened() && self.open.is_none() {
            self.open = Some(windows::awake_now());
        }
    }

    fn start(&mut self) -> Result<recovery::End, &'static str> {
        if self.state.quitting.load(Ordering::SeqCst) {
            return Ok(recovery::End::Quit);
        }
        if !self.image.is_file() {
            return Err("invalid_installation");
        }
        // Repeat on replacement too: never adopt or terminate a stranger.
        if windows::port_taken()? {
            return Err("port_conflict");
        }
        let state = self.state.clone();
        let secret = admission::launcher_secret()?;
        let mut lease = policy::AdmissionLease::new(
            windows::Brain::start(&self.image, &self.data, &secret)?,
            &state.admitted,
        );
        let end = self.run(&mut lease.backend, &secret);
        if end.is_err() {
            self.hear(&mut lease.backend);
        }
        end
    }

    fn run(
        &mut self,
        brain: &mut windows::Brain,
        secret: &str,
    ) -> Result<recovery::End, &'static str> {
        let state = self.state.clone();
        let sid = windows::current_sid()?;
        let mut startup = bootstrap::Supervisor::new(windows::awake_now());
        let mut shown = ("", false);
        loop {
            if state.quitting.load(Ordering::SeqCst) {
                brain.stop();
                return Ok(recovery::End::Quit);
            }
            let (bytes, closed) = brain.bootstrap_bytes()?;
            self.hear(brain);
            startup.receive(&bytes, windows::awake_now())?;
            if startup.display() != shown {
                shown = startup.display();
                *lock(&state.start_phase) = shown;
                refresh_start_phase(&self.app, &state);
            }
            if let Some(code) = brain.exit_code()? {
                self.exit = Some(code);
                return Err("child_start_failed");
            }
            if closed && !startup.ready() {
                return Err("child_status_closed");
            }
            if policy::verify_listener(&windows::listeners()?, brain.pid, &self.image, &sid)? {
                if startup.ready() {
                    break;
                }
                return Err("child_listener_before_validation");
            }
            startup.check_deadline(windows::awake_now())?;
            std::thread::sleep(TURN);
        }
        let target = admission::first_entry(&mut self.journey, |journey| {
            admission::entry(secret, journey)
        })?;
        if brain.exit_code()?.is_some()
            || !policy::verify_listener(&windows::listeners()?, brain.pid, &self.image, &sid)?
        {
            return Err("child_unavailable");
        }
        state.admitted.store(true, Ordering::SeqCst);
        self.admitted = Some(windows::awake_now());
        crate::servicing_handoff::admitted(&self.data)?;
        crate::engine_acquisition_broker::admitted_servicing();
        let window = self.window().ok_or("window_unavailable")?;
        self.page = None;
        window.navigate(target).map_err(|_| "window_unavailable")?;
        let mut next_check = Instant::now() + Duration::from_secs(15);
        if let Some(after) = self.updates_after.take() {
            next_check = next_check.max(after);
            self.updates_after = Some(after);
        }
        loop {
            if state.quitting.load(Ordering::SeqCst) {
                state.admitted.store(false, Ordering::SeqCst);
                brain.stop();
                return Ok(recovery::End::Quit);
            }
            self.hear(brain);
            let mut exit = brain.exit_code()?;
            if exit.is_none() {
                let listener = windows::listeners()
                    .and_then(|rows| policy::verify_listener(&rows, brain.pid, &self.image, &sid));
                if listener != Ok(true) {
                    // Shutdown closes the socket before the process signals. Revoke
                    // authority now, then observe the actual exit within the same
                    // bounded grace period used by ordinary owned-child shutdown.
                    state.admitted.store(false, Ordering::SeqCst);
                    self.show(policy::START_PAGE);
                    exit = brain.wait_for_exit(Duration::from_secs(15), &state.quitting)?;
                    if state.quitting.load(Ordering::SeqCst) {
                        brain.stop();
                        return Ok(recovery::End::Quit);
                    }
                    if exit.is_none() {
                        return Err(listener.err().unwrap_or("listener_lost"));
                    }
                }
            }
            if let Some(code) = exit {
                state.admitted.store(false, Ordering::SeqCst);
                self.exit = Some(code);
                return recovery::ended(code, self.data.join("runtime.env").is_file());
            }
            if Instant::now() >= next_check {
                let started = prepare_update(&state);
                if started && matches!(state.newest(), Newest::Address(_)) {
                    observe_servicing(&window, "prepare_started");
                }
                next_check = Instant::now()
                    + if started {
                        UPDATE_INTERVAL
                    } else {
                        Duration::from_secs(10)
                    };
            }
            match self.receiver.recv_timeout(TURN) {
                Ok(Action::Prepared(Ok(update))) => {
                    if state.engine_acquisition.busy() {
                        continue;
                    }
                    if state
                        .update_check_active
                        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
                        .is_err()
                    {
                        continue;
                    }
                    let _exclusive = crate::UpdateCheckGuard(state.clone());
                    let Some(release) = state.release.as_ref() else {
                        continue;
                    };
                    if state.quitting.load(Ordering::SeqCst) {
                        continue;
                    }
                    let cancel = match crate::servicing_handoff::Cancellation::new() {
                        Ok(value) => value,
                        Err(reason) => {
                            observe_servicing(&window, reason);
                            continue;
                        }
                    };
                    {
                        let mut signal = lock(&state.servicing_cancel);
                        if state.quitting.load(Ordering::SeqCst) {
                            continue;
                        }
                        *signal = Some(cancel.clone());
                    }
                    let mut receipt = match startup.shutdown_receipt() {
                        Ok(value) => value,
                        Err(reason) => {
                            observe_servicing(&window, reason);
                            continue;
                        }
                    };
                    let mut pending =
                        match crate::servicing_handoff::start(&self.data, release, &update, cancel)
                        {
                            Ok(value) => value,
                            Err(reason) => {
                                observe_servicing(&window, reason);
                                continue;
                            }
                        };
                    state.admitted.store(false, Ordering::SeqCst);
                    observe_servicing(&window, "draining");
                    self.show(policy::START_PAGE);
                    let drained = brain.stop_for_servicing(
                        &mut receipt,
                        Duration::from_secs(90),
                        &state.quitting,
                    );
                    match drained {
                        Ok(true) if !state.quitting.load(Ordering::SeqCst) => {
                            match pending.commit() {
                                Ok(()) => {
                                    observe_servicing(&window, "committed");
                                    return Ok(recovery::End::Serviced);
                                }
                                Err(reason) => observe_servicing(&window, reason),
                            }
                        }
                        Err(reason) => observe_servicing(&window, reason),
                        _ => observe_servicing(&window, "servicing_cancelled"),
                    }
                    // The helper never got its word to begin, and this takes it back for good.
                    drop(pending);
                    self.updates_after = Some(Instant::now() + UPDATE_INTERVAL);
                    return self.after_refused_servicing(brain);
                }
                Ok(Action::Prepared(Err(reason))) => observe_servicing(&window, reason),
                Ok(Action::RefreshPresentation(generation, reply)) => {
                    let result = if state.admitted.load(Ordering::SeqCst) {
                        admission::refresh(secret, &generation)
                    } else {
                        Err("desktop_admission_required")
                    };
                    let _ = reply.try_send(result);
                }
                Ok(Action::Quit) => {
                    state.quit();
                }
                Ok(Action::Activate(next)) => {
                    let document = window.url().map_err(|_| "window_unavailable")?;
                    if document.path() != "/onboarding" && (next.is_none() || next == self.journey)
                    {
                        continue;
                    }
                    // Opening the app again never ends a program that is slow to answer.
                    let Ok(current) =
                        admission::presentation_current(secret, &document, next.as_deref())
                    else {
                        continue;
                    };
                    if !current {
                        let Ok(target) = admission::entry(secret, next.as_deref()) else {
                            continue;
                        };
                        // A stale/different locator cannot stop an active backend.
                        if let Some(code) = brain.exit_code()? {
                            self.exit = Some(code);
                            return Err("child_stopped");
                        }
                        window.navigate(target).map_err(|_| "window_unavailable")?;
                        self.journey = None;
                    }
                    if let Some(next) = next {
                        self.follow(next);
                    }
                }
                Err(RecvTimeoutError::Timeout) => {}
                Err(_) => {
                    state.quit();
                }
            }
        }
    }

    /// Retain the owned Brain and Job Object on refusal. A servicing deadline never becomes
    /// forced cleanup or normal admission. The program starts again once it has ended by itself.
    fn after_refused_servicing(
        &mut self,
        brain: &mut windows::Brain,
    ) -> Result<recovery::End, &'static str> {
        while brain.exit_code()?.is_none() || !brain.drained()? {
            if !self.state.failed() {
                self.stand(Some(Failure::new(
                    recovery::Page::Start,
                    "servicing_failed",
                )));
            }
            let end = match self.wait(TURN) {
                Wait::Over => continue,
                Wait::Opened => recovery::End::Opened,
                Wait::Quit => recovery::End::Quit,
            };
            brain.stop();
            return Ok(end);
        }
        if self.state.quitting.load(Ordering::SeqCst) {
            return Ok(recovery::End::Quit);
        }
        Err("servicing_failed")
    }
}

fn drive(data: &std::path::Path) -> Option<char> {
    use std::path::{Component, Prefix};
    match data.components().next()? {
        Component::Prefix(prefix) => match prefix.kind() {
            Prefix::Disk(letter) | Prefix::VerbatimDisk(letter) => {
                Some((letter as char).to_ascii_uppercase())
            }
            _ => None,
        },
        _ => None,
    }
}

fn prepare_update(state: &Arc<Host>) -> bool {
    if state.engine_acquisition.busy() {
        return false;
    }
    let Some(release) = state
        .release
        .as_ref()
        .filter(|value| value.update_owner == "direct-appinstaller")
    else {
        return true;
    };
    if state
        .update_check_active
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return false;
    }
    struct Check(Arc<Host>);
    impl Drop for Check {
        fn drop(&mut self) {
            self.0.update_check_active.store(false, Ordering::SeqCst);
        }
    }
    let owner = state.clone();
    let release = release.clone();
    std::thread::spawn(move || {
        let _check = Check(owner.clone());
        if owner.admitted.load(Ordering::SeqCst) && !owner.quitting.load(Ordering::SeqCst) {
            crate::engine_acquisition_broker::admitted_servicing();
        }
        let result = crate::servicing::prepare_direct(&release, || {
            owner.quitting.load(Ordering::SeqCst) || !owner.admitted.load(Ordering::SeqCst)
        });
        let _ = owner.actions.try_send(Action::Prepared(result));
    });
    true
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use std::sync::mpsc::{sync_channel, TryRecvError};

    /// A desk without a window, and `brain-fixture` as the program. Each line of `plan` tells one
    /// start what to do. The port has to be free.
    fn desk(plan: &str) -> (tauri::App, Desk) {
        let name = format!("ofca-desk-{}", admission::launcher_secret().unwrap());
        let data = std::env::temp_dir().join(name);
        std::fs::create_dir(&data).unwrap();
        let data = policy::safe_data_path(&data).unwrap();
        std::fs::write(data.join("plan"), plan).unwrap();
        let image = std::env::current_exe().unwrap();
        let image = image.ancestors().nth(2).unwrap().join("brain-fixture.exe");
        let (mut state, receiver) = startup_owner();
        state.record = Mutex::new(Record::open(&data, "1.0.13.0", SystemTime::now()));
        let app = tauri::Builder::default()
            .any_thread()
            .build(tauri::generate_context!())
            .unwrap();
        let desk = Desk {
            app: app.handle().clone(),
            state: Arc::new(state),
            receiver,
            journey: None,
            image: image.canonicalize().expect("the fixture is built"),
            data,
            ended: None,
            exit: None,
            admitted: None,
            open: None,
            page: Some(policy::START_PAGE),
            written: None,
            updates_after: None,
        };
        (app, desk)
    }

    #[test]
    fn a_refused_link_is_dropped_within_one_run_that_then_hears_of_her_messages() {
        let (_app, mut desk) = desk("serves\nserves\nserves and never opens");
        let (data, link) = (desk.data.clone(), Some("link".to_owned()));
        desk.journey = link.clone();
        // The program refuses every link. Without a window the run ends after the admission.
        let life = desk.live(0);
        assert_eq!(life.end, Err("window_unavailable".into()));
        assert!(life.admitted.is_some() && life.open.is_some());
        assert_eq!(desk.journey, None);
        // The next start takes nothing over from this one.
        assert!(desk.live(0).open.is_some());
        let life = desk.live(0);
        assert!(life.admitted.is_some() && life.open.is_none());
        assert_eq!(std::fs::read(data.join("starts")).unwrap().len(), 3);
        let asked = std::fs::read_to_string(data.join("asked")).unwrap();
        assert_eq!(asked, "refused\nadmitted\nadmitted\nadmitted\n");
        std::fs::remove_dir_all(data).unwrap();
    }

    #[test]
    fn the_program_s_last_report_gives_the_reason_for_an_end_that_the_shell_saw_first() {
        let (_app, mut desk) = desk("serves and reports");
        // The report comes with the admission, and without a window the run ends right after that.
        let life = desk.live(0);
        assert!(life.admitted.is_some());
        assert_eq!(life.end, Err("saved_data_newer".into()));
        std::fs::remove_dir_all(&desk.data).unwrap();
    }

    #[test]
    fn the_supervisor_starts_the_program_again_and_shows_the_reason_it_gives() {
        let (_app, desk) = desk("ends\nreports");
        let (state, data) = (desk.state.clone(), desk.data.clone());
        let supervisor = std::thread::spawn(move || {
            supervise(
                desk.app,
                desk.state,
                desk.receiver,
                desk.journey,
                desk.image,
                desk.data,
            )
        });
        let deadline = Instant::now() + Duration::from_secs(60);
        while !state.failed() {
            assert!(Instant::now() < deadline, "no page for the program's end");
            std::thread::sleep(TURN);
        }
        let shown = state.details();
        let failure = shown.failure.unwrap().failure;
        assert_eq!(
            failure,
            Failure::new(recovery::Page::Newer, "saved_data_newer")
        );
        let entries = shown.entries.join("\n");
        let at = |word: &str| {
            entries
                .find(word)
                .unwrap_or_else(|| panic!("{word}: {entries}"))
        };
        assert!(at("child_start_failed") < at("restarted"));
        assert!(at("exit_3") < at("restarted"));
        assert!(at("restarted") < at("saved_data_newer"));
        assert!(!state.stopped.load(Ordering::SeqCst));
        state.quit();
        supervisor.join().unwrap();
        assert!(state.stopped.load(Ordering::SeqCst));
        assert_eq!(std::fs::read(data.join("starts")).unwrap().len(), 2);
        std::fs::remove_dir_all(data).unwrap();
    }

    #[test]
    fn unlock_waits_for_the_admitted_app_then_opens_the_card_once() {
        let (state, _) = startup_owner();
        let dashboard: url::Url = format!("{}/", policy::ORIGIN).parse().unwrap();
        state.unlock_pending.store(true, Ordering::SeqCst);
        assert!(state.destination(&dashboard).is_none());
        state.admitted.store(true, Ordering::SeqCst);
        for url in ["http://tauri.localhost/index.html", "https://example.test/",
                    "http://bridge.localhost:17871/onboarding#presentation=fixture"] {
            assert!(state.destination(&url.parse().unwrap()).is_none());
        }
        *lock(&state.return_to) = Some(format!("{}/settings", policy::ORIGIN).parse().unwrap());
        assert_eq!(
            state.destination(&dashboard).unwrap().as_str(),
            "http://bridge.localhost:17871/analytics#unlock"
        );
        assert!(
            state.destination(&dashboard).is_none(),
            "the card came first, and nothing follows it"
        );
    }

    #[test]
    fn a_restart_ends_on_the_page_that_was_open() {
        let (state, _) = startup_owner();
        let page =
            |path: &str| -> url::Url { format!("{}{path}", policy::ORIGIN).parse().unwrap() };
        let inbox = page("/inbox?conversation=last#messages");
        *lock(&state.return_to) = Some(inbox.clone());
        assert!(
            state.destination(&page("/")).is_none(),
            "the new program isn't admitted yet"
        );
        state.admitted.store(true, Ordering::SeqCst);
        // Signing in comes first when it is needed, and the page waits for it.
        assert!(state
            .destination(&page("/onboarding#presentation=fixture"))
            .is_none());
        assert_eq!(state.destination(&page("/")), Some(inbox));
        assert!(state.destination(&page("/")).is_none(), "once");
    }

    #[test]
    fn the_phase_script_reads_the_latest_phase_and_checks_its_own_document() {
        let (state, _) = startup_owner();
        *state.start_phase.lock().unwrap() = ("migrating", true);
        *state.start_phase.lock().unwrap() = ("validating", true);
        // A refresh queued for an earlier phase tells the latest one, also to a document that loads later.
        assert_eq!(
            state.start_phase_script().unwrap(),
            "if(['http://tauri.localhost/index.html','http://tauri.localhost/'].includes(location.href))\
             window.dispatchEvent(new CustomEvent('desktop-start-phase',{detail:{phase:'validating',updated:true}}))"
        );
        state.admitted.store(true, Ordering::SeqCst);
        assert!(state.start_phase_script().is_none());
    }

    pub(crate) fn startup_owner() -> (Host, Receiver<Action>) {
        let (actions, receiver) = sync_channel(8);
        let state = Host {
            admitted: AtomicBool::new(false),
            unlock_pending: AtomicBool::new(false),
            stopped: AtomicBool::new(false),
            quitting: AtomicBool::new(false),
            update_check_active: AtomicBool::new(false),
            start_phase: Mutex::new(("starting", false)),
            failure: Mutex::new(None),
            record: Mutex::new(Record::open(
                &std::env::temp_dir().join("ofca-no-such-data-folder"),
                "1.0.13.0",
                SystemTime::now(),
            )),
            return_to: Mutex::new(None),
            servicing_cancel: Mutex::new(None),
            engine_acquisition: crate::engine_acquisition::Owner::new(PathBuf::new()),
            release: None,
            actions,
        };
        (state, receiver)
    }

    #[test]
    fn session_end_waits_for_the_supervisor_and_never_past_its_limit() {
        let (state, receiver) = startup_owner();
        let state = Arc::new(state);
        let supervisor = state.clone();
        let stopping = std::thread::spawn(move || {
            assert!(matches!(receiver.recv(), Ok(Action::Quit)));
            std::thread::sleep(Duration::from_millis(200));
            supervisor.stopped.store(true, Ordering::SeqCst);
        });
        let started = Instant::now();
        assert!(state.quit_and_wait(Duration::from_secs(30)));
        assert!(started.elapsed() >= Duration::from_millis(200));
        assert!(started.elapsed() < Duration::from_secs(30));
        stopping.join().unwrap();
        assert!(SESSION_END_LIMIT < Duration::from_secs(5));

        // A stopped service is not asked again.
        state.quitting.store(false, Ordering::SeqCst);
        assert!(state.quit_and_wait(Duration::ZERO));
        assert!(!state.quitting.load(Ordering::SeqCst));

        let (unanswered, _receiver) = startup_owner();
        let started = Instant::now();
        assert!(!unanswered.quit_and_wait(Duration::from_millis(300)));
        assert!(started.elapsed() >= Duration::from_millis(300));
        assert!(started.elapsed() < Duration::from_secs(4));
        assert!(unanswered.quitting.load(Ordering::SeqCst));
    }

    fn shown(failure: Failure) -> Shown {
        let entry = Entry {
            time: "2027-01-02T08:01:22Z".into(),
            reference: "4f2a9c01".into(),
        };
        Shown {
            failure,
            entry,
            drive: Some('D'),
            newest: "store",
        }
    }

    #[test]
    fn closing_the_window_hides_it_unless_it_stands_on_a_failure() {
        let (state, receiver) = startup_owner();
        assert!(crate::frame::close_or_hide(&state, || Ok(true)).unwrap());
        assert!(matches!(receiver.try_recv(), Err(TryRecvError::Empty)));
        *lock(&state.failure) = Some(shown(Failure::new(
            recovery::Page::Saved,
            "messages_unreadable",
        )));
        let hide = || panic!("nothing runs behind a failure page, so closing it ends the app");
        assert!(!crate::frame::close_or_hide(&state, hide).unwrap());
        assert!(state.quitting.load(Ordering::SeqCst));
        assert!(!state.stopped.load(Ordering::SeqCst));
        assert!(matches!(receiver.try_recv(), Ok(Action::Quit)));
    }

    #[test]
    fn the_details_hold_the_failure_the_version_and_the_last_entries() {
        let (state, _) = startup_owner();
        let entry = lock(&state.record).seen(SystemTime::now(), "child_stopped", "exit_1", 1);
        let details = serde_json::to_value(state.details()).unwrap();
        assert_eq!(details["version"], "1.0.13.0");
        assert!(details["entries"][0]
            .as_str()
            .unwrap()
            .ends_with(&entry.reference));
        assert!(details["failure"].is_null());
        let failure = Failure {
            size: Some("3 GB".into()),
            ..Failure::new(recovery::Page::Room, "upgrade_space_insufficient")
        };
        *lock(&state.failure) = Some(shown(failure));
        assert_eq!(
            serde_json::to_value(state.details()).unwrap()["failure"],
            serde_json::json!({"page": "room", "code": "upgrade_space_insufficient", "size": "3 GB",
                "time": "2027-01-02T08:01:22Z", "ref": "4f2a9c01", "drive": "D", "newest": "store"})
        );
    }

    #[test]
    fn the_drive_is_the_one_with_the_saved_data() {
        for (path, letter) in [
            ("d:\\Data", Some('D')),
            ("\\\\?\\E:\\Data", Some('E')),
            ("Data", None),
        ] {
            assert_eq!(drive(std::path::Path::new(path)), letter);
        }
    }
}
