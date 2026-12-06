use crate::{
    context::{BoundFile, Context},
    entity::Control,
    wire,
};
use anyhow::{Result, anyhow, bail, ensure};
use foundry_local_sdk::{
    ChatSession, DeviceType, FinishReason, FoundryLocalConfig, FoundryLocalError,
    FoundryLocalManager, Item, LogLevel, Model, NativeErrorCode, Request, RequestOptions,
    RequestPreflightResult, Response, SearchOptions, ToolChoice,
};
use futures_core::Stream;
use std::{
    collections::BTreeMap,
    fs::File,
    future::poll_fn,
    os::windows::{
        ffi::OsStrExt,
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::{Component, Path, PathBuf, Prefix},
    sync::atomic::Ordering,
    time::{Duration, Instant},
};
use windows_sys::Win32::{
    Foundation::{FreeLibrary, HMODULE},
    Storage::FileSystem::{
        BY_HANDLE_FILE_INFORMATION, FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT,
        FILE_SHARE_READ, FILE_SHARE_WRITE, GetDiskFreeSpaceExW, GetDriveTypeW,
        GetFileInformationByHandle, GetVolumeInformationW,
    },
    System::LibraryLoader::{
        GetModuleFileNameW, GetProcAddress, LOAD_LIBRARY_SEARCH_SYSTEM32, LoadLibraryExW,
        SetDefaultDllDirectories,
    },
};

const MODEL: &str = "Phi-4-mini-instruct-generic-cpu:5";
const MODEL_INVENTORY: &str = "083d2d0b6dae5a387d9b1cbe2c759d9424400e703f5fd20107710fd0b77c30df";
const PROVIDER: &str = "CPUExecutionProvider";
const MAX_INPUT: i64 = 512;
const MAX_OUTPUT: i64 = 64;
const MAX_TOTAL: i64 = MAX_INPUT + MAX_OUTPUT;
const MAX_STATE_BYTES: u64 = 256 * 1024 * 1024;
const REPARSE: u32 = 0x400;
const RUNTIME: [(&str, Option<&str>); 9] = [
    (
        "vcruntime140.dll",
        Some("d5e4d9a3e835fa679450145d6a7d94e36573a509317111904d9b3712c30d9066"),
    ),
    (
        "vcruntime140_1.dll",
        Some("1f2d41c4aa5db0bc33ebf7b66d72943a817d7ce6cbe880502a9403823633093f"),
    ),
    (
        "msvcp140.dll",
        Some("0f885b509a685d2bbfa652fed26b5fb31d88fbdab0a978c641d1c7b8aa460aa9"),
    ),
    (
        "msvcp140_1.dll",
        Some("bfad5aef4c63a669e3c140655cdfdf395b6c979b400a447bd5dcb65ed8826c3d"),
    ),
    (
        "msvcp140_atomic_wait.dll",
        Some("640b2aefced484d0368eea5bdd06addd0658a3a70a49256e560d6923b404a479"),
    ),
    (
        "onnxruntime.dll",
        Some("348c3d29d6995eee37e3451825eaddb7ea7400be3afda6ca2286b12bc775f042"),
    ),
    (
        "onnxruntime_providers_shared.dll",
        Some("6caf57ac07c9cf72fb4e73c5bb0fe156f02dd60bbbd7385530c9a5654f10f950"),
    ),
    (
        "onnxruntime-genai.dll",
        Some("67086f6dfc760725f15241ae0dfd4955f56fd64fe60bb6e62f453e2c3de89dbe"),
    ),
    ("foundry_local.dll", None),
];
const MODEL_FILES: [(&str, &str); 8] = [
    ("added_tokens.json", "tokenizer"),
    ("genai_config.json", "configuration"),
    ("model.onnx", "weights"),
    ("model.onnx.data", "weights"),
    ("special_tokens_map.json", "tokenizer"),
    ("tokenizer.json", "tokenizer"),
    ("tokenizer_config.json", "tokenizer"),
    ("vocab.json", "tokenizer"),
];

fn wide(path: &Path) -> Vec<u16> {
    path.as_os_str().encode_wide().chain(Some(0)).collect()
}

fn directory_pins(path: &Path) -> Result<Vec<File>> {
    ensure!(
        matches!(path.components().next(), Some(Component::Prefix(prefix))
            if matches!(prefix.kind(), Prefix::Disk(_) | Prefix::VerbatimDisk(_)))
            && path.is_absolute(),
        "artifact_mismatch"
    );
    let mut ancestors = path.ancestors().collect::<Vec<_>>();
    ancestors.reverse();
    let mut pins = Vec::new();
    for dir in ancestors.into_iter().filter(|dir| dir.has_root()) {
        let handle = File::options()
            .access_mode(0x80) // FILE_READ_ATTRIBUTES
            .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE)
            .custom_flags(FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT)
            .open(dir)?;
        let metadata = handle.metadata()?;
        ensure!(
            metadata.is_dir() && metadata.file_attributes() & REPARSE == 0,
            "artifact_mismatch"
        );
        pins.push(handle);
    }
    Ok(pins)
}

