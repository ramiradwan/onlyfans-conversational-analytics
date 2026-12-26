use crate::{host, policy};
use std::{path::PathBuf, sync::atomic::Ordering};

fn task_url(code: &str) -> Result<String, &'static str> {
    entry_url(code, false)
}

fn entry_url(code: &str, receiving: bool) -> Result<String, &'static str> {
    require_entry_code(code)?;
    Ok(format!(
        "{}/{}/entry#code={code}",
        policy::ORIGIN,
        if receiving { "setup-code" } else { "browser-tasks" }
    ))
}

fn require_entry_code(code: &str) -> Result<(), &'static str> {
    if code.len() != 43
        || !code
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"_-".contains(&byte))
    {
        return Err("browser_entry_invalid");
    }
    Ok(())
}

fn reissue_url(code: &str) -> Result<String, &'static str> {
    require_entry_code(code)?;
    Ok(format!("{}/text-analysis-reissue/entry#code={code}", policy::ORIGIN))
}

fn acquisition_url(kind: &str, code: &str) -> Result<String, &'static str> {
    require_entry_code(code)?;
    if !matches!(kind, "paid" | "preview") {
        return Err("browser_entry_invalid");
    }
    Ok(format!(
        "{}/text-analysis-acquisition/{kind}/entry#code={code}",
        policy::ORIGIN
    ))
}

const CHROME: &str = "Google/Chrome/Application/chrome.exe";
const EDGE: &str = "Microsoft/Edge/Application/msedge.exe";

/// Only an installed Chrome or Edge. Renderer inputs name one of the two and never select
/// a profile, executable path, command line, or destination. The browser owns profile selection.
pub(crate) fn browser_path(paired: Option<&str>) -> Result<PathBuf, &'static str> {
    let roots: Vec<PathBuf> = [
        "LOCALAPPDATA",
        "ProgramW6432",
        "ProgramFiles",
        "ProgramFiles(x86)",
    ]
    .iter()
    .filter_map(std::env::var_os)
    .map(PathBuf::from)
    .collect();
    choose(paired, &default_browser(), &roots)
}

/// Edge also runs the extension from Chrome's store. Chrome cannot run the one from Edge's.
fn choose(paired: Option<&str>, default: &str, roots: &[PathBuf]) -> Result<PathBuf, &'static str> {
    let order: &[&str] = match paired {
        Some("edge") => &[EDGE],
        Some("chrome") => &[CHROME, EDGE],
        Some(_) => return Err("browser_entry_invalid"),
        None if default.starts_with("MSEdge") => &[EDGE, CHROME],
        None => &[CHROME, EDGE],
    };
    order
        .iter()
        .flat_map(|program| roots.iter().map(move |root| root.join(program)))
        .find(|path| path.is_absolute() && path.is_file())
        .ok_or(if paired == Some("edge") { "edge_not_installed" } else { "browser_not_installed" })
}

/// The program identifier Windows opens web links with, or nothing when it cannot be read.
fn default_browser() -> String {
    use windows_sys::Win32::UI::Shell::{AssocQueryStringW, ASSOCF_IS_PROTOCOL, ASSOCSTR_PROGID};
    let scheme: Vec<u16> = "http\0".encode_utf16().collect();
    let mut value = [0u16; 128];
    let mut size = value.len() as u32;
    let result = unsafe {
        AssocQueryStringW(ASSOCF_IS_PROTOCOL, ASSOCSTR_PROGID, scheme.as_ptr(), std::ptr::null(), value.as_mut_ptr(), &mut size)
    };
    if result == 0 { String::from_utf16_lossy(&value) } else { String::new() }
}

/// Re-admit the same native workspace; this cannot renew a domain operation.
#[tauri::command]
pub async fn desktop_refresh_presentation(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, std::sync::Arc<host::Host>>,
    generation: String,
) -> Result<String, &'static str> {
    if window.label() != "main"
        || !policy::local_document(&window.url().map_err(|_| "window_unavailable")?)
        || !state.admitted.load(Ordering::SeqCst)
        || state.quitting.load(Ordering::SeqCst)
        || uuid::Uuid::parse_str(&generation).is_err()
    {
        return Err("desktop_admission_required");
    }
    let (sender, receiver) = std::sync::mpsc::sync_channel(1);
    state
        .actions
        .try_send(host::Action::RefreshPresentation(generation, sender))
        .map_err(|_| "handoff_unavailable")?;
    tauri::async_runtime::spawn_blocking(move || {
        receiver
            .recv_timeout(std::time::Duration::from_secs(10))
            .map_err(|_| "handoff_unavailable")?
    })
    .await
    .map_err(|_| "handoff_unavailable")?
}

#[tauri::command]
pub fn desktop_browser_task(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, std::sync::Arc<host::Host>>,
    entry_code: String,
    presentation: Option<String>,
    browser: Option<String>,
) -> Result<(), &'static str> {
    if let Some(value) = presentation {
        require_entry_code(&entry_code)?;
        let generation = uuid::Uuid::parse_str(&value).map_err(|_| "browser_entry_invalid")?;
        let url = format!("{}/browser-tasks/access-entry#code={entry_code}&presentation={generation}", policy::ORIGIN);
        return open_entry(window, state, url, browser);
    }
    open_entry(window, state, task_url(&entry_code)?, browser)
}

#[tauri::command]
pub fn desktop_setup_code(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, std::sync::Arc<host::Host>>,
    entry_code: String,
) -> Result<(), &'static str> {
    open_entry(window, state, entry_url(&entry_code, true)?, None)
}

