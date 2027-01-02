//! What each failure leads to, and the one loop that starts the program again.
use serde::{Deserialize, Serialize};
use std::time::{Duration, Instant};

/// The pause before each restart. Their number is the limit.
pub const PAUSES: [Duration; 3] = [
    Duration::from_secs(1),
    Duration::from_secs(5),
    Duration::from_secs(20),
];
/// A program that has run this long starts the count over.
pub const STABLE: Duration = Duration::from_secs(10 * 60);
/// How often the app looks whether the port is free or the drive has room.
pub const LOOK: Duration = Duration::from_secs(3);
/// How long the port may be taken before the page names the program in the way.
pub const PORT_PATIENCE: Duration = Duration::from_secs(60);

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Page {
    Start,
    Stops,
    Program,
    Account,
    Newer,
    Saved,
    Room,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Answer {
    /// A new start can cure it. Limited by `PAUSES`.
    Restart,
    /// The same, and this page once the limit is reached.
    RestartThen(Page),
    /// Look again until the port is free.
    Port,
    /// Look again until the drive has room.
    Room,
    /// Only the person can cure it. Say so at once.
    Stop(Page),
    /// Files of the app are missing or changed. A Windows dialog says so.
    Install,
    /// The program repeats it by itself. Written down, and nothing else.
    Repeats,
    /// Ends in one of the Windows dialogs before there is a window.
    Dialog,
}

use Answer::*;

/// Every code that the shell and the program can report about a start or a running program.
pub const CODES: &[(&str, Answer)] = &[
    // The program, seen from outside.
    ("child_start_failed", Restart),
    ("child_start_timeout", Restart),
    ("child_status_closed", Restart),
    ("child_status_unavailable", Restart),
    ("child_inspection_failed", Restart),
    ("child_listener_before_validation", Restart),
    ("child_unavailable", Restart),
    ("child_stopped", Restart),
    ("listener_lost", Restart),
    ("port_inspection_failed", Restart),
    ("owner_inspection_failed", Restart),
    ("bootstrap_bytes_invalid", Restart),
    ("bootstrap_frame_invalid", Restart),
    ("bootstrap_transition_invalid", Restart),
    ("randomness_unavailable", Restart),
    ("handoff_unavailable", Restart),
    ("handoff_rejected", Restart),
    ("window_unavailable", Restart),
    ("servicing_failed", Restart),
    ("port_conflict", Port),
    // Who holds the port. Each has its own code on its page.
    ("port_taken", Port),
    ("port_taken_other_account", Port),
    ("port_taken_own_copy", Port),
    ("port_taken_by_windows", Port),
    ("port_taken_unknown", Port),
    // The program's own word for its end.
    ("program_failed", Restart),
    ("startup_cancelled", Restart),
    ("runtime_already_initialized", Restart),
    ("runtime_writer_conflict", Restart),
    ("runtime_writer_unavailable", Restart),
    ("retained_state_unavailable", Restart),
    ("saved_data_unavailable", Restart),
    ("inbox_damaged", Restart),
    ("release_files_invalid", Install),
    ("saved_data_newer", Stop(Page::Newer)),
    ("messages_unreadable", Stop(Page::Saved)),
    ("retained_state_unreadable", Stop(Page::Saved)),
    ("retained_schema_incompatible", Stop(Page::Saved)),
    ("retained_configuration_invalid", Stop(Page::Saved)),
    ("retained_configuration_changed", Stop(Page::Saved)),
    ("retained_configuration_root_conflict", Stop(Page::Saved)),
    ("retained_configuration_missing", Stop(Page::Saved)),
    ("retained_bootstrap_token_invalid", Stop(Page::Saved)),
    ("retained_signing_secret_invalid", Stop(Page::Saved)),
    ("retained_root_invalid", Stop(Page::Saved)),
    ("retained_root_alias", Stop(Page::Saved)),
    ("retained_root_unrecognized", Stop(Page::Saved)),
    ("retained_database_layout_invalid", Stop(Page::Saved)),
    ("retained_authentication_missing", Stop(Page::Saved)),
    ("authoritative_restore_incomplete", Stop(Page::Saved)),
    ("upgrade_space_insufficient", Room),
    ("upgrade_retained_state_changed", RestartThen(Page::Saved)),
    ("upgrade_metadata_invalid", Stop(Page::Saved)),
    ("upgrade_file_changed_or_unbounded", Stop(Page::Saved)),
    ("upgrade_checkpoint_changed", Stop(Page::Saved)),
    ("upgrade_checkpoint_layout_invalid", Stop(Page::Saved)),
    ("upgrade_checkpoint_invalid", Stop(Page::Saved)),
    ("upgrade_source_changed", Stop(Page::Saved)),
    ("upgrade_material_changed", Stop(Page::Saved)),
    ("upgrade_schema_regressed", Stop(Page::Saved)),
    ("upgrade_target_conflict", Stop(Page::Saved)),
    ("upgrade_incomplete", Stop(Page::Saved)),
    // The program goes on and repeats these by itself.
    ("messages_unavailable", Repeats),
    ("inbox_unavailable", Repeats),
    ("analytics_unavailable", Repeats),
    ("installation_key_unavailable", Repeats),
    // The app's own files.
    ("invalid_installation", Install),
    ("desktop_descriptor_invalid", Install),
    ("desktop_identity_mismatch", Install),
    ("packaged_descriptor_missing", Install),
    // Before there is a window.
    ("descriptor_without_package_identity", Dialog),
    ("qualification_root_conflict", Dialog),
    ("package_identity_unavailable", Dialog),
    ("data_directory_unavailable", Dialog),
    ("invalid_data_directory", Dialog),
    ("runtime_installation_conflict", Dialog),
    ("invalid_activation", Dialog),
    ("prerequisite_policy_invalid", Dialog),
    ("webview_version_invalid", Dialog),
    ("webview_acquisition_unavailable", Dialog),
    ("webview_recovery_unavailable", Dialog),
    // An update that began before this start. The first two can also fail when it is written off.
    ("servicing_intent_invalid", Restart),
    ("servicing_storage_invalid", Restart),
    ("servicing_pending", Dialog),
    ("servicing_parent_invalid", Dialog),
];

/// The table's own spelling of a code, so a code from the pipe never travels further than here.
pub fn known(code: &str) -> Option<(&'static str, Answer)> {
    CODES.iter().find(|entry| entry.0 == code).copied()
}

/// One failure as its page shows it.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct Failure {
    pub page: Page,
    pub code: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub program: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub size: Option<String>,
}
impl Failure {
    pub fn new(page: Page, code: &'static str) -> Self {
        Self {
            page,
            code,
            program: None,
            size: None,
        }
    }
}

