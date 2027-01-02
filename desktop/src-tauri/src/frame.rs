use crate::{deployment::Newest, host::Host, policy};
use std::{
    sync::{atomic::Ordering, Arc, Mutex},
    time::{Duration, Instant},
};
use tauri::Manager;

const PASSKEY_OPEN_WINDOW: Duration = Duration::from_secs(120);

/// Presentation hint from one explicit native Open. It grants no access.
#[derive(Default)]
pub struct PasskeyOpen(Mutex<Option<Instant>>);

impl PasskeyOpen {
    fn record(&self, now: Instant, foreground: bool) {
        *self.0.lock().unwrap_or_else(|error| error.into_inner()) =
            foreground.then(|| now + PASSKEY_OPEN_WINDOW);
    }

    pub fn clear(&self) {
        self.record(Instant::now(), false);
    }

    fn claim(&self, now: Instant, foreground: bool) -> bool {
        self.0
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .take()
            .is_some_and(|deadline| foreground && now < deadline)
    }
}

fn foreground(window: &tauri::WebviewWindow) -> bool {
    window.is_visible().unwrap_or(false)
        && !window.is_minimized().unwrap_or(true)
        && window.is_focused().unwrap_or(false)
}

pub fn record_interactive_open(window: &tauri::WebviewWindow) {
    window
        .state::<PasskeyOpen>()
        .record(Instant::now(), foreground(window));
}

pub fn show_main(app: &tauri::AppHandle, explicit_open: bool) {
    if let Some(window) = app.get_webview_window("main") {
        if window.is_minimized().unwrap_or(false) {
            let _ = window.unminimize();
        }
        let _ = window.show();
        let _ = window.set_focus();
        if explicit_open {
            record_interactive_open(&window);
            if app.state::<Arc<Host>>().admitted.load(Ordering::SeqCst)
                && window.url().is_ok_and(|url| policy::local_document(&url))
            {
                let _ = window.eval("window.dispatchEvent(new Event('dipsy-passkey-open'))");
            }
        } else {
            app.state::<PasskeyOpen>().clear();
        }
    }
}

#[derive(serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WindowAction {
    State,
    Minimize,
    ToggleMaximize,
    Close,
    StartDragging,
    Focus,
    PasskeyForeground,
    ClaimPasskeyUnlock,
    DiscardPasskeyUnlock,
    OpenPasskeySettings,
    AppearanceLight,
    AppearanceDark,
    AppearanceSystem,
    Details,
    NewestVersion,
    StorageSettings,
    SupportWhatsapp,
    SupportTelegram,
    SupportTiktok,
}

pub fn close_main(window: &tauri::WebviewWindow, state: &Host) -> tauri::Result<bool> {
    window.state::<PasskeyOpen>().clear();
    close_or_hide(state, || {
        window.hide()?;
        window.is_maximized()
    })
}

pub(crate) fn close_or_hide(
    state: &Host,
    hide: impl FnOnce() -> tauri::Result<bool>,
) -> tauri::Result<bool> {
    // Nothing runs behind a failure page, and opening the app again starts it afresh.
    if state.failed() {
        state.quit();
        return Ok(false);
    }
    hide()
}

/// What the failure page asks for. It names an action and never an address.
fn help(
    state: &Host,
    action: WindowAction,
    open: impl Fn(&str) -> bool,
) -> Result<(), &'static str> {
    use crate::support_channels::{address, COMPILED_CHANNELS};
    let channel = match action {
        WindowAction::StorageSettings => return crate::windows::open_settings("storagesense"),
        WindowAction::NewestVersion => {
            // Windows only replaces the app once it has closed.
            return match state.newest() {
                Newest::Address(address) if open(address) => {
                    state.quit();
                    Ok(())
                }
                _ => Err("browser_unavailable"),
            };
        }
        WindowAction::SupportWhatsapp => "whatsapp",
        WindowAction::SupportTelegram => "telegram",
        WindowAction::SupportTiktok => "tiktok",
        _ => return Err("window_control_denied"),
    };
    address(COMPILED_CHANNELS, channel)
        .is_some_and(|address| open(&address))
        .then_some(())
        .ok_or("browser_unavailable")
}

/// Window presentation, the details of a failure and the few actions of its page.
#[tauri::command]
pub fn desktop_window(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, Arc<Host>>,
    appearance: tauri::State<'_, crate::appearance::Appearance>,
    passkey_open: tauri::State<'_, PasskeyOpen>,
    action: WindowAction,
) -> Result<serde_json::Value, &'static str> {
    let url = window.url().map_err(|_| "window_unavailable")?;
    if !policy::window_controls(
        window.label(),
        &url,
        state.admitted.load(Ordering::SeqCst),
        state.quitting.load(Ordering::SeqCst),
    ) {
        return Err("window_control_denied");
    }
    let failure_page = url.as_str() == policy::FAILURE_PAGE && state.failed();
    match action {
        WindowAction::Details if failure_page || policy::app_page(&url) => {
            serde_json::to_value(state.details()).map_err(|_| "window_unavailable")
        }
        WindowAction::NewestVersion
        | WindowAction::StorageSettings
        | WindowAction::SupportWhatsapp
        | WindowAction::SupportTelegram
        | WindowAction::SupportTiktok
            if failure_page =>
        {
            help(&state, action, crate::windows::open_address).map(|()| true.into())
        }
        action => {
            present(&window, &state, &appearance, &passkey_open, &url, action).map(Into::into)
        }
    }
}