fn open_entry(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, std::sync::Arc<host::Host>>,
    url: String,
    browser: Option<String>,
) -> Result<(), &'static str> {
    if window.label() != "main"
        || !policy::local_document(&window.url().map_err(|_| "window_unavailable")?)
        || !state.admitted.load(Ordering::SeqCst)
        || state.quitting.load(Ordering::SeqCst)
    {
        return Err("desktop_admission_required");
    }
    std::process::Command::new(browser_path(browser.as_deref())?)
        .arg(url)
        .spawn()
        .map_err(|_| "browser_launch_failed")?;
    Ok(())
}

#[tauri::command]
pub fn desktop_account_passkeys(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, std::sync::Arc<host::Host>>,
    browser: Option<String>,
) -> Result<(), &'static str> {
    if window.url().map_err(|_| "window_unavailable")?.path() != "/account" {
        return Err("desktop_admission_required");
    }
    open_entry(window, state, format!("{}/account/manage-passkeys", policy::ORIGIN), browser)
}

#[tauri::command]
pub fn desktop_text_analysis_reissue(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, std::sync::Arc<host::Host>>,
    entry_code: String,
    browser: Option<String>,
) -> Result<(), &'static str> {
    open_entry(window, state, reissue_url(&entry_code)?, browser)
}

#[tauri::command]
pub fn desktop_text_analysis_acquisition(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, std::sync::Arc<host::Host>>,
    kind: String,
    entry_code: String,
    browser: Option<String>,
) -> Result<(), &'static str> {
    open_entry(window, state, acquisition_url(&kind, &entry_code)?, browser)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Made-up program folders. No test looks for or starts a real browser.
    #[test]
    fn a_pairing_names_its_browser_and_windows_decides_only_without_one() {
        let base = std::env::temp_dir().join(format!("browser-choice-{}", std::process::id()));
        let install = |name: &str, programs: &[&str]| {
            let root = base.join(name);
            for program in programs {
                let path = root.join(program);
                std::fs::create_dir_all(path.parent().unwrap()).unwrap();
                std::fs::write(path, b"").unwrap();
            }
            vec![base.join("absent"), root]
        };
        let both = install("both", &[CHROME, EDGE]);
        let chrome = install("chrome", &[CHROME]);
        let edge = install("edge", &[EDGE]);
        let neither = install("neither", &[]);
        let ends = |choice: Result<PathBuf, &'static str>, program: &str| choice.unwrap().ends_with(program);

        for default in ["", "ChromeHTML", "MSEdgeHTM", "FirefoxURL-308046B0AF4A39CB"] {
            assert!(ends(choose(Some("edge"), default, &both), EDGE));
            assert_eq!(choose(Some("edge"), default, &chrome), Err("edge_not_installed"));
            assert_eq!(choose(Some("chrome"), default, &neither), Err("browser_not_installed"));
            assert!(ends(choose(Some("chrome"), default, &both), CHROME));
            assert!(ends(choose(Some("chrome"), default, &edge), EDGE));
            assert!(ends(choose(None, default, &chrome), CHROME));
            assert!(ends(choose(None, default, &edge), EDGE));
            assert_eq!(choose(None, default, &neither), Err("browser_not_installed"));
            for value in ["", "Edge", "firefox", "C:/evil.exe", "--profile-directory=Default"] {
                assert_eq!(choose(Some(value), default, &both), Err("browser_entry_invalid"));
            }
        }
        assert!(ends(choose(None, "MSEdgeHTM", &both), EDGE));
        for default in ["", "ChromeHTML", "FirefoxURL-308046B0AF4A39CB"] {
            assert!(ends(choose(None, default, &both), CHROME));
        }
        assert_eq!(choose(None, "", &["relative".into()]), Err("browser_not_installed"));
        std::fs::remove_dir_all(base).unwrap();
    }
    #[test]
    fn browser_command_only_opens_the_fixed_scoped_landing() {
        assert_eq!(
            entry_url(&"A".repeat(43), true).unwrap(),
            format!(
                "{}/setup-code/entry#code={}",
                policy::ORIGIN,
                "A".repeat(43)
            )
        );
        assert_eq!(
            task_url(&"A".repeat(43)).unwrap(),
            format!(
                "{}/browser-tasks/entry#code={}",
                policy::ORIGIN,
                "A".repeat(43)
            )
        );
        assert_eq!(
            reissue_url(&"A".repeat(43)).unwrap(),
            format!("{}/text-analysis-reissue/entry#code={}", policy::ORIGIN, "A".repeat(43))
        );
        for value in [
            "https://example.com",
            "--profile-directory=Default",
            "x&url=http://evil",
            "",
            "A\n",
        ] {
            assert!(task_url(value).is_err());
            assert!(entry_url(value, true).is_err());
            assert!(reissue_url(value).is_err());
            assert!(acquisition_url("paid", value).is_err());
        }
        assert!(acquisition_url("https://example.com", &"A".repeat(43)).is_err());
        assert_eq!(
            acquisition_url("preview", &"A".repeat(43)).unwrap(),
            format!(
                "{}/text-analysis-acquisition/preview/entry#code={}",
                policy::ORIGIN,
                "A".repeat(43)
            )
        );
        assert!(task_url(&"A".repeat(44)).is_err());
        assert!(reissue_url(&"A".repeat(44)).is_err());
    }
}
