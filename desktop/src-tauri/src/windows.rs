//! Native handles never cross the renderer boundary.
use crate::{
    policy::{Listener, PORT},
    recovery::{Holder, Report, Reports},
};
use std::{
    ffi::OsString,
    mem::{size_of, zeroed},
    net::{IpAddr, Ipv4Addr, Ipv6Addr},
    os::windows::ffi::{OsStrExt, OsStringExt},
    path::{Path, PathBuf},
    ptr::{null, null_mut},
};
use windows_sys::Win32::{
    Foundation::*,
    NetworkManagement::IpHelper::*,
    Networking::WinSock::{AF_INET, AF_INET6},
    Security::*,
    Storage::FileSystem::*,
    System::{
        JobObjects::*,
        Pipes::{CreatePipe, PeekNamedPipe},
        SystemInformation::GetSystemWindowsDirectoryW,
        Threading::*,
        WindowsProgramming::QueryUnbiasedInterruptTime,
    },
    UI::WindowsAndMessaging::{GetForegroundWindow, GetWindowThreadProcessId},
};

type Result<T> = std::result::Result<T, &'static str>;
pub(crate) const OUTER_JOB_QUERY: u32 = 0x0004;

pub struct Handle(pub(crate) HANDLE);
// Kernel handles are process-wide. Ownership still has exactly one Drop.
unsafe impl Send for Handle {}
impl Drop for Handle {
    fn drop(&mut self) {
        unsafe {
            CloseHandle(self.0);
        }
    }
}
impl Handle {
    pub(crate) fn checked(raw: HANDLE, error: &'static str) -> Result<Self> {
        if raw.is_null() || raw == INVALID_HANDLE_VALUE {
            Err(error)
        } else {
            Ok(Self(raw))
        }
    }
}

pub(crate) fn wide(value: &std::ffi::OsStr) -> Vec<u16> {
    value.encode_wide().chain(Some(0)).collect()
}

/// A clock that stands still while the computer sleeps, so a sleep never looks like a failure.
pub fn awake_now() -> std::time::Instant {
    static START: std::sync::OnceLock<(std::time::Instant, u64)> = std::sync::OnceLock::new();
    let mut ticks = 0;
    unsafe { QueryUnbiasedInterruptTime(&mut ticks) };
    let (base, first) = *START.get_or_init(|| (std::time::Instant::now(), ticks));
    base + std::time::Duration::from_nanos(ticks.saturating_sub(first) * 100)
}

fn servicing_marker(code: &str) -> Option<Vec<u16>> {
    if code.is_empty()
        || code.len() > 64
        || !code
            .bytes()
            .all(|value| value.is_ascii_lowercase() || value == b'_')
    {
        return None;
    }
    Some(wide(std::ffi::OsStr::new(&format!(
        "OFCA.Servicing.{code}"
    ))))
}

/// Passive local diagnostics contain compiler-owned codes only. They never
/// carry URLs, paths, frames or account authority and disappear with the HWND.
pub fn observe_servicing(window: windows_sys::Win32::Foundation::HWND, code: &'static str) {
    if let Some(marker) = servicing_marker(code) {
        unsafe {
            windows_sys::Win32::UI::WindowsAndMessaging::SetPropW(
                window,
                marker.as_ptr(),
                std::ptr::without_provenance_mut(1),
            );
        }
    }
}

/// Observe a compiler-owned rejection without changing the command outcome.
pub fn observe_servicing_result<T>(
    window: windows_sys::Win32::Foundation::HWND,
    result: Result<T>,
) -> Result<T> {
    if let Err(reason) = &result {
        observe_servicing(window, reason);
    }
    result
}

pub(crate) fn process_sid(process: HANDLE) -> Result<Vec<u8>> {
    unsafe {
        let mut raw = null_mut();
        if OpenProcessToken(process, TOKEN_QUERY, &mut raw) == 0 {
            return Err("owner_inspection_failed");
        }
        let token = Handle::checked(raw, "owner_inspection_failed")?;
        let mut size = 0;
        GetTokenInformation(token.0, TokenUser, null_mut(), 0, &mut size);
        if size == 0 || size > 65536 {
            return Err("owner_inspection_failed");
        }
        let mut buffer = vec![0usize; (size as usize).div_ceil(size_of::<usize>())];
        if GetTokenInformation(
            token.0,
            TokenUser,
            buffer.as_mut_ptr().cast(),
            size,
            &mut size,
        ) == 0
        {
            return Err("owner_inspection_failed");
        }
        let user = &*buffer.as_ptr().cast::<TOKEN_USER>();
        if IsValidSid(user.User.Sid) == 0 {
            return Err("owner_inspection_failed");
        }
        Ok(std::slice::from_raw_parts(
            user.User.Sid.cast::<u8>(),
            GetLengthSid(user.User.Sid) as usize,
        )
        .to_vec())
    }
}

pub fn current_sid() -> Result<Vec<u8>> {
    unsafe { process_sid(GetCurrentProcess()) }
}

pub fn msix_family_name(name: &str, publisher: &str) -> Result<String> {
    use windows_sys::Win32::Storage::Packaging::Appx::{PackageFamilyNameFromId, PACKAGE_ID};
    if name.is_empty() || publisher.is_empty() || name.contains('\0') || publisher.contains('\0') {
        return Err("runtime_installation_conflict");
    }
    let mut name = wide(std::ffi::OsStr::new(name));
    let mut publisher = wide(std::ffi::OsStr::new(publisher));
    let identity = PACKAGE_ID {
        name: name.as_mut_ptr(),
        publisher: publisher.as_mut_ptr(),
        ..Default::default()
    };
    let mut length = 0;
    if unsafe { PackageFamilyNameFromId(&identity, &mut length, null_mut()) }
        != ERROR_INSUFFICIENT_BUFFER
        || !(2..=128).contains(&length)
    {
        return Err("runtime_installation_conflict");
    }
    let mut buffer = vec![0u16; length as usize];
    if unsafe { PackageFamilyNameFromId(&identity, &mut length, buffer.as_mut_ptr()) }
        != ERROR_SUCCESS
        || length as usize > buffer.len()
        || length < 2
    {
        return Err("runtime_installation_conflict");
    }
    buffer.truncate(length as usize);
    if buffer.pop() != Some(0) || buffer.contains(&0) {
        return Err("runtime_installation_conflict");
    }
    String::from_utf16(&buffer).map_err(|_| "runtime_installation_conflict")
}