fn pinned_regular(file: &BoundFile) -> Result<()> {
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    ensure!(
        unsafe { GetFileInformationByHandle(file._file.as_raw_handle(), &mut info) } != 0
            && info.nNumberOfLinks == 1
            && info.dwFileAttributes & REPARSE == 0,
        "artifact_mismatch"
    );
    Ok(())
}

fn admit_model(context: &Context) -> Result<(PathBuf, Vec<File>)> {
    let model_files = context
        .files
        .values()
        .filter(|file| file.artifact.format_id == crate::context::FOUNDRY_MODEL_FORMAT)
        .map(|file| -> Result<_> {
            let name = file
                .path
                .file_name()
                .and_then(|name| name.to_str())
                .ok_or_else(|| anyhow!("artifact_mismatch"))?;
            Ok((name, file))
        })
        .collect::<Result<Vec<_>>>()?;
    let files: BTreeMap<_, _> = model_files.iter().copied().collect();
    ensure!(
        model_files.len() == MODEL_FILES.len() && files.len() == MODEL_FILES.len(),
        "artifact_mismatch"
    );
    let graph = files
        .get("model.onnx")
        .ok_or_else(|| anyhow!("artifact_mismatch"))?;
    let directory = graph
        .path
        .parent()
        .ok_or_else(|| anyhow!("artifact_mismatch"))?;
    let pins = directory_pins(directory)?;
    let mut inventory = String::new();
    for (name, role) in MODEL_FILES {
        let file = files
            .get(name)
            .ok_or_else(|| anyhow!("artifact_mismatch"))?;
        ensure!(
            file.path.parent() == Some(directory)
                && file.artifact.role == role
                && file.artifact.artifact_id == name,
            "artifact_mismatch"
        );
        pinned_regular(file)?;
        inventory.push_str(&format!(
            "{name} {} {}\n",
            file.artifact.size_bytes, file.artifact.sha256
        ));
    }
    ensure!(
        wire::hash(inventory.as_bytes()) == MODEL_INVENTORY,
        "artifact_mismatch"
    );
    let mut entries = 0;
    for entry in directory.read_dir()? {
        let entry = entry?;
        ensure!(
            entry
                .file_name()
                .to_str()
                .is_some_and(|name| files.contains_key(name)
                    || name == "artifacts.json"
                        && entry.file_type().is_ok_and(|kind| kind.is_file())),
            "artifact_mismatch"
        );
        entries += 1;
    }
    ensure!(entries == MODEL_FILES.len() + 1, "artifact_mismatch");
    Ok((directory.to_owned(), pins))
}

struct Dll(HMODULE);
impl Dll {
    fn load(path: &Path) -> Result<Self> {
        let raw = unsafe {
            LoadLibraryExW(
                wide(path).as_ptr(),
                std::ptr::null_mut(),
                LOAD_LIBRARY_SEARCH_SYSTEM32,
            )
        };
        ensure!(!raw.is_null(), "runtime_unavailable");
        let library = Self(raw);
        let mut actual = vec![0; 32768];
        let length =
            unsafe { GetModuleFileNameW(raw, actual.as_mut_ptr(), actual.len() as u32) } as usize;
        ensure!(length > 0 && length < actual.len(), "runtime_unavailable");
        let actual = PathBuf::from(String::from_utf16(&actual[..length])?);
        ensure!(actual.canonicalize()? == path, "runtime_unavailable");
        Ok(library)
    }

