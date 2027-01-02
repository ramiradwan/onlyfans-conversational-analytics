//! OS process qualification only; excluded from production builds and packaging.
#![allow(dead_code)]
#[path = "../../src/bootstrap.rs"]
mod bootstrap;
#[path = "../../src/deployment.rs"]
mod deployment;
#[path = "../../src/policy.rs"]
mod policy;
#[path = "../../src/recovery.rs"]
mod recovery;
#[path = "../../src/windows.rs"]
mod windows;

const REPORT: &[u8] = b"{\"schema\":\"ofca-failure/v1\",\"part\":\"start\",\"code\":\"saved_data_newer\",\"error\":\"StartupRefused\",\"module\":\"app.core.startup_maintenance\",\"line\":1,\"count\":1,\"ref\":\"4f2a9c01\",\"ends\":true,\"needs\":0}\n";

/// Do what the test has written down for this start: one line for each.
fn follow(plan: &str, data: &std::path::Path, send: impl Fn(&[u8]) + Send + 'static) {
    use std::io::{Read, Write};
    let starts = std::fs::read(data.join("starts")).unwrap_or_default();
    std::fs::write(data.join("starts"), [&starts[..], b"."].concat()).unwrap();
    let step = plan
        .lines()
        .nth(starts.len())
        .expect("no start was planned");
    if step == "ends" {
        std::process::exit(3);
    }
    if step == "reports" {
        send(REPORT);
        std::process::exit(78);
    }
    assert!(step.starts_with("serves"));
    let listener = std::net::TcpListener::bind(("127.0.0.1", policy::PORT)).unwrap();
    send(b"{\"schema\":\"ofca-bootstrap-status/v1\",\"seq\":3,\"phase\":\"ready-to-check-listener\",\"reason\":null}\n");
    if step == "serves" {
        send(include_bytes!(
            "../../../../shared/bootstrap-status/opened.ndjson"
        ));
    }
    let reports = step == "serves and reports";
    let data = data.to_owned();
    // The program itself goes on and ends with its parent.
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let (mut stream, mut request) = (stream.unwrap(), Vec::new());
            // The body is the only closing brace of the request.
            while !request.ends_with(b"}") {
                let mut bytes = [0; 1024];
                let read = stream.read(&mut bytes).unwrap();
                assert_ne!(read, 0);
                request.extend_from_slice(&bytes[..read]);
            }
            let request = String::from_utf8(request).unwrap();
            let body = request.split("\r\n\r\n").nth(1).unwrap();
            let body: serde_json::Value = serde_json::from_str(body).unwrap();
            let (status, word, body) = if body == serde_json::json!({"journey_id": null}) {
                let body = format!("{{\"entry_code\":\"{}\"}}", "A".repeat(43));
                ("200 OK", "admitted", body)
            } else {
                let body = "{\"detail\":\"setup_selection_required\"}".to_owned();
                ("409 Conflict", "refused", body)
            };
            let asked = std::fs::read_to_string(data.join("asked")).unwrap_or_default();
            std::fs::write(data.join("asked"), format!("{asked}{word}\n")).unwrap();
            if reports {
                send(REPORT);
            }
            write!(
                stream,
                "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            )
            .unwrap();
        }
    });
}