/// Current-user registration lookup works even while the other channel is
/// stopped. Only the bounded sizing query is needed; no package files or
/// registration are opened, altered or removed.
pub fn registered_msix_family(name: &str, publisher: &str) -> Result<bool> {
    use windows_sys::Win32::Storage::Packaging::Appx::GetPackagesByPackageFamily;
    let family = wide(std::ffi::OsStr::new(&msix_family_name(name, publisher)?));
    let mut count = 0;
    let mut length = 0;
    let status = unsafe {
        GetPackagesByPackageFamily(
            family.as_ptr(),
            &mut count,
            null_mut(),
            &mut length,
            null_mut(),
        )
    };
    match status {
        ERROR_SUCCESS if count == 0 => Ok(false),
        ERROR_INSUFFICIENT_BUFFER if count > 0 && count <= 64 && (2..=65536).contains(&length) => {
            Ok(true)
        }
        _ => Err("runtime_installation_conflict"),
    }
}

/// Read the one supported per-user Inno registration. No registration or
/// executable is removed to make an installation start.
pub fn legacy_registration() -> Result<Option<PathBuf>> {
    use windows_sys::Win32::System::Registry::*;
    let key=wide(std::ffi::OsStr::new("Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\{a860574e-ff86-4305-be8f-93b5c91cde44}_is1"));
    let mut raw = null_mut();
    let status = unsafe {
        RegOpenKeyExW(
            HKEY_CURRENT_USER,
            key.as_ptr(),
            0,
            KEY_QUERY_VALUE | KEY_WOW64_64KEY,
            &mut raw,
        )
    };
    if status == ERROR_FILE_NOT_FOUND || status == ERROR_PATH_NOT_FOUND {
        return Ok(None);
    }
    if status != ERROR_SUCCESS {
        return Err("runtime_installation_conflict");
    }
    struct Key(HKEY);
    impl Drop for Key {
        fn drop(&mut self) {
            unsafe {
                RegCloseKey(self.0);
            }
        }
    }
    let key = Key(raw);
    let value = wide(std::ffi::OsStr::new("InstallLocation"));
    let mut size = 0u32;
    if unsafe {
        RegGetValueW(
            key.0,
            null(),
            value.as_ptr(),
            RRF_RT_REG_SZ,
            null_mut(),
            null_mut(),
            &mut size,
        )
    } != ERROR_SUCCESS
        || !(4..=65536).contains(&size)
        || !size.is_multiple_of(2)
    {
        return Err("runtime_installation_conflict");
    }
    let mut buffer = vec![0u16; size as usize / 2];
    if unsafe {
        RegGetValueW(
            key.0,
            null(),
            value.as_ptr(),
            RRF_RT_REG_SZ,
            null_mut(),
            buffer.as_mut_ptr().cast(),
            &mut size,
        )
    } != ERROR_SUCCESS
    {
        return Err("runtime_installation_conflict");
    }
    buffer.truncate(size as usize / 2);
    if buffer.pop() != Some(0) || buffer.contains(&0) {
        return Err("runtime_installation_conflict");
    }
    let path = PathBuf::from(OsString::from_wide(&buffer));
    if !path.is_absolute() {
        return Err("runtime_installation_conflict");
    }
    Ok(Some(path))
}

pub fn validate_legacy_registration(
    executable: &Path,
    registered: Option<&Path>,
    qualification: bool,
) -> Result<()> {
    if qualification {
        return Ok(());
    }
    if let Some(registered) = registered {
        let own = executable
            .parent()
            .ok_or("invalid_installation")?
            .canonicalize()
            .map_err(|_| "runtime_installation_conflict")?;
        if registered
            .canonicalize()
            .map_err(|_| "runtime_installation_conflict")?
            != own
        {
            return Err("runtime_installation_conflict");
        }
    }
    Ok(())
}

pub struct RootOwnership {
    handle: Handle,
    owned: bool,
    // Mutex ownership belongs to this UI thread, not another Rust thread.
    _thread: std::marker::PhantomData<std::rc::Rc<()>>,
}
impl RootOwnership {
    pub fn primary(&self) -> bool {
        self.owned
    }

    pub fn continue_startup(
        &self,
        names: &crate::deployment::InstanceNames,
        executable: &Path,
        activation: Option<&[String]>,
    ) -> Result<bool> {
        if self.primary() {
            return Ok(true);
        }
        if let Some(args) = activation {
            forward_instance(names, executable, args)?;
        }
        Ok(false)
    }
}
impl Drop for RootOwnership {
    fn drop(&mut self) {
        if self.owned {
            unsafe {
                ReleaseMutex(self.handle.0);
            }
        }
    }
}

fn instance_window(id: &str) -> windows_sys::Win32::Foundation::HWND {
    use windows_sys::Win32::UI::WindowsAndMessaging::FindWindowW;
    unsafe {
        FindWindowW(
            wide(std::ffi::OsStr::new(&format!("{id}-sic"))).as_ptr(),
            wide(std::ffi::OsStr::new(&format!("{id}-siw"))).as_ptr(),
        )
    }
}

fn verified_instance(id: &str, executable: &Path) -> Result<(HWND, u32)> {
    let window = instance_window(id);
    if window.is_null() {
        return Err("runtime_installation_conflict");
    }
    let mut pid = 0;
    unsafe {
        GetWindowThreadProcessId(window, &mut pid);
    }
    if pid == 0 || pid == unsafe { GetCurrentProcessId() } {
        return Err("runtime_installation_conflict");
    }
    let process = Handle::checked(
        unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) },
        "owner_inspection_failed",
    )?;
    if process_sid(process.0)? != current_sid()?
        || process_image(process.0)?
            != executable
                .canonicalize()
                .map_err(|_| "owner_inspection_failed")?
    {
        return Err("runtime_installation_conflict");
    }
    Ok((window, pid))
}

