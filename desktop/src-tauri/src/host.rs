use crate::{
    admission, bootstrap,
    policy::{self, RestartPolicy},
    windows,
};
use std::{
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{Receiver, SyncSender},
        Arc, Mutex,
    },
    time::{Duration, Instant},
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
    pub retained_recovery: AtomicBool,
    pub unlock_pending: AtomicBool,
    pub stopped: AtomicBool,
    pub quitting: AtomicBool,
    pub update_check_active: AtomicBool,
    /// For the waiting document's status line: the startup phase that the service last reported,
    /// and whether this start has included an update.
    pub start_phase: Mutex<(&'static str, bool)>,
    pub servicing_cancel: Mutex<Option<crate::servicing_handoff::Cancellation>>,
    pub engine_acquisition: Arc<crate::engine_acquisition::Owner>,
    pub release: Option<crate::deployment::DesktopRelease>,
    pub actions: SyncSender<Action>,
}

impl Host {
    pub fn activate(&self, journey: Option<String>) {
        if !self.retained_recovery.load(Ordering::SeqCst) {
            let _ = self.actions.try_send(Action::Activate(journey));
        }
    }

    pub fn unlock_destination(&self, document: &url::Url) -> Option<url::Url> {
        if !self.admitted.load(Ordering::SeqCst) || self.retained_recovery.load(Ordering::SeqCst)
            || self.quitting.load(Ordering::SeqCst) {
            return None;
        }
        let target = policy::unlock_view(document)?;
        self.unlock_pending.swap(false, Ordering::SeqCst).then_some(target)
    }