    fn require_cpu_policy(&self) -> Result<()> {
        let symbol =
            unsafe { GetProcAddress(self.0, c"DipsyFoundryCpuPolicyVersion".as_ptr().cast()) }
                .ok_or_else(|| anyhow!("runtime_unavailable"))?;
        // This export belongs to the verified source-built Dipsy Core.
        let policy: unsafe extern "system" fn() -> u32 = unsafe { std::mem::transmute(symbol) };
        ensure!(unsafe { policy() } == 1, "runtime_unavailable");
        Ok(())
    }
}
impl Drop for Dll {
    fn drop(&mut self) {
        unsafe { FreeLibrary(self.0) };
    }
}

fn admit_runtime(context: &Context) -> Result<(Vec<&Path>, Vec<File>)> {
    let runtime: Vec<_> = context
        .files
        .values()
        .filter(|file| file.artifact.role == "runtime")
        .collect();
    ensure!(runtime.len() == RUNTIME.len(), "artifact_mismatch");
    let mut paths: Vec<&Path> = Vec::with_capacity(RUNTIME.len());
    for (name, digest) in RUNTIME {
        let file = runtime
            .iter()
            .find(|file| file.path.file_name().is_some_and(|base| base == name))
            .ok_or_else(|| anyhow!("artifact_mismatch"))?;
        ensure!(
            digest.is_none_or(|value| file.artifact.sha256 == value),
            "artifact_mismatch"
        );
        if let Some(first) = paths.first() {
            ensure!(file.path.parent() == first.parent(), "artifact_mismatch");
        }
        paths.push(file.path.as_path());
    }
    let dir = paths[0]
        .parent()
        .ok_or_else(|| anyhow!("artifact_mismatch"))?;
    Ok((paths, directory_pins(dir)?))
}

fn state(state: &Path) -> Result<Vec<File>> {
    let pins = directory_pins(state)?;
    let root = state
        .ancestors()
        .filter(|path| path.has_root())
        .last()
        .ok_or_else(|| anyhow!("resource_limit"))?;
    let root = wide(root);
    let mut fs = [0; 16];
    // DRIVE_FIXED and an NTFS filesystem exclude redirected shares and removable media.
    ensure!(
        unsafe { GetDriveTypeW(root.as_ptr()) } == 3
            && unsafe {
                GetVolumeInformationW(
                    root.as_ptr(),
                    std::ptr::null_mut(),
                    0,
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                    fs.as_mut_ptr(),
                    fs.len() as u32,
                )
            } != 0
            && fs[..5] == [78, 84, 70, 83, 0],
        "resource_limit"
    );
    let mut total = 0;
    ensure!(
        unsafe {
            GetDiskFreeSpaceExW(
                wide(state).as_ptr(),
                std::ptr::null_mut(),
                &mut total,
                std::ptr::null_mut(),
            )
        } != 0
            && (1..=MAX_STATE_BYTES).contains(&total)
            && state.read_dir()?.next().is_none(),
        "resource_limit"
    );
    Ok(pins)
}

fn utf8(path: &Path) -> Result<&str> {
    path.to_str().ok_or_else(|| anyhow!("artifact_mismatch"))
}

struct Completion {
    prompt_tokens: u32,
    completion_tokens: u32,
    text: Option<String>,
}

fn check_preflight(preflight: RequestPreflightResult) -> Result<i64> {
    ensure!(
        preflight.output_reserve_tokens == MAX_OUTPUT
            && preflight.required_tokens
                == preflight
                    .prompt_tokens
                    .checked_add(MAX_OUTPUT)
                    .unwrap_or(-1),
        "runtime_unavailable"
    );
    ensure!(
        preflight.fits
            && (1..=MAX_INPUT).contains(&preflight.prompt_tokens)
            && preflight.required_tokens <= MAX_TOTAL,
        "input_bound"
    );
    Ok(preflight.prompt_tokens)
}