/// Acquire before a WebView profile or Brain exists. A secondary may only
/// forward to this exact image/user/namespace; it cannot become a new writer.
pub fn claim_runtime_root(
    names: &crate::deployment::InstanceNames,
    executable: &Path,
) -> Result<RootOwnership> {
    // Older pinned-plugin builds used one global application identifier. Do
    // not hand a new installation's arguments to that uncoordinated instance.
    if !instance_window("org.conversation-analytics.bridge").is_null() {
        return Err("runtime_installation_conflict");
    }
    let handle = Handle::checked(
        unsafe {
            CreateMutexW(
                null(),
                0,
                wide(std::ffi::OsStr::new(&names.root_mutex)).as_ptr(),
            )
        },
        "owner_inspection_failed",
    )?;
    match unsafe { WaitForSingleObject(handle.0, 0) } {
        WAIT_OBJECT_0 | WAIT_ABANDONED => {
            // The port is looked at before every start of the program, this one too.
            Ok(RootOwnership {
                handle,
                owned: true,
                _thread: std::marker::PhantomData,
            })
        }
        WAIT_TIMEOUT => {
            let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
            loop {
                if verified_instance(&names.plugin_id, executable).is_ok() {
                    break;
                }
                if std::time::Instant::now() >= deadline {
                    return Err("runtime_installation_conflict");
                }
                std::thread::sleep(std::time::Duration::from_millis(25));
            }
            Ok(RootOwnership {
                handle,
                owned: false,
                _thread: std::marker::PhantomData,
            })
        }
        _ => Err("owner_inspection_failed"),
    }
}

/// Pinned tauri-plugin-single-instance 2.5.3 framing. No Tauri/WebView runtime
/// is constructed for a validated secondary activation.
pub fn forward_instance(
    names: &crate::deployment::InstanceNames,
    executable: &Path,
    args: &[String],
) -> Result<()> {
    use windows_sys::Win32::{System::DataExchange::COPYDATASTRUCT, UI::WindowsAndMessaging::*};
    let (window, pid) = verified_instance(&names.plugin_id, executable)?;
    if args.iter().any(|s| s.contains(['|', '\0'])) {
        return Err("invalid_activation");
    }
    let cwd = std::env::current_dir().map_err(|_| "invalid_activation")?;
    let cwd = cwd.to_str().ok_or("invalid_activation")?;
    if cwd.contains(['|', '\0']) {
        return Err("invalid_activation");
    }
    let payload = format!("{}|{}\0", cwd, args.join("|"));
    if payload.len() > 65536 {
        return Err("invalid_activation");
    }
    let data = COPYDATASTRUCT {
        dwData: 1542,
        cbData: payload.len() as u32,
        lpData: payload.as_ptr().cast_mut().cast(),
    };
    unsafe {
        AllowSetForegroundWindow(pid);
        if SendMessageTimeoutW(
            window,
            WM_COPYDATA,
            0,
            (&data as *const COPYDATASTRUCT) as isize,
            SMTO_ABORTIFHUNG,
            5000,
            null_mut(),
        ) == 0
        {
            return Err("runtime_installation_conflict");
        }
    }
    Ok(())
}

pub fn package_identity() -> Result<Option<crate::deployment::PackageIdentity>> {
    use windows_sys::Win32::Storage::Packaging::Appx::{GetCurrentPackageId, PACKAGE_ID};
    unsafe {
        let mut size = 0u32;
        let status = GetCurrentPackageId(&mut size, null_mut());
        if status == APPMODEL_ERROR_NO_PACKAGE {
            return Ok(None);
        }
        if status != ERROR_INSUFFICIENT_BUFFER
            || !(std::mem::size_of::<PACKAGE_ID>() as u32..=65536).contains(&size)
        {
            return Err("package_identity_unavailable");
        }
        let mut buffer = vec![0usize; (size as usize).div_ceil(size_of::<usize>())];
        if GetCurrentPackageId(&mut size, buffer.as_mut_ptr().cast()) != ERROR_SUCCESS {
            return Err("package_identity_unavailable");
        }
        let start = buffer.as_ptr() as usize;
        let end = start + size as usize;
        let read = |pointer: *const u16| -> Result<String> {
            let address = pointer as usize;
            if address < start || address >= end || !address.is_multiple_of(2) {
                return Err("package_identity_unavailable");
            }
            let characters = std::slice::from_raw_parts(pointer, (end - address) / 2);
            let length = characters
                .iter()
                .position(|value| *value == 0)
                .ok_or("package_identity_unavailable")?;
            String::from_utf16(&characters[..length]).map_err(|_| "package_identity_unavailable")
        };
        let identity = std::ptr::read_unaligned(buffer.as_ptr().cast::<PACKAGE_ID>());
        let version = identity.version.Anonymous.Version;
        Ok(Some(crate::deployment::PackageIdentity {
            name: read(identity.name)?,
            family: Some(format!(
                "{}_{}",
                read(identity.name)?,
                read(identity.publisherId)?
            )),
            publisher: read(identity.publisher)?,
            version: format!(
                "{}.{}.{}.{}",
                version >> 48,
                (version >> 32) & 65535,
                (version >> 16) & 65535,
                version & 65535
            ),
            architecture: if identity.processorArchitecture == 9 {
                "x64"
            } else {
                "unsupported"
            }
            .into(),
        }))
    }
}

pub(crate) fn process_image(process: HANDLE) -> Result<PathBuf> {
    let mut path = vec![0u16; 32768];
    let mut size = path.len() as u32;
    if unsafe { QueryFullProcessImageNameW(process, 0, path.as_mut_ptr(), &mut size) } == 0 {
        return Err("owner_inspection_failed");
    }
    PathBuf::from(OsString::from_wide(&path[..size as usize]))
        .canonicalize()
        .map_err(|_| "owner_inspection_failed")
}

/// Ask Windows to open an address that the app itself has chosen, never one from a page.
pub fn open_address(address: &str) -> bool {
    use windows_sys::Win32::UI::{Shell::ShellExecuteW, WindowsAndMessaging::SW_SHOWNORMAL};

    let result = unsafe {
        ShellExecuteW(
            null_mut(),
            null(),
            wide(std::ffi::OsStr::new(address)).as_ptr(),
            null(),
            null(),
            SW_SHOWNORMAL,
        )
    };
    result as isize > 32
}

/// Open one fixed page of Windows Settings.
pub fn open_settings(page: &'static str) -> Result<()> {
    if open_address(&format!("ms-settings:{page}")) {
        Ok(())
    } else {
        Err("windows_settings_unavailable")
    }
}

/// Respect the launching program's explicit hidden or nonactivating start.
pub fn foreground_startup() -> bool {
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        SW_RESTORE, SW_SHOW, SW_SHOWMAXIMIZED, SW_SHOWNORMAL,
    };
    let mut info: STARTUPINFOW = unsafe { zeroed() };
    info.cb = size_of::<STARTUPINFOW>() as u32;
    unsafe { GetStartupInfoW(&mut info) };
    info.dwFlags & STARTF_USESHOWWINDOW == 0
        || matches!(
            i32::from(info.wShowWindow),
            SW_SHOWNORMAL | SW_SHOWMAXIMIZED | SW_SHOW | SW_RESTORE
        )
}