/// Who listens on the app's port. It chooses words only and never admits anyone.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Holder {
    Program(String),
    OtherAccount,
    OwnCopy,
    Windows,
    Unknown,
}
impl Holder {
    fn failure(self) -> Failure {
        match self {
            Self::Program(name) => Failure {
                program: Some(name),
                ..Failure::new(Page::Program, "port_taken")
            },
            Self::OtherAccount => Failure::new(Page::Account, "port_taken_other_account"),
            Self::OwnCopy => Failure::new(Page::Start, "port_taken_own_copy"),
            Self::Windows => Failure::new(Page::Start, "port_taken_by_windows"),
            Self::Unknown => Failure::new(Page::Start, "port_taken_unknown"),
        }
    }
}

/// What is missing, rounded up: whole GB, and steps of 100 MB below one GB.
pub fn size(missing: u64) -> String {
    const MB: u64 = 1 << 20;
    let steps = missing.div_ceil(100 * MB);
    if steps < 10 {
        format!("{} MB", steps.max(1) * 100)
    } else {
        format!("{} GB", missing.div_ceil(1024 * MB))
    }
}

/// How one life of the program ended without a failure.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum End {
    /// The app is quitting.
    Quit,
    /// An update takes over.
    Serviced,
    /// Setup is complete and asks for one configured start.
    Configured,
    /// The person opened the app again while it stood on a page.
    Opened,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Fault {
    pub code: &'static str,
    /// The room that the program asked for, in bytes.
    pub needs: u64,
}
impl From<&'static str> for Fault {
    fn from(code: &'static str) -> Self {
        Self { code, needs: 0 }
    }
}

/// What the exit code of an admitted program means.
pub fn ended(code: u32, configured: bool) -> Result<End, &'static str> {
    if code == crate::policy::RECONFIGURE_EXIT && configured {
        Ok(End::Configured)
    } else {
        Err("child_stopped")
    }
}