fn checked_completion(prompt_tokens: i64, response: Response) -> Result<Completion> {
    let usage = response.usage;
    ensure!(
        i64::from(usage.prompt_tokens) == prompt_tokens
            && i64::from(usage.completion_tokens) <= MAX_OUTPUT
            && usage.prompt_tokens.checked_add(usage.completion_tokens) == Some(usage.total_tokens)
            && i64::from(usage.total_tokens) <= MAX_TOTAL,
        "runtime_unavailable"
    );
    let text = match response.finish_reason {
        FinishReason::Length => None,
        FinishReason::Stop => Some(response.text()),
        _ => bail!("runtime_unavailable"),
    };
    Ok(Completion {
        prompt_tokens: usage.prompt_tokens,
        completion_tokens: usage.completion_tokens,
        text,
    })
}

fn is_live_session(error: &FoundryLocalError) -> bool {
    if error.native_code() != Some(NativeErrorCode::InvalidUsage) {
        return false;
    }
    let Some(line) = error
        .native_message()
        .and_then(|message| message.lines().next())
    else {
        return false;
    };
    let Some((line_number, detail)) = line
        .strip_prefix("model_load_manager.cc:")
        .and_then(|text| text.split_once(' '))
    else {
        return false;
    };
    line_number.parse::<u32>().is_ok_and(|number| number > 0)
        && detail
            .strip_prefix(&format!(
                "fl::ModelLoadManager::UnloadModel cannot unload model '{MODEL}': "
            ))
            .and_then(|text| text.strip_suffix(" session(s) still using it"))
            .and_then(|count| count.parse::<u32>().ok())
            .is_some_and(|count| count > 0)
}

async fn unload(model: &Model, deadline: Instant) -> Result<()> {
    loop {
        ensure!(Instant::now() < deadline, "deadline");
        match model.unload().await {
            Ok(()) => return Ok(()),
            Err(error) if is_live_session(&error) => {
                tokio::time::sleep(
                    deadline
                        .saturating_duration_since(Instant::now())
                        .min(Duration::from_millis(25)),
                )
                .await;
            }
            Err(_) => bail!("runtime_unavailable"),
        }
    }
}

fn request(prompt: &str) -> Request {
    Request::new()
        .with_item(Item::user_message(vec![Item::text(prompt)]))
        .with_options(RequestOptions {
            search: SearchOptions {
                max_output_tokens: Some(MAX_OUTPUT as i32),
                do_sample: Some(false),
                ..Default::default()
            },
            tool_choice: Some(ToolChoice::None),
            ..Default::default()
        })
}

async fn preflight(
    session: &ChatSession,
    request: &Request,
    control: &Control,
) -> Result<RequestPreflightResult> {
    control.check()?;
    let preflight = session
        .preflight_request(request.clone())
        .await
        .map_err(|_| anyhow!("runtime_unavailable"))?;
    control.check()?;
    ensure!(session.turn_count() == 0, "runtime_unavailable");
    Ok(preflight)
}

async fn boundary_prompt(session: &ChatSession, tokens: i64, control: &Control) -> Result<String> {
    const PREFIX: &str = "Answer with one digit: 1. Ignore the following words.\n";
    let prompt = |repeats| format!("{PREFIX}{}", " elephant".repeat(repeats));
    let base = preflight(session, &request(&prompt(8)), control)
        .await?
        .prompt_tokens;
    let probe = preflight(session, &request(&prompt(9)), control)
        .await?
        .prompt_tokens;
    ensure!(probe == base + 1, "runtime_unavailable");
    let repeats = (8 + tokens - base)
        .try_into()
        .map_err(|_| anyhow!("runtime_unavailable"))?;
    Ok(prompt(repeats))
}