/// Automatic browser return must not interrupt another foreground application.
pub fn foreground_matches(executable: &Path) -> bool {
    let inspect = || -> Result<bool> {
        let mut pid = 0;
        let foreground = unsafe { GetForegroundWindow() };
        if foreground.is_null() || unsafe { GetWindowThreadProcessId(foreground, &mut pid) } == 0 {
            return Ok(false);
        }
        let process = Handle::checked(
            unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) },
            "owner_inspection_failed",
        )?;
        Ok(process_image(process.0)?
            == executable
                .canonicalize()
                .map_err(|_| "owner_inspection_failed")?
            && process_sid(process.0)? == current_sid()?
            && unsafe { GetForegroundWindow() } == foreground)
    };
    inspect().unwrap_or(false)
}

fn listener(address: IpAddr, pid: u32) -> Result<Listener> {
    unsafe {
        let process = Handle::checked(
            OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid),
            "owner_inspection_failed",
        )?;
        let image = process_image(process.0)?;
        Ok(Listener {
            address,
            pid,
            image,
            sid: process_sid(process.0)?,
        })
    }
}

/// Both address families are inspected; wildcard and extra listeners fail admission.
pub fn listeners() -> Result<Vec<Listener>> {
    port_owners()?
        .into_iter()
        .map(|(address, pid)| listener(address, pid))
        .collect()
}

/// Whether anyone at all listens on the app's port, also someone that can't be inspected.
pub fn port_taken() -> Result<bool> {
    Ok(!port_owners()?.is_empty())
}

fn port_owners() -> Result<Vec<(IpAddr, u32)>> {
    let mut result = Vec::new();
    for family in [AF_INET, AF_INET6] {
        unsafe {
            let mut size = 0;
            let initial = GetExtendedTcpTable(
                null_mut(),
                &mut size,
                0,
                family as u32,
                TCP_TABLE_OWNER_PID_LISTENER,
                0,
            );
            if initial != ERROR_INSUFFICIENT_BUFFER || !(4..=16 * 1024 * 1024).contains(&size) {
                return Err("port_inspection_failed");
            }
            let mut table = vec![0u32; (size as usize).div_ceil(4)];
            let status = GetExtendedTcpTable(
                table.as_mut_ptr().cast(),
                &mut size,
                0,
                family as u32,
                TCP_TABLE_OWNER_PID_LISTENER,
                0,
            );
            if status != NO_ERROR {
                return Err("port_inspection_failed");
            }
            let count = table[0] as usize;
            let row_size = if family == AF_INET {
                size_of::<MIB_TCPROW_OWNER_PID>()
            } else {
                size_of::<MIB_TCP6ROW_OWNER_PID>()
            };
            if count > (size as usize - 4) / row_size {
                return Err("port_inspection_failed");
            }
            for index in 0..count {
                let raw = table.as_ptr().cast::<u8>().add(4 + index * row_size);
                let (port, address, pid) = if family == AF_INET {
                    let row = std::ptr::read_unaligned(raw.cast::<MIB_TCPROW_OWNER_PID>());
                    (
                        row.dwLocalPort,
                        IpAddr::V4(Ipv4Addr::from(row.dwLocalAddr.to_ne_bytes())),
                        row.dwOwningPid,
                    )
                } else {
                    let row = std::ptr::read_unaligned(raw.cast::<MIB_TCP6ROW_OWNER_PID>());
                    (
                        row.dwLocalPort,
                        IpAddr::V6(Ipv6Addr::from(row.ucLocalAddr)),
                        row.dwOwningPid,
                    )
                };
                if u16::from_be(port as u16) == PORT {
                    result.push((address, pid));
                }
            }
        }
    }
    Ok(result)
}

/// What Windows tells about the process on the port. Any of it can be missing.
struct Facts {
    pid: u32,
    /// The file name, also of a process that this user may not open.
    file: Option<String>,
    image: Option<PathBuf>,
    same_user: Option<bool>,
    description: Option<String>,
}

/// Who holds the app's port, for the words on a page only. Admission uses `listeners`.
pub fn port_holder(own: &Path) -> Option<Holder> {
    let pid = match port_owners() {
        Ok(owners) => owners.first()?.1,
        Err(_) => return Some(Holder::Unknown),
    };
    let process = Handle::checked(
        unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) },
        "owner_inspection_failed",
    )
    .ok();
    let image = process
        .as_ref()
        .and_then(|process| process_image(process.0).ok());
    let facts = Facts {
        pid,
        file: image
            .as_ref()
            .and_then(|path| Some(path.file_name()?.to_string_lossy().into_owned()))
            .or_else(|| process_file(pid)),
        same_user: process
            .as_ref()
            .and_then(|process| Some(process_sid(process.0).ok()? == current_sid().ok()?)),
        description: image.as_deref().and_then(file_description),
        image,
    };
    Some(holder(facts, own, &windows_directory()?))
}

fn holder(facts: Facts, own: &Path, windows: &Path) -> Holder {
    const PRODUCT: &str = "Conversation Analytics";
    let Some(file) = facts.file else {
        // The system process answers for Windows' own network services.
        return if facts.pid <= 4 {
            Holder::Windows
        } else {
            Holder::Unknown
        };
    };
    let described = facts.description.as_deref().map(str::trim);
    if own
        .file_name()
        .is_some_and(|name| name.eq_ignore_ascii_case(&file))
        || described == Some(PRODUCT)
    {
        // A process of the same user can always be opened.
        return if facts.same_user == Some(true) {
            Holder::OwnCopy
        } else {
            Holder::OtherAccount
        };
    }
    let inside = match &facts.image {
        Some(image) => dunce::simplified(image)
            .to_string_lossy()
            .to_lowercase()
            .starts_with(&format!("{}\\", windows.to_string_lossy().to_lowercase())),
        None => [windows.join("System32"), windows.to_path_buf()]
            .iter()
            .any(|folder| folder.join(&file).is_file()),
    };
    if facts.pid <= 4 || inside {
        return Holder::Windows;
    }
    let stem = file
        .strip_suffix(".exe")
        .or(file.strip_suffix(".EXE"))
        .unwrap_or(&file);
    let name: String = described
        .filter(|name| !name.is_empty())
        .unwrap_or(stem)
        .chars()
        .filter(|character| !character.is_control())
        .take(64)
        .collect();
    if name.is_empty() {
        Holder::Unknown
    } else {
        Holder::Program(name)
    }
}