fn main() {
    let args: Vec<_> = std::env::args_os().collect();
    let data = std::path::PathBuf::from(std::env::var_os("LOCAL_ANALYTICS_DATA_DIR").unwrap());
    if args.get(1).is_some_and(|arg| arg == "--descendant") {
        std::thread::sleep(std::time::Duration::from_millis(1500));
        return;
    }
    if args.get(1).is_some_and(|arg| arg == "--supervise") {
        let image = std::env::current_exe().unwrap().canonicalize().unwrap();
        assert!(image.as_os_str().to_string_lossy().starts_with(r"\\?\"));
        let _child = windows::Brain::start(&image, &data, "test-lifetime").unwrap();
        loop {
            std::thread::sleep(std::time::Duration::from_secs(1));
        }
    }
    assert_eq!(args.len(), 2);
    assert_eq!(args[1], "--brain");
    let status: usize = std::env::var("BRAIN_BOOTSTRAP_STATUS_HANDLE")
        .unwrap()
        .parse()
        .unwrap();
    unsafe {
        use windows_sys::Win32::{Foundation::*, Storage::FileSystem::*};
        assert_eq!(GetFileType(status as _), FILE_TYPE_PIPE);
        assert_ne!(SetHandleInformation(status as _, HANDLE_FLAG_INHERIT, 0), 0);
        let frames = b"{\"schema\":\"ofca-bootstrap-status/v1\",\"seq\":1,\"phase\":\"starting\",\"reason\":null}\n{\"schema\":\"ofca-bootstrap-status/v1\",\"seq\":2,\"phase\":\"checking\",\"reason\":null}\n";
        let mut written = 0;
        assert_ne!(
            WriteFile(
                status as _,
                frames.as_ptr(),
                frames.len() as u32,
                &mut written,
                std::ptr::null_mut()
            ),
            0
        );
        assert_eq!(written as usize, frames.len());
        if let Ok(plan) = std::fs::read_to_string(data.join("plan")) {
            follow(&plan, &data, move |bytes| {
                let mut written = 0;
                let (start, length) = (bytes.as_ptr(), bytes.len() as u32);
                let sent = WriteFile(
                    status as _,
                    start,
                    length,
                    &mut written,
                    std::ptr::null_mut(),
                );
                assert!(sent != 0 && written == length);
            });
        }
        if data.join("servicing").exists() {
            let ready = b"{\"schema\":\"ofca-bootstrap-status/v1\",\"seq\":3,\"phase\":\"ready-to-check-listener\",\"reason\":null}\n";
            assert_ne!(
                WriteFile(
                    status as _,
                    ready.as_ptr(),
                    ready.len() as u32,
                    &mut written,
                    std::ptr::null_mut()
                ),
                0
            );
        }
    }
    // Qualification uses a short ordinary install path. The child must receive
    // that form, so Python resource loaders can safely join relative assets.
    assert!(!std::env::current_exe()
        .unwrap()
        .as_os_str()
        .to_string_lossy()
        .starts_with(r"\\?\"));
    // The production parent must supply usable streams even without a console.
    // A missing stdout breaks Python/Uvicorn initialization before the listener.
    unsafe {
        use windows_sys::Win32::{
            Foundation::INVALID_HANDLE_VALUE,
            Storage::FileSystem::{ReadFile, WriteFile},
            System::Console::{
                GetStdHandle, STD_ERROR_HANDLE, STD_INPUT_HANDLE, STD_OUTPUT_HANDLE,
            },
        };
        for stream in [STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE] {
            let handle = GetStdHandle(stream);
            assert!(!handle.is_null() && handle != INVALID_HANDLE_VALUE);
            let mut transferred = 0;
            let mut bytes = *b"x";
            if stream == STD_INPUT_HANDLE {
                assert_ne!(
                    ReadFile(
                        handle,
                        bytes.as_mut_ptr(),
                        1,
                        &mut transferred,
                        std::ptr::null_mut()
                    ),
                    0
                );
                assert_eq!(transferred, 0);
            } else {
                assert_ne!(
                    WriteFile(
                        handle,
                        bytes.as_ptr(),
                        1,
                        &mut transferred,
                        std::ptr::null_mut()
                    ),
                    0
                );
                assert_eq!(transferred, 1);
            }
        }
    }
    if let Ok(code) = std::fs::read_to_string(data.join("delayed-exit")) {
        let listener = std::net::TcpListener::bind(("127.0.0.1", policy::PORT)).unwrap();
        std::fs::write(data.join("started"), std::process::id().to_string()).unwrap();
        while !data.join("close-listener").is_file() {
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
        drop(listener);
        std::fs::write(data.join("listener-closed"), b"closed").unwrap();
        std::thread::sleep(std::time::Duration::from_millis(500));
        std::process::exit(code.parse().unwrap());
    }
    std::fs::write(data.join("started"), std::process::id().to_string()).unwrap();
    let _descendant = if data.join("spawn-descendant").exists() {
        Some(
            std::process::Command::new(std::env::current_exe().unwrap())
                .arg("--descendant")
                .spawn()
                .unwrap(),
        )
    } else {
        None
    };
    let raw: usize = std::env::var("BRAIN_PARENT_LIFETIME_HANDLE")
        .unwrap()
        .parse()
        .unwrap();
    let mut buffer = [0u8; 1];
    let mut read = 0;
    unsafe {
        windows_sys::Win32::Storage::FileSystem::ReadFile(
            raw as _,
            buffer.as_mut_ptr(),
            1,
            &mut read,
            std::ptr::null_mut(),
        );
    }
    if let Ok(delay) = std::fs::read_to_string(data.join("drain-delay")) {
        std::thread::sleep(std::time::Duration::from_millis(delay.parse().unwrap()));
    }
    if let Ok(tail) = std::fs::read(data.join("servicing")) {
        if !tail.is_empty() {
            unsafe {
                use windows_sys::Win32::Storage::FileSystem::WriteFile;
                let mut written = 0;
                assert_ne!(
                    WriteFile(
                        status as _,
                        tail.as_ptr(),
                        tail.len() as u32,
                        &mut written,
                        std::ptr::null_mut()
                    ),
                    0
                );
            }
        }
    }
    std::fs::write(data.join("graceful"), b"parent closed").unwrap();
}