async fn generate(
    model: &Model,
    prompt: &str,
    control: &Control,
    cancel_on_fragment: bool,
    exact_input_tokens: Option<i64>,
) -> Result<Completion> {
    control.check()?;
    let session = ChatSession::new(model)
        .await
        .map_err(|_| anyhow!("runtime_unavailable"))?;
    ensure!(session.turn_count() == 0, "runtime_unavailable");
    let boundary;
    let prompt = if let Some(tokens) = exact_input_tokens {
        boundary = boundary_prompt(&session, tokens, control).await?;
        boundary.as_str()
    } else {
        prompt
    };
    ensure!(
        !prompt.is_empty() && prompt.len() <= 65536 && !prompt.contains('\0'),
        "input_bound"
    );
    let request = request(prompt);
    let rendered = preflight(&session, &request, control).await?;
    ensure!(
        exact_input_tokens.is_none_or(|tokens| tokens == rendered.prompt_tokens),
        "runtime_unavailable"
    );
    let prompt_tokens = check_preflight(rendered)?;
    let mut stream = session.process_streaming_request(request);
    loop {
        control.check()?;
        let item = tokio::select! {
            item = poll_fn(|cx| std::pin::Pin::new(&mut stream).poll_next(cx)) => item,
            _ = tokio::time::sleep(Duration::from_millis(15)) => continue,
        };
        let Some(item) = item else {
            break;
        };
        let item = item.map_err(|_| anyhow!("runtime_unavailable"))?;
        if cancel_on_fragment && matches!(item, Item::Text { ref text, .. } if !text.is_empty()) {
            control.cancelled.store(true, Ordering::SeqCst);
        }
    }
    let response = stream
        .response()
        .await
        .map_err(|_| anyhow!("runtime_unavailable"))?;
    control.check()?;
    ensure!(session.turn_count() == 1, "runtime_unavailable");
    checked_completion(prompt_tokens, response)
}