fn windows_directory() -> Option<PathBuf> {
    let mut buffer = [0u16; 260];
    let length = unsafe { GetSystemWindowsDirectoryW(buffer.as_mut_ptr(), buffer.len() as u32) };
    (1..buffer.len() as u32)
        .contains(&length)
        .then(|| PathBuf::from(OsString::from_wide(&buffer[..length as usize])))
}

/// The file name of a process that may belong to another user.
fn process_file(pid: u32) -> Option<String> {
    use windows_sys::Win32::System::Diagnostics::ToolHelp::*;
    unsafe {
        let snapshot = Handle::checked(
            CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0),
            "owner_inspection_failed",
        )
        .ok()?;
        let mut entry: PROCESSENTRY32W = zeroed();
        entry.dwSize = size_of::<PROCESSENTRY32W>() as u32;
        let mut more = Process32FirstW(snapshot.0, &mut entry);
        while more != 0 {
            if entry.th32ProcessID == pid {
                let length = entry.szExeFile.iter().position(|value| *value == 0)?;
                return (length > 0).then(|| String::from_utf16_lossy(&entry.szExeFile[..length]));
            }
            more = Process32NextW(snapshot.0, &mut entry);
        }
        None
    }
}

/// The name that Task Manager shows for a program.
fn file_description(image: &Path) -> Option<String> {
    let path = wide(dunce::simplified(image).as_os_str());
    unsafe {
        let size = GetFileVersionInfoSizeW(path.as_ptr(), null_mut());
        if size == 0 || size > 1 << 20 {
            return None;
        }
        let mut block = vec![0u32; (size as usize).div_ceil(4)];
        if GetFileVersionInfoW(path.as_ptr(), 0, size, block.as_mut_ptr().cast()) == 0 {
            return None;
        }
        let query = |name: &str| {
            let (mut value, mut length) = (null_mut(), 0);
            let found = VerQueryValueW(
                block.as_ptr().cast(),
                wide(std::ffi::OsStr::new(name)).as_ptr(),
                &mut value,
                &mut length,
            );
            (found != 0 && !value.is_null() && length > 0)
                .then_some((value.cast::<u16>(), length as usize))
        };
        let (language, length) = query("\\VarFileInfo\\Translation")?;
        if length < 4 {
            return None;
        }
        let (text, length) = query(&format!(
            "\\StringFileInfo\\{:04x}{:04x}\\FileDescription",
            language.read_unaligned(),
            language.add(1).read_unaligned()
        ))?;
        let text = std::slice::from_raw_parts(text, length);
        let length = text.iter().position(|value| *value == 0).unwrap_or(length);
        Some(String::from_utf16_lossy(&text[..length]))
    }
}

/// How much of `needs` the drive of `path` lacks for this user, in bytes.
pub fn missing_room(path: &Path, needs: u64) -> u64 {
    let mut free = 0;
    let found = path.ancestors().any(|folder| unsafe {
        GetDiskFreeSpaceExW(
            wide(folder.as_os_str()).as_ptr(),
            &mut free,
            null_mut(),
            null_mut(),
        ) != 0
    });
    if found {
        needs.saturating_sub(free)
    } else {
        0
    }
}

pub(crate) struct Attributes {
    storage: Vec<usize>,
    initialized: bool,
}
impl Attributes {
    pub(crate) fn new(handles: &mut [HANDLE]) -> Result<Self> {
        unsafe {
            let mut size = 0;
            InitializeProcThreadAttributeList(null_mut(), 1, 0, &mut size);
            let mut this = Self {
                storage: vec![0; size.div_ceil(size_of::<usize>())],
                initialized: false,
            };
            if InitializeProcThreadAttributeList(this.raw(), 1, 0, &mut size) == 0 {
                return Err("child_start_failed");
            }
            this.initialized = true;
            if UpdateProcThreadAttribute(
                this.raw(),
                0,
                PROC_THREAD_ATTRIBUTE_HANDLE_LIST as usize,
                handles.as_ptr().cast(),
                std::mem::size_of_val(handles),
                null_mut(),
                null(),
            ) == 0
            {
                return Err("child_start_failed");
            }
            Ok(this)
        }
    }
    pub(crate) fn raw(&mut self) -> LPPROC_THREAD_ATTRIBUTE_LIST {
        self.storage.as_mut_ptr().cast()
    }
}
impl Drop for Attributes {
    fn drop(&mut self) {
        if self.initialized {
            unsafe {
                DeleteProcThreadAttributeList(self.raw());
            }
        }
    }
}

pub fn application_mutex() -> Result<Handle> {
    let name = wide(std::ffi::OsStr::new("OnlyFansConversationalAnalyticsBrain"));
    unsafe {
        Handle::checked(
            CreateMutexW(null(), 0, name.as_ptr()),
            "application_mutex_unavailable",
        )
    }
}

pub struct Brain {
    process: Handle,
    job: Handle,
    lifetime: Option<Handle>,
    status: Option<Handle>,
    reports: Reports,
    /// Status bytes that came with a report and that their own reader hasn't seen yet.
    kept: Vec<u8>,
    pub pid: u32,
}