fn present(
    window: &tauri::WebviewWindow,
    state: &Host,
    appearance: &crate::appearance::Appearance,
    passkey_open: &PasskeyOpen,
    url: &url::Url,
    action: WindowAction,
) -> Result<bool, &'static str> {
    let result = match action {
        WindowAction::State => Ok(()),
        WindowAction::PasskeyForeground
        | WindowAction::ClaimPasskeyUnlock
        | WindowAction::DiscardPasskeyUnlock
        | WindowAction::OpenPasskeySettings => {
            if !state.admitted.load(Ordering::SeqCst)
                || !policy::local_document(url)
                || url.path().starts_with("/onboarding/")
            {
                return Err("window_control_denied");
            }
            let current = foreground(window);
            return match action {
                WindowAction::ClaimPasskeyUnlock => Ok(passkey_open.claim(Instant::now(), current)),
                WindowAction::DiscardPasskeyUnlock => {
                    passkey_open.clear();
                    Ok(true)
                }
                WindowAction::OpenPasskeySettings if current => {
                    passkey_open.clear();
                    crate::windows::open_settings("privacy").map(|()| true)
                }
                _ => Ok(current),
            };
        }
        WindowAction::AppearanceLight
        | WindowAction::AppearanceDark
        | WindowAction::AppearanceSystem => {
            // Appearance is available only to the admitted configured document,
            // not to the packaged shell, browser helper or setup admission.
            if !state.admitted.load(Ordering::SeqCst)
                || !matches!(
                    url.path(),
                    "/" | "/inbox" | "/analytics" | "/graph-explorer" | "/settings" | "/account"
                )
            {
                return Err("window_control_denied");
            }
            let mode = match action {
                WindowAction::AppearanceLight => crate::appearance::Mode::Light,
                WindowAction::AppearanceDark => crate::appearance::Mode::Dark,
                _ => crate::appearance::Mode::System,
            };
            appearance.select(mode)?;
            window
                .set_background_color(Some(mode.background()))
                .map_err(|_| "window_unavailable")?;
            window.set_theme(mode.window_theme())
        }
        WindowAction::Minimize => {
            passkey_open.clear();
            window.minimize()
        }
        WindowAction::ToggleMaximize => {
            if window.is_maximized().map_err(|_| "window_unavailable")? {
                window.unmaximize()
            } else {
                window.maximize()
            }
        }
        WindowAction::Close => {
            return close_main(window, state).map_err(|_| "window_unavailable");
        }
        WindowAction::StartDragging => window.start_dragging(),
        WindowAction::Focus => {
            if !window.is_focused().unwrap_or(false)
                && !["chrome", "edge"].into_iter().any(|browser| {
                    crate::browser::browser_path(Some(browser))
                        .is_ok_and(|path| crate::windows::foreground_matches(&path))
                })
            {
                return Err("window_focus_deferred");
            }
            if window.is_minimized().map_err(|_| "window_unavailable")? {
                window.unminimize().map_err(|_| "window_unavailable")?;
            }
            window.show().map_err(|_| "window_unavailable")?;
            window.set_focus()
        }
        WindowAction::Details
        | WindowAction::NewestVersion
        | WindowAction::StorageSettings
        | WindowAction::SupportWhatsapp
        | WindowAction::SupportTelegram
        | WindowAction::SupportTiktok => return Err("window_control_denied"),
    };
    result.map_err(|_| "window_unavailable")?;
    window.is_maximized().map_err(|_| "window_unavailable")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_app_closes_once_the_browser_has_opened_its_newest_version() {
        use std::{cell::RefCell, sync::atomic::Ordering};
        let release = include_str!("../../../shared/desktop-release/qualification-direct.json");
        let release: crate::deployment::DesktopRelease = serde_json::from_str(release).unwrap();
        for browser in [false, true] {
            let (mut state, _receiver) = crate::host::tests::startup_owner();
            state.release = Some(release.clone());
            let opened = RefCell::new(Vec::new());
            let result = help(&state, WindowAction::NewestVersion, |address| {
                opened.borrow_mut().push(address.to_owned());
                browser
            });
            assert_eq!(opened.take(), [release.app_installer_uri.clone().unwrap()]);
            assert_eq!(result.is_ok(), browser);
            assert_eq!(state.quitting.load(Ordering::SeqCst), browser);
        }
        // Without an address nothing opens, and the app stays.
        let (state, _receiver) = crate::host::tests::startup_owner();
        let result = help(&state, WindowAction::NewestVersion, |_| unreachable!());
        assert!(result.is_err());
        assert!(!state.quitting.load(Ordering::SeqCst));
    }

    #[test]
    fn passkey_open_is_one_use_and_bound_to_foreground() {
        let now = Instant::now();
        let open = PasskeyOpen::default();
        assert!(!open.claim(now, true));
        open.record(now, false);
        assert!(!open.claim(now, true));
        open.record(now, true);
        assert!(open.claim(now, true));
        assert!(!open.claim(now, true));
        open.record(now, true);
        assert!(!open.claim(now, false));
        assert!(!open.claim(now, true));
        open.record(now, true);
        open.clear();
        assert!(!open.claim(now, true));
        open.record(now, true);
        assert!(!open.claim(now + PASSKEY_OPEN_WINDOW, true));
    }
}