    pub fn present_unlock(&self, window: &tauri::WebviewWindow, document: &url::Url) {
        if let Some(target) = self.unlock_destination(document) {
            if target != *document && window.navigate(target).is_err() {
                self.unlock_pending.store(true, Ordering::SeqCst);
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
        let (phase, updated) = *self
            .start_phase
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        Some(format!(
            "if(['http://tauri.localhost/index.html','http://tauri.localhost/'].includes(location.href))\
             window.dispatchEvent(new CustomEvent('desktop-start-phase',{{detail:{{phase:'{phase}',updated:{updated}}}}}))"
        ))
    }

    fn startup_failure_document(&self, reason: &'static str) -> &'static str {
        if reason == "child_recovery_required" && !self.admitted.load(Ordering::SeqCst) {
            self.retained_recovery.store(true, Ordering::SeqCst);
            policy::failure_document(reason)
        } else {
            policy::failure_document("child_unavailable")
        }
    }

    pub fn close_retained_recovery(&self, label: &str, url: &url::Url) -> bool {
        if label == "main"
            && self.retained_recovery.load(Ordering::SeqCst)
            && !self.admitted.load(Ordering::SeqCst)
            && policy::retained_recovery_document(url)
        {
            self.quit();
            return true;
        }
        false
    }

    pub fn quit(&self) {
        self.quitting.store(true, Ordering::SeqCst);
        self.engine_acquisition.request_stop();
        if let Some(cancel) = self
            .servicing_cancel
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .as_ref()
        {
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

fn unavailable(app: &AppHandle, state: &Host, document: &'static str) {
    state.admitted.store(false, Ordering::SeqCst);
    state.engine_acquisition.request_stop();
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.navigate(document.parse().expect("fixed URL"));
        let _ = window.show();
    }
}

fn observe_servicing(window: &tauri::WebviewWindow, code: &'static str) {
    if let Ok(handle) = window.hwnd() {
        windows::observe_servicing(handle.0 as _, code);
    }
}

pub fn supervise(
    app: AppHandle,
    state: Arc<Host>,
    receiver: Receiver<Action>,
    journey: Option<String>,
    image: PathBuf,
    data: PathBuf,
) {
    match run(&app, &state, &receiver, journey, &image, &data) {
        Ok(true) => {
            let acquisition_drained = state.engine_acquisition.drain();
            state.stopped.store(true, Ordering::SeqCst);
            app.exit(if !acquisition_drained {
                1
            } else if state.quitting.load(Ordering::SeqCst) {
                0
            } else {
                crate::handoff_contract::EXIT_FOR_SERVICING as i32
            });
            return;
        }
        Err(reason) => {
            let document = state.startup_failure_document(reason);
            unavailable(&app, &state, document);
        }
        Ok(false) => (),
    }
    let acquisition_drained = state.engine_acquisition.drain();
    // Failure is stable until the user quits. App links never start a crash loop.
    while !state.quitting.load(Ordering::SeqCst) {
        if matches!(
            receiver.recv_timeout(Duration::from_millis(100)),
            Ok(Action::Quit)
        ) {
            break;
        }
    }
    state.stopped.store(true, Ordering::SeqCst);
    app.exit(if acquisition_drained { 0 } else { 1 });
}

fn run(
    app: &AppHandle,
    state: &Arc<Host>,
    receiver: &Receiver<Action>,
    mut journey: Option<String>,
    image: &std::path::Path,
    data: &std::path::Path,
) -> Result<bool, &'static str> {
    let sid = windows::current_sid()?;
    let mut restart = RestartPolicy::default();
    loop {
        if state.quitting.load(Ordering::SeqCst) {
            return Ok(false);
        }
        // Repeat on replacement too: never adopt or terminate a stranger.
        if !windows::listeners()?.is_empty() {
            return Err("port_conflict");
        }
        let secret = admission::launcher_secret()?;
        let mut admission = policy::AdmissionLease::new(
            windows::Brain::start(image, data, &secret)?,
            &state.admitted,
        );
        let brain = &mut admission.backend;
        let mut startup = bootstrap::Supervisor::new(Instant::now());
        let mut shown = ("", false);
        loop {
            if state.quitting.load(Ordering::SeqCst) {
                brain.stop();
                return Ok(false);
            }
            let (bytes, closed) = brain.bootstrap_bytes()?;
            startup.receive(&bytes, Instant::now())?;
            if startup.display() != shown {
                shown = startup.display();
                *state
                    .start_phase
                    .lock()
                    .unwrap_or_else(|error| error.into_inner()) = shown;
                refresh_start_phase(app, state);
            }
            if let Some(code) = brain.exit_code()? {
                return Err(bootstrap::startup_exit_error(code));
            }
            if closed && !startup.ready() {
                return Err("child_status_closed");
            }
            if policy::verify_listener(&windows::listeners()?, brain.pid, image, &sid)? {
                if startup.ready() {
                    break;
                }
                return Err("child_listener_before_validation");
            }
            startup.check_deadline(Instant::now())?;
            std::thread::sleep(Duration::from_millis(100));
        }
        let target = admission::entry(&secret, journey.as_deref())?;
        if brain.exit_code()?.is_some()
            || !policy::verify_listener(&windows::listeners()?, brain.pid, image, &sid)?
        {
            return Err("child_unavailable");
        }
        state.admitted.store(true, Ordering::SeqCst);
        crate::servicing_handoff::admitted(data)?;
        crate::engine_acquisition_broker::admitted_servicing();
        let window = app.get_webview_window("main").ok_or("window_unavailable")?;
        window.navigate(target).map_err(|_| "window_unavailable")?;
        let mut next_check = Instant::now() + Duration::from_secs(15);
        loop {
            if state.quitting.load(Ordering::SeqCst) {
                restart.quit();
                state.admitted.store(false, Ordering::SeqCst);
                brain.stop();
                return Ok(false);
            }
            let mut exit = brain.exit_code()?;
            if exit.is_none() {
                let listener = windows::listeners()
                    .and_then(|rows| policy::verify_listener(&rows, brain.pid, image, &sid));
                if listener != Ok(true) {
                    // Shutdown closes the socket before the process signals. Revoke
                    // authority now, then observe the actual exit within the same
                    // bounded grace period used by ordinary owned-child shutdown.
                    state.admitted.store(false, Ordering::SeqCst);
                    window
                        .navigate(
                            "http://tauri.localhost/index.html"
                                .parse()
                                .expect("fixed URL"),
                        )
                        .map_err(|_| "window_unavailable")?;
                    exit = brain.wait_for_exit(Duration::from_secs(15), &state.quitting)?;
                    if state.quitting.load(Ordering::SeqCst) {
                        restart.quit();
                        brain.stop();
                        return Ok(false);
                    }
                    if exit.is_none() {
                        return Err(listener.err().unwrap_or("listener_lost"));
                    }
                }
            }
            if let Some(code) = exit {
                state.admitted.store(false, Ordering::SeqCst);
                if restart.should_restart(code, data.join("runtime.env").is_file()) {
                    window
                        .navigate(
                            "http://tauri.localhost/index.html"
                                .parse()
                                .expect("fixed URL"),
                        )
                        .map_err(|_| "window_unavailable")?;
                    break;
                }
                return Err("child_stopped");
            }
            if Instant::now() >= next_check {
                let started = prepare_update(state);
                if started
                    && state
                        .release
                        .as_ref()
                        .is_some_and(|release| release.update_owner == "direct-appinstaller")
                {
                    observe_servicing(&window, "prepare_started");
                }
                next_check = Instant::now()
                    + if started {
                        Duration::from_secs(6 * 60 * 60)
                    } else {
                        Duration::from_secs(10)
                    };
            }
            match receiver.recv_timeout(Duration::from_millis(100)) {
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
                        let mut signal = state
                            .servicing_cancel
                            .lock()
                            .unwrap_or_else(|error| error.into_inner());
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
                        match crate::servicing_handoff::start(data, release, &update, cancel) {
                            Ok(value) => value,
                            Err(reason) => {
                                observe_servicing(&window, reason);
                                continue;
                            }
                        };
                    state.admitted.store(false, Ordering::SeqCst);
                    observe_servicing(&window, "draining");
                    let _ = window.navigate(
                        "http://tauri.localhost/index.html"
                            .parse()
                            .expect("fixed URL"),
                    );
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
                                    return Ok(true);
                                }
                                Err(reason) => observe_servicing(&window, reason),
                            }
                        }
                        Err(reason) => observe_servicing(&window, reason),
                        _ => observe_servicing(&window, "servicing_cancelled"),
                    }
                    drop(pending);
                    unavailable(app, state, policy::failure_document("servicing_failed"));
                    // Retain the owned Brain and Job Object on refusal. A servicing
                    // deadline never becomes forced cleanup or normal admission.
                    while !state.quitting.load(Ordering::SeqCst) {
                        if matches!(
                            receiver.recv_timeout(Duration::from_millis(100)),
                            Ok(Action::Quit) | Err(std::sync::mpsc::RecvTimeoutError::Disconnected)
                        ) {
                            state.quit();
                        }
                    }
                    brain.stop();
                    return Ok(false);
                }
                Ok(Action::Prepared(Err(reason))) => observe_servicing(&window, reason),
                Ok(Action::RefreshPresentation(generation, reply)) => {
                    let result = if state.admitted.load(Ordering::SeqCst) {
                        admission::refresh(&secret, &generation)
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
                    if document.path() != "/onboarding" && (next.is_none() || next == journey) {
                        continue;
                    }
                    if admission::presentation_current(&secret, &document, next.as_deref())? {
                        if next.is_some() {
                            journey = next;
                        }
                    } else if let Ok(target) = admission::entry(&secret, next.as_deref()) {
                        // A stale/different locator cannot stop an active backend.
                        if brain.exit_code()?.is_some() {
                            return Err("child_stopped");
                        }
                        window.navigate(target).map_err(|_| "window_unavailable")?;
                        journey = next;
                    }
                }
                Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {}
                Err(_) => {
                    state.quit();
                }
            }
        }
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
mod tests {
    use super::*;
    use std::sync::mpsc::{sync_channel, TryRecvError};

    #[test]
    fn unlock_waits_for_the_admitted_app_then_opens_the_card_once() {
        let (state, _) = startup_owner();
        let dashboard: url::Url = format!("{}/", policy::ORIGIN).parse().unwrap();
        state.unlock_pending.store(true, Ordering::SeqCst);
        assert!(state.unlock_destination(&dashboard).is_none());
        state.admitted.store(true, Ordering::SeqCst);
        for url in ["http://tauri.localhost/index.html", "https://example.test/",
                    "http://bridge.localhost:17871/onboarding#presentation=fixture"] {
            assert!(state.unlock_destination(&url.parse().unwrap()).is_none());
        }
        assert_eq!(state.unlock_destination(&dashboard).unwrap().as_str(),
                   "http://bridge.localhost:17871/analytics#unlock");
        assert!(state.unlock_destination(&dashboard).is_none());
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

    fn startup_owner() -> (Host, Receiver<Action>) {
        let (actions, receiver) = sync_channel(8);
        let state = Host {
            admitted: AtomicBool::new(false),
            retained_recovery: AtomicBool::new(false),
            unlock_pending: AtomicBool::new(false),
            stopped: AtomicBool::new(false),
            quitting: AtomicBool::new(false),
            update_check_active: AtomicBool::new(false),
            start_phase: Mutex::new(("starting", false)),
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

    #[test]
    fn retained_recovery_close_requires_the_owned_failure_and_exact_main_document() {
        let (state, receiver) = startup_owner();
        let recovery = policy::failure_document("child_recovery_required");
        let url = recovery.parse().unwrap();
        assert!(!state.close_retained_recovery("main", &url));
        assert!(crate::frame::close_or_hide(&state, "main", Some(&url), || Ok(true)).unwrap());
        state.activate(None);
        assert!(matches!(receiver.try_recv(), Ok(Action::Activate(None))));
        assert_eq!(
            state.startup_failure_document("servicing_failed"),
            policy::failure_document("servicing_failed")
        );
        assert!(!state.close_retained_recovery("main", &url));
        state.admitted.store(true, Ordering::SeqCst);
        assert_ne!(
            state.startup_failure_document("child_recovery_required"),
            recovery
        );
        assert!(!state.close_retained_recovery("main", &url));
        state.admitted.store(false, Ordering::SeqCst);
        assert!(!state.close_retained_recovery("main", &url));
        assert!(matches!(receiver.try_recv(), Err(TryRecvError::Empty)));

        assert_eq!(
            state.startup_failure_document("child_recovery_required"),
            recovery
        );
        for wrong in [
            "http://tauri.localhost/index.html",
            "http://tauri.localhost/unavailable.html",
            "http://tauri.localhost/data-recovery.html?unexpected=1",
            policy::ORIGIN,
        ] {
            assert!(
                !state.close_retained_recovery("main", &wrong.parse().unwrap()),
                "{wrong}"
            );
        }
        assert!(!state.close_retained_recovery("other", &url));
        state.admitted.store(true, Ordering::SeqCst);
        assert!(!state.close_retained_recovery("main", &url));
        state.admitted.store(false, Ordering::SeqCst);
        state.activate(Some("synthetic-journey".into()));
        assert!(matches!(receiver.try_recv(), Err(TryRecvError::Empty)));
        assert!(
            !crate::frame::close_or_hide(&state, "main", Some(&url), || {
                panic!("terminal retained recovery fell back to hide")
            })
            .unwrap()
        );
        assert!(state.quitting.load(Ordering::SeqCst));
        assert!(!state.stopped.load(Ordering::SeqCst));
        assert!(matches!(receiver.try_recv(), Ok(Action::Quit)));
    }
}