impl Brain {
    pub fn start(image: &Path, data: &Path, handoff: &str) -> Result<Self> {
        unsafe {
            let job = Handle::checked(CreateJobObjectW(null(), null()), "child_start_failed")?;
            let mut limits: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = zeroed();
            limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            if SetInformationJobObject(
                job.0,
                JobObjectExtendedLimitInformation,
                (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                size_of_val(&limits) as u32,
            ) == 0
            {
                return Err("child_start_failed");
            }
            let mut query = null_mut();
            if DuplicateHandle(
                GetCurrentProcess(),
                job.0,
                GetCurrentProcess(),
                &mut query,
                OUTER_JOB_QUERY,
                1,
                0,
            ) == 0
            {
                return Err("child_start_failed");
            }
            let query = Handle::checked(query, "child_start_failed")?;
            let security = SECURITY_ATTRIBUTES {
                nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
                lpSecurityDescriptor: null_mut(),
                bInheritHandle: 1,
            };
            let (mut read, mut write) = (null_mut(), null_mut());
            if CreatePipe(&mut read, &mut write, &security, 0) == 0 {
                return Err("child_start_failed");
            }
            let read = Handle::checked(read, "child_start_failed")?;
            let write = Handle::checked(write, "child_start_failed")?;
            if SetHandleInformation(write.0, HANDLE_FLAG_INHERIT, 0) == 0 {
                return Err("child_start_failed");
            }
            let (mut status_read, mut status_write) = (null_mut(), null_mut());
            if CreatePipe(
                &mut status_read,
                &mut status_write,
                &security,
                crate::bootstrap::MAX_TOTAL_BYTES as u32,
            ) == 0
            {
                return Err("child_start_failed");
            }
            let status_read = Handle::checked(status_read, "child_start_failed")?;
            let status_write = Handle::checked(status_write, "child_start_failed")?;
            if SetHandleInformation(status_read.0, HANDLE_FLAG_INHERIT, 0) == 0 {
                return Err("child_start_failed");
            }
            // A windowless Python process still needs valid standard handles.
            // Inherit the null device, lifetime reader, bootstrap writer and
            // query-only Job reference. The status reader stays here.
            let null_device = Handle::checked(
                CreateFileW(
                    wide(std::ffi::OsStr::new("NUL")).as_ptr(),
                    GENERIC_READ | GENERIC_WRITE,
                    FILE_SHARE_READ | FILE_SHARE_WRITE,
                    &security,
                    OPEN_EXISTING,
                    FILE_ATTRIBUTE_NORMAL,
                    null_mut(),
                ),
                "child_start_failed",
            )?;
            let mut inherited = [read.0, status_write.0, null_device.0, query.0];
            let mut attributes = Attributes::new(&mut inherited)?;
            let mut startup: STARTUPINFOEXW = zeroed();
            startup.StartupInfo.cb = size_of::<STARTUPINFOEXW>() as u32;
            startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
            startup.StartupInfo.hStdInput = null_device.0;
            startup.StartupInfo.hStdOutput = null_device.0;
            startup.StartupInfo.hStdError = null_device.0;
            startup.lpAttributeList = attributes.raw();
            let mut environment: std::collections::BTreeMap<OsString, OsString> =
                std::env::vars_os()
                    .filter(|(key, _)| {
                        !matches!(
                            key.to_string_lossy().to_ascii_uppercase().as_str(),
                            "PYTHONPATH"
                                | "PYTHONHOME"
                                | "LOCAL_ANALYTICS_DATA_DIR"
                                | "BRAIN_PARENT_LIFETIME_HANDLE"
                                | "BRAIN_BOOTSTRAP_STATUS_HANDLE"
                                | "BRAIN_OUTER_JOB_QUERY_HANDLE"
                                | "LOCAL_PROVISIONING_HANDOFF_TOKEN"
                                | "LOCAL_PROVISIONING_EXTENSION_ID"
                        )
                    })
                    .collect();
            environment.insert(
                "LOCAL_ANALYTICS_DATA_DIR".into(),
                data.as_os_str().to_owned(),
            );
            environment.insert(
                "BRAIN_PARENT_LIFETIME_HANDLE".into(),
                (read.0 as usize).to_string().into(),
            );
            environment.insert(
                "BRAIN_BOOTSTRAP_STATUS_HANDLE".into(),
                (status_write.0 as usize).to_string().into(),
            );
            environment.insert(
                "BRAIN_OUTER_JOB_QUERY_HANDLE".into(),
                (query.0 as usize).to_string().into(),
            );
            environment.insert("LOCAL_PROVISIONING_HANDOFF_TOKEN".into(), handoff.into());
            environment.insert(
                "LOCAL_PROVISIONING_EXTENSION_ID".into(),
                env!("BRIDGE_EXTENSION_ID").into(),
            );
            let mut environment_wide = Vec::new();
            for (key, value) in environment {
                environment_wide.extend(key.encode_wide());
                environment_wide.push(b'=' as u16);
                environment_wide.extend(value.encode_wide());
                environment_wide.push(0);
            }
            environment_wide.push(0);
            // Keep canonical paths for owner checks, but launch with the equivalent
            // ordinary path when possible. Frozen Python's template loader joins
            // resource names with '/', which verbatim Windows paths prohibit.
            let launch_image = dunce::simplified(image);
            let application = wide(launch_image.as_os_str());
            let mut command =
                wide(OsString::from(format!("\"{}\" --brain", launch_image.display())).as_os_str());
            let directory = wide(
                launch_image
                    .parent()
                    .ok_or("invalid_installation")?
                    .as_os_str(),
            );
            let mut process: PROCESS_INFORMATION = zeroed();
            if CreateProcessW(
                application.as_ptr(),
                command.as_mut_ptr(),
                null(),
                null(),
                1,
                CREATE_SUSPENDED
                    | CREATE_NO_WINDOW
                    | CREATE_UNICODE_ENVIRONMENT
                    | EXTENDED_STARTUPINFO_PRESENT,
                environment_wide.as_ptr().cast(),
                directory.as_ptr(),
                &startup.StartupInfo,
                &mut process,
            ) == 0
            {
                return Err("child_start_failed");
            }
            let process_handle = Handle::checked(process.hProcess, "child_start_failed")?;
            let thread = Handle::checked(process.hThread, "child_start_failed")?;
            // The child cannot execute until containment has succeeded.
            if AssignProcessToJobObject(job.0, process_handle.0) == 0
                || ResumeThread(thread.0) == u32::MAX
            {
                TerminateProcess(process_handle.0, 1);
                WaitForSingleObject(process_handle.0, 5000);
                return Err("child_start_failed");
            }
            Ok(Self {
                process: process_handle,
                job,
                lifetime: Some(write),
                status: Some(status_read),
                reports: Reports::default(),
                kept: Vec::new(),
                pid: process.dwProcessId,
            })
        }
    }
    /// The status bytes without the failure lines, and whether the program has closed the pipe.
    pub fn bootstrap_bytes(&mut self) -> Result<(Vec<u8>, bool)> {
        let (bytes, closed) = self.status_bytes()?;
        let mut rest = std::mem::take(&mut self.kept);
        rest.extend(self.reports.split(&bytes));
        if closed {
            rest.extend(self.reports.unfinished());
        }
        Ok((rest, closed))
    }
    /// Whether the program has said that the saved messages are open.
    pub fn opened(&self) -> bool {
        self.reports.opened
    }
    /// The failures that the program has reported since the last call.
    pub fn reports(&mut self) -> Result<Vec<Report>> {
        if self.status.is_some() {
            self.kept = self.bootstrap_bytes()?.0;
            if self.kept.len() > crate::bootstrap::MAX_TOTAL_BYTES {
                return Err("bootstrap_bytes_invalid");
            }
        }
        Ok(self.reports.take())
    }
    fn status_bytes(&self) -> Result<(Vec<u8>, bool)> {
        let status = self.status.as_ref().ok_or("child_status_closed")?;
        unsafe {
            let mut available = 0;
            if PeekNamedPipe(
                status.0,
                null_mut(),
                0,
                null_mut(),
                &mut available,
                null_mut(),
            ) == 0
            {
                return if GetLastError() == ERROR_BROKEN_PIPE {
                    Ok((Vec::new(), true))
                } else {
                    Err("child_status_unavailable")
                };
            }
            if available == 0 {
                return Ok((Vec::new(), false));
            }
            if available as usize > crate::bootstrap::MAX_TOTAL_BYTES {
                return Err("bootstrap_bytes_invalid");
            }
            let mut bytes = vec![0u8; available as usize];
            let mut received = 0;
            if ReadFile(
                status.0,
                bytes.as_mut_ptr(),
                available,
                &mut received,
                null_mut(),
            ) == 0
            {
                return Err("child_status_unavailable");
            }
            bytes.truncate(received as usize);
            Ok((bytes, false))
        }
    }
    pub fn exit_code(&self) -> Result<Option<u32>> {
        unsafe {
            match WaitForSingleObject(self.process.0, 0) {
                WAIT_TIMEOUT => Ok(None),
                WAIT_OBJECT_0 => {
                    let mut code = 0;
                    if GetExitCodeProcess(self.process.0, &mut code) == 0 {
                        return Err("child_inspection_failed");
                    }
                    Ok(Some(code))
                }
                _ => Err("child_inspection_failed"),
            }
        }
    }
    /// Observe only this owned process; a missing listener never establishes exit.
    /// None is a deadline or Quit, and must never authorize a replacement.
    pub fn wait_for_exit(
        &self,
        timeout: std::time::Duration,
        quitting: &std::sync::atomic::AtomicBool,
    ) -> Result<Option<u32>> {
        use std::sync::atomic::Ordering;
        let deadline = awake_now() + timeout;
        loop {
            if quitting.load(Ordering::SeqCst) {
                return Ok(None);
            }
            if let Some(code) = self.exit_code()? {
                return Ok(Some(code));
            }
            let remaining = deadline.saturating_duration_since(awake_now());
            if remaining.is_zero() {
                return Ok(None);
            }
            std::thread::sleep(remaining.min(std::time::Duration::from_millis(100)));
        }
    }
    /// Ask this owned child to drain and wait for its actual OS process exit.
    /// A deadline leaves containment alive; it never forces a servicing boundary.
    pub fn stop_gracefully(&mut self, timeout: std::time::Duration) -> Result<Option<u32>> {
        self.lifetime.take();
        // Closing this reader also unblocks a status write during cancellation.
        self.status.take();
        self.wait_for_exit(timeout, &std::sync::atomic::AtomicBool::new(false))
    }
    pub fn stop_for_servicing(
        &mut self,
        receipt: &mut crate::bootstrap::ShutdownReceipt,
        timeout: std::time::Duration,
        quitting: &std::sync::atomic::AtomicBool,
    ) -> Result<bool> {
        use std::sync::atomic::Ordering;
        self.lifetime.take();
        let deadline = awake_now() + timeout;
        loop {
            let (bytes, closed) = self.bootstrap_bytes()?;
            receipt.receive(&bytes)?;
            if quitting.load(Ordering::SeqCst) {
                return Ok(false);
            }
            if let Some(code) = self.exit_code()? {
                // The child can write its tail between the first read and exit.
                let (mut bytes, _) = self.bootstrap_bytes()?;
                bytes.extend(self.reports.unfinished());
                receipt.receive(&bytes)?;
                let drained = self.drained()?;
                if code != 0 {
                    return Err("servicing_child_exit_failed");
                }
                receipt.require_drained()?;
                if drained {
                    return Ok(true);
                }
                if awake_now() >= deadline {
                    return Err("servicing_owned_processes_remain");
                }
                std::thread::sleep(std::time::Duration::from_millis(10));
                continue;
            }
            if closed && !receipt.confirmed() {
                receipt.require_drained()?;
            }
            if awake_now() >= deadline {
                return Err("servicing_child_exit_timeout");
            }
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
    }
    /// Whether the program and every process that it started have ended by themselves.
    pub fn drained(&self) -> Result<bool> {
        let mut accounting: JOBOBJECT_BASIC_ACCOUNTING_INFORMATION = unsafe { zeroed() };
        if unsafe {
            QueryInformationJobObject(
                self.job.0,
                JobObjectBasicAccountingInformation,
                &mut accounting as *mut _ as _,
                size_of::<JOBOBJECT_BASIC_ACCOUNTING_INFORMATION>() as u32,
                null_mut(),
            )
        } == 0
        {
            return Err("child_inspection_failed");
        }
        Ok(accounting.ActiveProcesses == 0)
    }
    pub fn stop(&mut self) -> bool {
        if matches!(
            self.stop_gracefully(std::time::Duration::from_secs(15)),
            Ok(Some(_))
        ) {
            return true;
        }
        unsafe {
            TerminateJobObject(self.job.0, 1);
            WaitForSingleObject(self.process.0, 5000);
        }
        false
    }
}
impl Drop for Brain {
    fn drop(&mut self) {
        self.stop();
    }
}

/// Windows ends processes in descending level order, and a child starts at 0x280.
pub const SESSION_END_LEVEL: u32 = 0x300;

/// Receive a Windows session end before the service this process supervises.
pub fn end_session_before_children() -> bool {
    unsafe { SetProcessShutdownParameters(SESSION_END_LEVEL, 0) != 0 }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn session_end_reaches_this_process_before_a_default_level_child() {
        let (mut level, mut flags) = (0, 0);
        assert!(end_session_before_children());
        assert!(unsafe { GetProcessShutdownParameters(&mut level, &mut flags) } != 0);
        assert_eq!((level, flags), (SESSION_END_LEVEL, 0));
        assert!((0x281..=0x3ff).contains(&level));
    }

    #[test]
    fn servicing_diagnostics_refuse_dynamic_values_and_are_bounded() {
        assert!(servicing_marker("windows_stage_failed").is_some());
        for invalid in [
            "",
            "https://example.test/",
            "C:\\data",
            "failure: private",
            "active\nsecret",
        ] {
            assert!(servicing_marker(invalid).is_none());
        }
        assert!(servicing_marker(&"a".repeat(65)).is_none());
    }
    #[test]
    fn servicing_observation_is_a_passive_owned_window_property() {
        use windows_sys::Win32::UI::WindowsAndMessaging::*;
        let window = unsafe {
            CreateWindowExW(
                0,
                wide(std::ffi::OsStr::new("STATIC")).as_ptr(),
                wide(std::ffi::OsStr::new("")).as_ptr(),
                0,
                0,
                0,
                0,
                0,
                HWND_MESSAGE,
                null_mut(),
                null_mut(),
                null(),
            )
        };
        assert!(!window.is_null());
        struct Window(HWND);
        impl Drop for Window {
            fn drop(&mut self) {
                unsafe {
                    DestroyWindow(self.0);
                }
            }
        }
        let _owned = Window(window);
        observe_servicing(window, "windows_stage_failed");
        let marker = servicing_marker("windows_stage_failed").unwrap();
        assert!(!unsafe { GetPropW(window, marker.as_ptr()) }.is_null());
        let rejected: Result<()> = Err("optional_broker_launch");
        assert_eq!(observe_servicing_result(window, rejected), rejected);
        let rejection = servicing_marker("optional_broker_launch").unwrap();
        assert!(!unsafe { GetPropW(window, rejection.as_ptr()) }.is_null());
        assert_eq!(observe_servicing_result(window, Ok(17)), Ok(17));
        let spawn_failure: Result<()> = Err("optional_owner_unavailable");
        assert_eq!(
            observe_servicing_result(window, spawn_failure),
            spawn_failure
        );
        let spawn_marker = servicing_marker("optional_owner_unavailable").unwrap();
        assert!(!unsafe { GetPropW(window, spawn_marker.as_ptr()) }.is_null());
        observe_servicing(window, "private value");
        let invalid = wide(std::ffi::OsStr::new("OFCA.Servicing.private value"));
        assert!(unsafe { GetPropW(window, invalid.as_ptr()) }.is_null());
    }
    #[test]
    fn a_program_on_the_port_gets_the_name_that_task_manager_shows() {
        let windows = windows_directory().unwrap();
        let own = Path::new("C:\\Apps\\Brain.exe");
        let facts = |file: &str, image: Option<&str>, same_user, description: Option<&str>| Facts {
            pid: 4242,
            file: Some(file.into()),
            image: image.map(PathBuf::from),
            same_user,
            description: description.map(str::to_owned),
        };
        let program = |name: &str| Holder::Program(name.into());
        for (facts, expected) in [
            (
                facts(
                    "Spotify.exe",
                    Some("C:\\Apps\\Spotify.exe"),
                    Some(true),
                    Some("Spotify"),
                ),
                program("Spotify"),
            ),
            (
                facts(
                    "server.exe",
                    Some("C:\\Apps\\server.exe"),
                    Some(true),
                    Some(" "),
                ),
                program("server"),
            ),
            (facts("server.exe", None, None, None), program("server")),
            (
                facts("Brain.exe", Some("C:\\Other\\Brain.exe"), Some(true), None),
                Holder::OwnCopy,
            ),
            (
                facts("Brain.exe", Some("C:\\Other\\Brain.exe"), Some(false), None),
                Holder::OtherAccount,
            ),
            (facts("brain.exe", None, None, None), Holder::OtherAccount),
            (
                facts(
                    "x.exe",
                    Some("C:\\x.exe"),
                    Some(true),
                    Some("Conversation Analytics"),
                ),
                Holder::OwnCopy,
            ),
            (facts("svchost.exe", None, None, None), Holder::Windows),
        ] {
            assert_eq!(holder(facts, own, &windows), expected);
        }
        let inside = windows.join("System32").join("spoolsv.exe");
        let service = facts("spoolsv.exe", inside.to_str(), Some(true), Some("Spooler"));
        assert_eq!(holder(service, own, &windows), Holder::Windows);
        for (pid, file, expected) in [
            (4, Some("System"), Holder::Windows),
            (0, None, Holder::Windows),
            (4242, None, Holder::Unknown),
        ] {
            let facts = Facts {
                pid,
                file: file.map(Into::into),
                image: None,
                same_user: None,
                description: None,
            };
            assert_eq!(holder(facts, own, &windows), expected);
        }
        // The system's own table and files answer for real processes.
        let notepad = windows.join("System32").join("cmd.exe");
        assert!(file_description(&notepad).is_some_and(|name| !name.is_empty()));
        let current = std::env::current_exe().unwrap();
        assert_eq!(
            process_file(std::process::id()).as_deref(),
            current.file_name().unwrap().to_str()
        );
    }

    #[test]
    fn missing_room_counts_this_users_free_space_also_before_the_folder_exists() {
        let folder = std::env::temp_dir().join("ofca-room-that-does-not-exist");
        assert_eq!(missing_room(&folder, 1), 0);
        assert!(missing_room(&folder, u64::MAX) > 1 << 60);
    }

    #[test]
    fn the_awake_clock_moves_while_the_computer_is_awake() {
        let started = awake_now();
        std::thread::sleep(std::time::Duration::from_millis(60));
        let elapsed = awake_now() - started;
        assert!((40..5000).contains(&elapsed.as_millis()), "{elapsed:?}");
    }

    #[test]
    fn source_checkout_process_has_no_os_package_identity() {
        assert_eq!(package_identity().unwrap(), None);
    }
    #[test]
    fn native_owner_inspection_finds_real_ipv4_and_ipv6_listeners() {
        // A serial, fixed-port test exercises the OS table decoder and owner identity.
        let v4 = std::net::TcpListener::bind(("127.0.0.1", PORT))
            .expect("qualification port must be free");
        let v6 = std::net::TcpListener::bind(("::1", PORT)).expect("IPv6 must be available");
        let rows = listeners().unwrap();
        let image = std::env::current_exe().unwrap().canonicalize().unwrap();
        let sid = current_sid().unwrap();
        assert!(rows
            .iter()
            .any(|r| r.address == "127.0.0.1".parse::<IpAddr>().unwrap()
                && r.pid == std::process::id()
                && r.image == image
                && r.sid == sid));
        assert!(rows
            .iter()
            .any(|r| r.address == "::1".parse::<IpAddr>().unwrap() && r.pid == std::process::id()));
        drop((v4, v6));
    }
}