pub struct Life {
    /// When the program was admitted, if it got that far.
    pub admitted: Option<Instant>,
    /// When it said that the saved messages are open.
    pub open: Option<Instant>,
    pub end: Result<End, Fault>,
}
impl Life {
    /// Since when the app could be used, if it got that far.
    fn up(&self) -> Option<Instant> {
        Some(self.admitted?.max(self.open?))
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Wait {
    Over,
    Opened,
    Quit,
}

/// What the loop acts on. Time here stands still while the computer sleeps.
pub trait World {
    fn now(&self) -> Instant;
    /// Start the program and stay with it until it has ended. `restart` counts from one.
    fn live(&mut self, restart: usize) -> Life;
    fn holder(&mut self) -> Option<Holder>;
    /// How much of `needs` the drive lacks, in bytes.
    fn missing(&mut self, needs: u64) -> u64;
    fn wait(&mut self, time: Duration) -> Wait;
    /// Show the page of a failure, or the start page.
    fn stand(&mut self, failure: Option<Failure>);
    /// Say in a Windows dialog that the app has to be installed again.
    fn install(&mut self, code: &'static str);
}

#[derive(Default)]
struct Count {
    restarts: usize,
    /// The program got up again at least once within this count.
    returned: bool,
    configured: bool,
}

/// Keep the program running until the app quits or an update takes over.
pub fn keep_up(world: &mut impl World) -> End {
    let mut count = Count::default();
    loop {
        let life = world.live(count.restarts);
        if let Some(up) = life.up() {
            if world.now().saturating_duration_since(up) >= STABLE {
                count.restarts = 0;
                count.returned = false;
            }
            count.returned |= count.restarts > 0;
        }
        let fault = match life.end {
            Ok(End::Configured) if !count.configured => {
                count.configured = true;
                world.stand(None);
                continue;
            }
            Ok(End::Configured) => Fault::from("child_stopped"),
            Ok(End::Opened) => {
                count = Count::default();
                world.stand(None);
                continue;
            }
            Ok(end) => return end,
            Err(fault) => fault,
        };
        let answer = known(fault.code).map_or(Restart, |entry| entry.1);
        let waited = match answer {
            Port => wait_for_port(world),
            Room => wait_for_room(world, fault),
            Stop(page) => stand_until_opened(world, Failure::new(page, fault.code)),
            Install | Dialog => {
                world.install(fault.code);
                Some(Wait::Quit)
            }
            Restart | RestartThen(_) | Repeats => None,
        };
        // Nobody on the port and room on the drive: the cause was another one.
        let waited = waited.unwrap_or_else(|| match PAUSES.get(count.restarts) {
            Some(pause) => {
                count.restarts += 1;
                world.stand(None);
                match world.wait(*pause) {
                    Wait::Opened => Wait::Over,
                    wait => wait,
                }
            }
            None => {
                let page = match answer {
                    RestartThen(page) => page,
                    _ if count.returned => Page::Stops,
                    _ => Page::Start,
                };
                stand_until_opened(world, Failure::new(page, fault.code)).unwrap_or(Wait::Quit)
            }
        });
        match waited {
            Wait::Quit => return End::Quit,
            Wait::Opened => count = Count::default(),
            Wait::Over => (),
        }
        world.stand(None);
    }
}

fn stand_until_opened(world: &mut impl World, failure: Failure) -> Option<Wait> {
    world.stand(Some(failure));
    loop {
        match world.wait(LOOK) {
            Wait::Over => (),
            wait => return Some(wait),
        }
    }
}

/// One more look, earlier when the app is opened. The page stays while the cause does.
fn look_again(world: &mut impl World, found: &mut Wait) -> bool {
    match world.wait(LOOK) {
        Wait::Over => (),
        wait => *found = wait,
    }
    *found != Wait::Quit
}

fn wait_for_port(world: &mut impl World) -> Option<Wait> {
    let since = world.now();
    let mut holder = world.holder()?;
    let mut shown = None;
    let mut found = Wait::Over;
    world.stand(None);
    loop {
        if world.now().saturating_duration_since(since) >= PORT_PATIENCE {
            let failure = Some(holder.failure());
            if failure != shown {
                world.stand(failure.clone());
                shown = failure;
            }
        }
        if !look_again(world, &mut found) {
            return Some(Wait::Quit);
        }
        match world.holder() {
            Some(next) => holder = next,
            None => return Some(found),
        }
    }
}

fn wait_for_room(world: &mut impl World, fault: Fault) -> Option<Wait> {
    let mut shown = None;
    let mut found = Wait::Over;
    loop {
        let missing = world.missing(fault.needs);
        if missing == 0 {
            return shown.map(|_| found);
        }
        let failure = Some(Failure {
            size: Some(size(missing)),
            ..Failure::new(Page::Room, fault.code)
        });
        if failure != shown {
            world.stand(failure.clone());
            shown = failure;
        }
        if !look_again(world, &mut found) {
            return Some(Wait::Quit);
        }
    }
}

const REPORT: &[u8] = b"{\"schema\":\"ofca-failure/v1\",";
/// The whole line that says the saved messages are open. It only starts the clock of `STABLE`.
const OPENED: &[u8] = b"{\"schema\":\"ofca-opened/v1\"}\n";

/// One failure line of the program. `shared/bootstrap-status/failure.schema.json` is its contract.
#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Report {
    schema: String,
    pub part: String,
    pub code: String,
    pub error: String,
    pub module: String,
    pub line: u32,
    pub count: u32,
    #[serde(rename = "ref")]
    pub reference: String,
    /// The program ends because of it.
    pub ends: bool,
    pub needs: u64,
}
impl Report {
    fn parse(line: &[u8]) -> Option<Self> {
        let report: Self = serde_json::from_slice(line).ok()?;
        let plain = |value: &str, limit: usize, allowed: fn(u8) -> bool| {
            !value.is_empty() && value.len() <= limit && value.bytes().all(allowed)
        };
        let name = |byte: u8| byte.is_ascii_alphanumeric() || byte == b'_';
        (plain(&report.part, 32, |byte| {
            byte.is_ascii_lowercase() || byte == b'_'
        }) && known(&report.code).is_some()
            && plain(&report.error, 64, name)
            && plain(&report.module, 96, |byte| {
                byte.is_ascii_alphanumeric() || byte == b'_' || byte == b'.'
            })
            && plain(&report.reference, 16, |byte| {
                byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte)
            }))
        .then_some(report)
    }
}

/// Takes the program's own words out of its status stream: the failure lines and the one that says
/// that the saved messages are open. Every other byte passes unchanged, so the checks of the status
/// and shutdown frames see exactly what the program sent for them.
#[derive(Default)]
pub struct Reports {
    held: Vec<u8>,
    passing: bool,
    received: Vec<Report>,
    pub opened: bool,
}
impl Reports {
    pub fn split(&mut self, bytes: &[u8]) -> Vec<u8> {
        let mut rest = Vec::with_capacity(bytes.len());
        for byte in bytes {
            let ends = *byte == b'\n';
            if self.passing {
                rest.push(*byte);
                self.passing = !ends;
                continue;
            }
            self.held.push(*byte);
            let length = self.held.len().min(REPORT.len());
            if self.held == OPENED {
                self.opened = true;
                self.held.clear();
            } else if OPENED.starts_with(&self.held) {
                // The rest of the line comes later.
            } else if self.held[..length] != REPORT[..length]
                || self.held.len() > crate::bootstrap::MAX_FRAME_BYTES
            {
                rest.append(&mut self.held);
                self.passing = !ends;
            } else if ends {
                self.received.extend(Report::parse(&self.held));
                self.held.clear();
            }
        }
        rest
    }
    /// The bytes of a line that never ended.
    pub fn unfinished(&mut self) -> Vec<u8> {
        std::mem::take(&mut self.held)
    }
    pub fn take(&mut self) -> Vec<Report> {
        std::mem::take(&mut self.received)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::{BTreeSet, VecDeque};

    /// How long the program ran after it was admitted, and its end.
    type Lived = (Option<Duration>, Result<End, Fault>);

    /// A computer whose clock only moves when the loop waits or the program runs.
    struct Simulated {
        now: Instant,
        lives: VecDeque<Lived>,
        /// How long after that her saved messages are open. None for never.
        opens: Option<Duration>,
        holders: VecDeque<Option<Holder>>,
        missing: VecDeque<u64>,
        /// Ends a wait early, counted from the start.
        opened: Option<Duration>,
        quits: Option<Duration>,
        started: Instant,
        starts: Vec<Duration>,
        restarts: Vec<usize>,
        shown: Vec<(Duration, Option<Failure>)>,
        installs: Vec<&'static str>,
    }
    impl Simulated {
        fn new(lives: impl IntoIterator<Item = Lived>) -> Self {
            let now = Instant::now();
            Self {
                now,
                lives: lives.into_iter().collect(),
                opens: Some(Duration::ZERO),
                holders: VecDeque::new(),
                missing: VecDeque::new(),
                opened: None,
                quits: None,
                started: now,
                starts: Vec::new(),
                restarts: Vec::new(),
                shown: Vec::new(),
                installs: Vec::new(),
            }
        }
        fn at(&self) -> Duration {
            self.now - self.started
        }
        fn pages(&self) -> Vec<(Page, &'static str)> {
            self.shown
                .iter()
                .filter_map(|(_, failure)| failure.as_ref().map(|value| (value.page, value.code)))
                .collect()
        }
    }
    impl World for Simulated {
        fn now(&self) -> Instant {
            self.now
        }
        fn live(&mut self, restart: usize) -> Life {
            self.starts.push(self.at());
            self.restarts.push(restart);
            let (ran, end) = self.lives.pop_front().unwrap_or((None, Ok(End::Quit)));
            let admitted = ran.map(|_| self.now);
            let open = ran
                .zip(self.opens)
                .filter(|(ran, opens)| opens <= ran)
                .map(|(_, opens)| self.now + opens);
            self.now += ran.unwrap_or_default();
            Life {
                admitted,
                open,
                end,
            }
        }
        fn holder(&mut self) -> Option<Holder> {
            self.holders.pop_front().flatten()
        }
        fn missing(&mut self, needs: u64) -> u64 {
            assert!(needs > 0);
            self.missing.pop_front().unwrap_or(0)
        }
        fn wait(&mut self, time: Duration) -> Wait {
            let end = self.at() + time;
            if self.quits.is_some_and(|quit| quit <= end) {
                return Wait::Quit;
            }
            if self.opened.is_some_and(|open| open <= end) {
                self.now = self.started + self.opened.take().unwrap();
                return Wait::Opened;
            }
            self.now += time;
            assert!(self.at() < Duration::from_secs(7200), "waits for ever");
            Wait::Over
        }
        fn stand(&mut self, failure: Option<Failure>) {
            self.shown.push((self.at(), failure));
        }
        fn install(&mut self, code: &'static str) {
            self.installs.push(code);
        }
    }
    const fn seconds(value: u64) -> Duration {
        Duration::from_secs(value)
    }
    fn fails(code: &'static str) -> Lived {
        (None, Err(code.into()))
    }
    fn runs(time: u64, code: &'static str) -> Lived {
        (Some(seconds(time)), Err(code.into()))
    }
    fn goes_on() -> Lived {
        (Some(seconds(30)), Ok(End::Quit))
    }

    #[test]
    fn a_crash_a_lost_listener_and_a_failed_start_come_back_by_themselves() {
        for fault in [
            runs(60, "child_stopped"),
            runs(60, "listener_lost"),
            fails("child_start_failed"),
            runs(60, "inbox_damaged"),
            fails("program_failed"),
            fails("child_start_timeout"),
        ] {
            let mut world = Simulated::new([fault, goes_on()]);
            assert_eq!(keep_up(&mut world), End::Quit);
            assert_eq!(world.starts.len(), 2);
            assert!(
                world.pages().is_empty(),
                "the start page stays while the app gets up"
            );
        }
    }

    #[test]
    fn three_restarts_with_growing_pauses_and_then_one_page() {
        let mut world = Simulated::new((0..9).map(|_| fails("child_start_failed")));
        world.quits = Some(seconds(100));
        assert_eq!(keep_up(&mut world), End::Quit);
        assert_eq!(world.starts, [0, 1, 6, 26].map(seconds));
        assert_eq!(world.restarts, [0, 1, 2, 3]);
        assert_eq!(world.pages(), [(Page::Start, "child_start_failed")]);

        // It came back in between, so the page says that it keeps stopping.
        let mut world = Simulated::new((0..9).map(|_| runs(60, "child_stopped")));
        world.quits = Some(seconds(1000));
        keep_up(&mut world);
        assert_eq!(world.starts.len(), 4);
        assert_eq!(world.pages(), [(Page::Stops, "child_stopped")]);

        // It ran once and never got up again.
        let mut world = Simulated::new([
            runs(60, "child_stopped"),
            fails("child_start_failed"),
            fails("child_start_failed"),
            fails("child_start_failed"),
        ]);
        world.quits = Some(seconds(1000));
        keep_up(&mut world);
        assert_eq!(world.pages(), [(Page::Start, "child_start_failed")]);
    }

    #[test]
    fn ten_stable_minutes_start_the_count_over() {
        let mut world = Simulated::new(
            (0..8)
                .map(|_| runs(600, "child_stopped"))
                .chain([goes_on()]),
        );
        assert_eq!(keep_up(&mut world), End::Quit);
        assert_eq!(world.starts.len(), 9);
        assert!(world.pages().is_empty());
        let mut world = Simulated::new((0..8).map(|_| runs(599, "child_stopped")));
        world.quits = Some(seconds(3500));
        keep_up(&mut world);
        assert_eq!(world.starts.len(), 4);
    }

    #[test]
    fn a_program_that_never_opens_her_messages_reaches_the_limit_however_long_it_ran() {
        let mut world = Simulated::new((0..9).map(|_| runs(1700, "program_failed")));
        world.opens = None;
        world.quits = Some(seconds(7000));
        keep_up(&mut world);
        assert_eq!(world.restarts, [0, 1, 2, 3]);
        assert_eq!(world.pages(), [(Page::Start, "program_failed")]);

        // The ten minutes count from when they are open, also after a long wait for them.
        for (opens, starts) in [(101, 4), (100, 9)] {
            let ends = (0..8).map(|_| runs(700, "program_failed"));
            let mut world = Simulated::new(ends.chain([goes_on()]));
            world.opens = Some(seconds(opens));
            world.quits = Some(seconds(7000));
            keep_up(&mut world);
            assert_eq!(world.starts.len(), starts);
        }
    }

    #[test]
    fn saved_data_that_changed_during_a_start_gets_new_starts_before_its_page() {
        let code = "upgrade_retained_state_changed";
        let mut world = Simulated::new([fails(code), goes_on()]);
        keep_up(&mut world);
        assert_eq!((world.starts.len(), world.pages().len()), (2, 0));
        for end in [fails(code), runs(60, code)] {
            let mut world = Simulated::new((0..9).map(|_| end));
            world.quits = Some(seconds(1000));
            keep_up(&mut world);
            assert_eq!(world.starts.len(), 4);
            assert_eq!(world.pages(), [(Page::Saved, code)]);
        }
    }

    #[test]
    fn quitting_and_an_update_never_start_the_program_again() {
        for end in [End::Quit, End::Serviced] {
            let mut world = Simulated::new([(Some(seconds(5)), Ok(end))]);
            assert_eq!(keep_up(&mut world), end);
            assert_eq!(world.starts.len(), 1);
        }
        // Quit during the pause before a restart.
        let mut world = Simulated::new([fails("child_start_failed"), fails("child_start_failed")]);
        world.quits = Some(seconds(3));
        assert_eq!(keep_up(&mut world), End::Quit);
        assert_eq!(world.starts.len(), 2);
    }

    #[test]
    fn a_completed_setup_gets_one_configured_start_without_a_pause() {
        let configured = (Some(seconds(30)), Ok(End::Configured));
        let mut world = Simulated::new([configured, goes_on()]);
        keep_up(&mut world);
        assert_eq!(world.starts, [0, 30].map(seconds));
        // A second one is an ordinary end of the program.
        let mut world = Simulated::new([configured, configured, goes_on()]);
        keep_up(&mut world);
        assert_eq!(world.starts, [0, 30, 61].map(seconds));
    }

    #[test]
    fn only_exit_code_75_after_a_finished_setup_asks_for_a_configured_start() {
        assert_eq!(ended(75, true), Ok(End::Configured));
        for (code, configured) in [
            (75, false),
            (0, true),
            (1, true),
            (78, true),
            (u32::MAX, true),
        ] {
            assert_eq!(ended(code, configured), Err("child_stopped"));
        }
    }

    #[test]
    fn a_cause_that_a_restart_cannot_cure_is_named_at_once() {
        for (code, page) in [
            ("saved_data_newer", Page::Newer),
            ("messages_unreadable", Page::Saved),
            ("upgrade_incomplete", Page::Saved),
        ] {
            let mut world = Simulated::new([fails(code)]);
            world.quits = Some(seconds(60));
            assert_eq!(keep_up(&mut world), End::Quit);
            assert_eq!(world.starts.len(), 1);
            assert_eq!(world.pages(), [(page, code)]);
        }
        let mut world = Simulated::new([fails("release_files_invalid")]);
        assert_eq!(keep_up(&mut world), End::Quit);
        assert_eq!(
            (world.starts.len(), world.installs),
            (1, vec!["release_files_invalid"])
        );
    }

    #[test]
    fn opening_the_app_on_a_page_starts_it_afresh_with_the_count_at_zero() {
        let mut world = Simulated::new((0..8).map(|_| fails("child_start_failed")));
        world.opened = Some(seconds(100));
        world.quits = Some(seconds(200));
        keep_up(&mut world);
        assert_eq!(world.starts, [0, 1, 6, 26, 100, 101, 106, 126].map(seconds));
        assert_eq!(world.restarts, [0, 1, 2, 3, 0, 1, 2, 3]);
        for code in ["saved_data_newer", "messages_unreadable"] {
            let mut world = Simulated::new([fails(code), goes_on()]);
            world.opened = Some(seconds(40));
            keep_up(&mut world);
            assert_eq!(world.starts, [0, 40].map(seconds));
        }
        // The page is gone before the program starts.
        let mut world = Simulated::new([(None, Ok(End::Opened)), goes_on()]);
        keep_up(&mut world);
        assert_eq!((world.starts.len(), world.shown.len()), (2, 1));
    }

    #[test]
    fn a_taken_port_is_looked_at_again_and_named_after_one_minute() {
        let other = || Some(Holder::Program("Spotify".into()));
        let mut world = Simulated::new([fails("port_conflict"), goes_on()]);
        world.holders = [other(), other(), None].into();
        keep_up(&mut world);
        assert_eq!(world.starts, [0, 6].map(seconds));
        assert!(
            world.pages().is_empty(),
            "a short wait shows the start page"
        );

        let mut world = Simulated::new([fails("port_conflict"), goes_on()]);
        world.holders = (0..30).map(|_| other()).chain([None]).collect();
        keep_up(&mut world);
        assert_eq!(world.starts, [0, 90].map(seconds));
        let (at, page) = world
            .shown
            .iter()
            .find(|(_, failure)| failure.is_some())
            .unwrap();
        assert_eq!(*at, PORT_PATIENCE);
        let page = page.as_ref().unwrap();
        assert_eq!(
            (page.page, page.code, page.program.as_deref()),
            (Page::Program, "port_taken", Some("Spotify"))
        );
        assert_eq!(world.pages().len(), 1, "the page stays as it is");
        assert_eq!(world.shown.last().unwrap(), &(seconds(90), None));
    }

    #[test]
    fn opening_the_app_while_the_port_is_taken_looks_at_once_and_keeps_the_page() {
        for opened in [30, 70] {
            let mut world = Simulated::new([fails("port_conflict"), goes_on()]);
            world.holders = (0..30)
                .map(|_| Some(Holder::Program("Spotify".into())))
                .chain([None])
                .collect();
            world.opened = Some(seconds(opened));
            keep_up(&mut world);
            assert_eq!(world.pages(), [(Page::Program, "port_taken")]);
            assert_eq!(
                world
                    .shown
                    .iter()
                    .find(|(_, failure)| failure.is_some())
                    .unwrap()
                    .0
                    .as_secs()
                    / 3,
                20
            );
            assert_eq!((world.starts.len(), world.restarts), (2, vec![0, 0]));
        }
    }

    #[test]
    fn each_holder_without_a_name_has_its_own_code() {
        for (holder, page, code) in [
            (
                Holder::OtherAccount,
                Page::Account,
                "port_taken_other_account",
            ),
            (Holder::OwnCopy, Page::Start, "port_taken_own_copy"),
            (Holder::Windows, Page::Start, "port_taken_by_windows"),
            (Holder::Unknown, Page::Start, "port_taken_unknown"),
        ] {
            let mut world = Simulated::new([fails("port_conflict")]);
            world.holders = (0..40).map(|_| Some(holder.clone())).collect();
            world.quits = Some(seconds(70));
            keep_up(&mut world);
            assert_eq!(world.pages(), [(page, code)]);
            assert_eq!(
                world
                    .shown
                    .iter()
                    .filter_map(|(_, failure)| failure.as_ref()?.program.as_ref())
                    .count(),
                0
            );
        }
    }

    #[test]
    fn a_port_conflict_with_nobody_on_the_port_counts_as_a_failed_start() {
        let mut world = Simulated::new((0..9).map(|_| fails("port_conflict")));
        world.quits = Some(seconds(100));
        keep_up(&mut world);
        assert_eq!(world.starts.len(), 4);
        assert_eq!(world.pages(), [(Page::Start, "port_conflict")]);
    }

    #[test]
    fn too_little_room_is_named_at_once_and_the_app_opens_when_there_is_room() {
        let needs = Fault {
            code: "upgrade_space_insufficient",
            needs: 9 << 30,
        };
        let mut world = Simulated::new([(None, Err(needs)), goes_on()]);
        world.missing = [3 << 30, 3 << 30, (1 << 30) + 1, 50 << 20, 0].into();
        keep_up(&mut world);
        let sizes: Vec<_> = world
            .shown
            .iter()
            .filter_map(|(at, failure)| {
                let failure = failure.as_ref()?;
                assert_eq!(
                    (failure.page, failure.code),
                    (Page::Room, "upgrade_space_insufficient")
                );
                Some((at.as_secs(), failure.size.clone()?))
            })
            .collect();
        assert_eq!(
            sizes,
            [
                (0, "3 GB".into()),
                (6, "2 GB".into()),
                (9, "100 MB".to_string())
            ]
        );
        assert_eq!(world.starts, [0, 12].map(seconds));
        // The program asks for room that the drive has: an ordinary failed start, so no endless loop.
        let mut world = Simulated::new((0..9).map(|_| (None, Err(needs))));
        world.quits = Some(seconds(100));
        keep_up(&mut world);
        assert_eq!(world.starts.len(), 4);
    }

    #[test]
    fn the_missing_size_is_rounded_up() {
        for (missing, text) in [
            (1, "100 MB"),
            (100 << 20, "100 MB"),
            ((100 << 20) + 1, "200 MB"),
            (900 << 20, "900 MB"),
            ((900 << 20) + 1, "1 GB"),
            (1 << 30, "1 GB"),
            ((1 << 30) + 1, "2 GB"),
            (5 << 30, "5 GB"),
        ] {
            assert_eq!(size(missing), text);
        }
    }

    fn quoted(source: &str, pattern: &str, ends: &[&str]) -> BTreeSet<String> {
        source
            .split(pattern)
            .skip(1)
            .filter_map(|rest| {
                let (code, tail) = rest.trim_start().split_once('"')?;
                (ends.iter().any(|end| tail.starts_with(end))
                    && !code.is_empty()
                    && code
                        .bytes()
                        .all(|byte| byte.is_ascii_lowercase() || byte == b'_'))
                .then(|| code.to_owned())
            })
            .collect()
    }

    /// Every code that decides about a start has an answer, also one that is added tomorrow.
    #[test]
    fn every_reported_code_has_an_answer() {
        let codes: BTreeSet<&str> = CODES.iter().map(|entry| entry.0).collect();
        assert_eq!(codes.len(), CODES.len(), "a code stands twice");
        let mut missing = BTreeSet::new();
        // What the shell can return to the loop or to the start before the window.
        for source in [
            include_str!("host.rs"),
            include_str!("windows.rs"),
            include_str!("bootstrap.rs"),
            include_str!("policy.rs"),
            include_str!("admission.rs"),
            include_str!("deployment.rs"),
            include_str!("prerequisite.rs"),
            include_str!("servicing_handoff.rs"),
            include_str!("handoff_contract.rs"),
        ] {
            let source = source.split("#[cfg(test)]").next().unwrap();
            for (start, ends) in [
                ("Err(\"", &[")"][..]),
                ("ok_or(\"", &[")"]),
                ("map_err(|_| \"", &[")"]),
                ("unwrap_or(\"", &[")"]),
                ("Fault::from(\"", &[")"]),
            ] {
                missing.extend(
                    quoted(source, start, ends)
                        .into_iter()
                        .filter(|code| !codes.contains(code.as_str())),
                );
            }
        }
        // These end before a start, belong to a running update, or answer a page's request.
        for other in [
            "invalid_app_link",
            "invalid_launch_arguments",
            "desktop_admission_required",
            "application_mutex_unavailable",
            "windows_settings_unavailable",
            "runtime_shutdown_not_ready",
            "runtime_shutdown_frame_invalid",
            "servicing_child_drain_unconfirmed",
            "servicing_child_owners_undrained",
            "servicing_child_exit_failed",
            "servicing_child_exit_timeout",
            "servicing_owned_processes_remain",
            "servicing_activation_failed",
            "servicing_cache_busy",
            "servicing_cancelled",
            "servicing_exclusion_invalid",
            "servicing_frame_invalid",
            "servicing_handle_invalid",
            "servicing_helper_failed",
            "servicing_helper_invalid",
            "servicing_image_invalid",
            "servicing_pipe_failed",
            "servicing_random_unavailable",
            "servicing_source_unavailable",
            "servicing_transition_pending",
            "browser_unavailable",
        ] {
            missing.remove(other);
        }
        assert!(missing.is_empty(), "no answer for {missing:?}");

        // What the program can report.
        let mut reported = BTreeSet::new();
        for source in [
            include_str!("../../../app/core/startup_maintenance.py"),
            include_str!("../../../app/persistence/upgrade_lifecycle.py"),
            include_str!("../../../app/packaged_entry.py"),
            include_str!("../../../app/main.py"),
            include_str!("../../../app/transport/manager.py"),
            include_str!("../../../app/analytics/nlp_runtime.py"),
            include_str!("../../../app/analytics/nlp_dependency_runtime.py"),
        ] {
            for start in [
                "StartupRefused(\"",
                "UpgradeRecoveryRequired(\"",
                "_invalid\", \"",
                "_CODE = \"",
            ] {
                reported.extend(quoted(source, start, &[")", "\n", ",", "}"]));
            }
            for call in [
                "failure_report.report(",
                "failure_report.end(",
                "_repeated(",
            ] {
                for rest in source.split(call).skip(1) {
                    // The part and the code stand beside each other.
                    let words: Vec<&str> = rest.splitn(5, '"').collect();
                    if words.len() == 5 && words[2] == ", " {
                        reported.insert(words[3].to_owned());
                    }
                }
            }
        }
        for code in [
            "inbox_damaged",
            "inbox_unavailable",
            "messages_unavailable",
            "messages_unreadable",
            "analytics_unavailable",
            "installation_key_unavailable",
            "program_failed",
            "upgrade_space_insufficient",
            "saved_data_newer",
        ] {
            assert!(
                reported.contains(code),
                "{code} was not found in the program"
            );
        }
        reported.retain(|code| !codes.contains(code.as_str()));
        assert!(reported.is_empty(), "no answer for {reported:?}");
    }

    fn line(code: &str) -> String {
        format!(
            "{{\"schema\":\"ofca-failure/v1\",\"part\":\"inbox\",\"code\":\"{code}\",\
                 \"error\":\"ProjectionDamaged\",\"module\":\"app.transport.manager\",\"line\":12,\
                 \"count\":1,\"ref\":\"4f2a9c01\",\"ends\":true,\"needs\":0}}\n"
        )
    }

    #[test]
    fn failure_lines_leave_the_stream_and_every_other_byte_passes() {
        let frames = include_str!("../../../shared/bootstrap-status/happy.ndjson");
        let (first, last) = frames.split_at(frames.find('\n').unwrap() + 1);
        let stream = [first, &line("inbox_damaged"), last, "garbage"].concat();
        for chunk in [1, 7, stream.len()] {
            let mut reports = Reports::default();
            let rest: Vec<u8> = stream
                .as_bytes()
                .chunks(chunk)
                .flat_map(|part| reports.split(part))
                .collect();
            assert_eq!(rest, [frames, "garbage"].concat().as_bytes());
            let received = reports.take();
            assert_eq!(
                (received.len(), received[0].code.as_str(), received[0].ends),
                (1, "inbox_damaged", true)
            );
            assert!(reports.take().is_empty());
        }
        let mut cut = Reports::default();
        assert!(cut
            .split(&line("inbox_damaged").as_bytes()[..40])
            .is_empty());
        assert_eq!(cut.unfinished().len(), 40);
    }

    #[test]
    fn the_line_about_her_open_messages_is_heard_and_leaves_the_stream() {
        let opened = include_str!("../../../shared/bootstrap-status/opened.ndjson");
        for frames in [
            include_str!("../../../shared/bootstrap-status/happy.ndjson"),
            include_str!("../../../shared/bootstrap-status/shutdown.ndjson"),
        ] {
            for stream in [[opened, frames].concat(), [frames, opened].concat()] {
                for chunk in [1, 7, stream.len()] {
                    let mut reports = Reports::default();
                    let rest: Vec<u8> = stream
                        .as_bytes()
                        .chunks(chunk)
                        .flat_map(|part| reports.split(part))
                        .collect();
                    assert!(reports.opened);
                    assert_eq!(rest, frames.as_bytes());
                }
            }
        }
        for other in [
            opened.replace("v1", "v2"),
            opened.replace('}', ",\"seq\":1}"),
            opened.replace('\n', " \n"),
        ] {
            let mut reports = Reports::default();
            assert_eq!(reports.split(other.as_bytes()), other.as_bytes());
            assert!(!reports.opened);
        }
    }

    #[test]
    fn a_line_with_anything_but_closed_values_is_dropped() {
        let good = line("inbox_damaged");
        assert!(Report::parse(good.trim().as_bytes()).is_some());
        for (from, to) in [
            ("inbox_damaged", "made_up"),
            ("\"inbox\"", "\"C:/Users\""),
            ("ProjectionDamaged", "no such table"),
            ("app.transport.manager", "C:\\\\Users\\\\someone"),
            ("4f2a9c01", "fan 1234"),
            ("4f2a9c01", "4F"),
            ("\"line\":12", "\"line\":-1"),
            ("\"count\":1", "\"count\":\"x\""),
            ("\"needs\":0", "\"needs\":0,\"message\":\"hi\""),
            ("ProjectionDamaged", ""),
        ] {
            assert!(
                Report::parse(good.replace(from, to).trim().as_bytes()).is_none(),
                "{to}"
            );
        }
        assert!(Report::parse(
            good.replace("app.transport.manager", &"m".repeat(97))
                .trim()
                .as_bytes()
        )
        .is_none());
    }
}