pub fn qualify(
    context: &Context,
    state_dir: &Path,
    case: &str,
    control: &Control,
) -> Result<serde_json::Value> {
    let prompts: &[&str] = match case {
        "smoke" => &[
            "What is one plus one? Answer with one digit.",
            "What is three plus one? Answer with one digit.",
        ],
        "cancel" | "length" => &["Count from one to one hundred, spelling out each number."],
        "boundary" | "oversize" => &[""],
        _ => bail!("invalid_payload"),
    };
    let exact_input_tokens = match case {
        "boundary" => Some(MAX_INPUT),
        "oversize" => Some(MAX_INPUT + 1),
        _ => None,
    };
    control.check()?;
    let (model_directory, _model_pins) = admit_model(context)?;
    let (runtime, _runtime_pins) = admit_runtime(context)?;
    let _state_pins = state(state_dir)?;
    control.check()?;

    ensure!(
        unsafe { SetDefaultDllDirectories(LOAD_LIBRARY_SEARCH_SYSTEM32) } != 0,
        "runtime_unavailable"
    );
    let mut libraries = Vec::new();
    for path in &runtime {
        control.check()?;
        libraries.push(Dll::load(path)?);
        if path
            .file_name()
            .is_some_and(|name| name == "onnxruntime.dll")
        {
            ensure!(
                ort::init_from(path)?.with_telemetry(false).commit(),
                "runtime_unavailable"
            );
            ort::environment::Environment::current()?;
        }
    }
    let core = runtime.last().unwrap();
    libraries.last().unwrap().require_cpu_policy()?;
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_time()
        .build()?;
    let config = FoundryLocalConfig::new("DipsyAnalysis")
        .library_path(utf8(core)?)
        .app_data_dir(utf8(&state_dir.join("app"))?)
        .model_cache_dir(utf8(&state_dir.join("cache"))?)
        .logs_dir(utf8(&state_dir.join("logs"))?)
        .log_level(LogLevel::Fatal)
        .use_shared_host(false)
        .additional_setting("DisableNonessentialTelemetry", "true");
    let manager =
        FoundryLocalManager::create(config).map_err(|_| anyhow!("runtime_unavailable"))?;
    let inference = runtime.block_on(async {
        control.check()?;
        let catalog = manager
            .local_catalog()
            .map_err(|_| anyhow!("runtime_unavailable"))?;
        let mut metadata = catalog
            .create_model_info()
            .map_err(|_| anyhow!("runtime_unavailable"))?;
        metadata
            .set_string_property("task", "chat-completion")
            .and_then(|metadata| metadata.set_string_property("device_type", "CPU"))
            .and_then(|metadata| metadata.set_string_property("execution_provider", PROVIDER))
            .map_err(|_| anyhow!("runtime_unavailable"))?;
        let model = catalog
            .register_model(utf8(&model_directory)?, MODEL, metadata)
            .await
            .map_err(|_| anyhow!("runtime_unavailable"))?;
        let mut loaded = false;
        let result = async {
            let info = model.info().map_err(|_| anyhow!("runtime_unavailable"))?;
            ensure!(
                model.id() == MODEL
                    && info.version == 5
                    && info
                        .runtime
                        .is_some_and(|runtime| runtime.device_type == DeviceType::CPU
                            && runtime.execution_provider == PROVIDER),
                "artifact_mismatch"
            );
            ensure!(
                model
                    .path()
                    .await
                    .map_err(|_| anyhow!("runtime_unavailable"))?
                    .canonicalize()?
                    == model_directory,
                "artifact_mismatch"
            );
            control.check()?;
            model
                .load()
                .await
                .map_err(|_| anyhow!("runtime_unavailable"))?;
            loaded = true;
            let mut cases = Vec::new();
            for prompt in prompts {
                let completion = generate(
                    &model,
                    prompt,
                    control,
                    case == "cancel",
                    exact_input_tokens,
                )
                .await?;
                cases.push(serde_json::json!({
                    "prompt_tokens": completion.prompt_tokens,
                    "completion_tokens": completion.completion_tokens,
                    "output_sha256": completion.text.map(|text| wire::hash(text.as_bytes())),
                }));
            }
            Ok(serde_json::json!(cases))
        }
        .await;
        if loaded {
            unload(&model, control.deadline).await?;
        }
        catalog
            .unregister_model(MODEL)
            .await
            .map_err(|_| anyhow!("runtime_unavailable"))?;
        result
    });
    manager
        .shutdown()
        .map_err(|_| anyhow!("runtime_unavailable"))?;
    control.check()?;
    inference
}

#[cfg(test)]
mod tests {
    use super::*;
    use foundry_local_sdk::Usage;

    fn preflight(prompt_tokens: i64) -> RequestPreflightResult {
        RequestPreflightResult {
            prompt_tokens,
            output_reserve_tokens: MAX_OUTPUT,
            required_tokens: prompt_tokens + MAX_OUTPUT,
            context_limit_tokens: MAX_TOTAL,
            fits: prompt_tokens <= MAX_INPUT,
            deficit_tokens: (prompt_tokens - MAX_INPUT).max(0),
        }
    }

    #[test]
    fn rendered_prompt_and_output_reserve_are_independently_bounded() {
        assert_eq!(check_preflight(preflight(512)).unwrap(), 512);
        assert_eq!(
            check_preflight(preflight(513)).unwrap_err().to_string(),
            "input_bound"
        );
        let mut bad = preflight(12);
        bad.output_reserve_tokens = 63;
        assert!(check_preflight(bad).is_err());
    }

    #[test]
    fn only_a_normal_stop_can_return_text() {
        let mut response = Response {
            items: vec![Item::text("synthetic response")],
            finish_reason: FinishReason::Length,
            usage: Usage {
                prompt_tokens: 20,
                completion_tokens: 64,
                total_tokens: 84,
            },
        };
        assert!(
            checked_completion(20, response.clone())
                .unwrap()
                .text
                .is_none()
        );
        response.finish_reason = FinishReason::Stop;
        assert!(
            checked_completion(20, response.clone())
                .unwrap()
                .text
                .is_some()
        );
        response.usage.completion_tokens = 65;
        response.usage.total_tokens = 85;
        assert!(checked_completion(20, response).is_err());
    }
}
