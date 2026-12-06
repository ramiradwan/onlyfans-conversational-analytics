//! Closed private child admission. Task payloads use the existing worker ABI.
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;

pub const FLAG: &str = "--nlp-worker-host";
pub const FRAME_LIMIT: usize = 1_048_576;
pub const METADATA: &str = "worker/worker-release.json";
pub const WORKER: &str = "TextAnalysisWorker.exe";
pub const RUNTIME_FILES: [&str; 6] = [
    "onnxruntime.dll",
    "onnxruntime_providers_shared.dll",
    "msvcp140.dll",
    "msvcp140_1.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
];
pub const INSTRUCTION_RUNTIME_FILES: [&str; 6] = [
    "libomp.dll",
    "ggml-base.dll",
    "ggml.dll",
    "llama.dll",
    "ggml-cpu-x64.dll",
    "ggml-cpu-alderlake.dll",
];
pub const FOUNDRY_PROFILE: &str = "nlp-foundry-qualification.v1";
pub const FOUNDRY_RELEASE: &str = "nlp-engine-foundry-qualification.v1";
pub const FOUNDRY_MEMORY: u64 = 6 * 1024 * 1024 * 1024;
pub const FOUNDRY_STATE: u64 = 256 * 1024 * 1024;
pub const FOUNDRY_DURATION_MS: u64 = 120_000;
const FOUNDRY_MODEL: &str = "foundry-phi4-mini-cpu-v5.v1";
const FOUNDRY_RUNTIME_FILES: [&str; 3] = [
    "foundry_local.dll",
    "onnxruntime-genai.dll",
    "msvcp140_atomic_wait.dll",
];
pub fn runtime_file(name: &str) -> bool {
    RUNTIME_FILES.contains(&name)
        || INSTRUCTION_RUNTIME_FILES.contains(&name)
        || FOUNDRY_RUNTIME_FILES.contains(&name)
}
pub type Result<T> = std::result::Result<T, &'static str>;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Artifact {
    pub artifact_id: String,
    pub sha256: String,
    pub size_bytes: u64,
    pub role: String,
    pub format_id: String,
}
impl Artifact {
    fn valid(&self) -> bool {
        identifier(&self.artifact_id)
            && identifier(&self.format_id)
            && hex(&self.sha256, 64)
            && (1..=9_007_199_254_740_991).contains(&self.size_bytes)
            && matches!(
                self.role.as_str(),
                "engine" | "runtime" | "weights" | "tokenizer" | "configuration"
            )
    }
}
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Binding {
    pub artifact: Artifact,
    pub handle: u64,
}
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Launch {
    pub schema: String,
    pub channel_nonce: String,
    pub profile_json: String,
    pub artifacts: Vec<Binding>,
    #[serde(default, deserialize_with = "present_foundry_scope")]
    pub foundry: Option<FoundryScope>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct FoundryScope {
    pub state_dir: String,
    pub deadline_tick_ms: u64,
}

fn present_foundry_scope<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> std::result::Result<Option<FoundryScope>, D::Error> {
    FoundryScope::deserialize(deserializer).map(Some)
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Control {
    pub schema: String,
    pub channel_nonce: String,
    pub operation: String,
}
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Observe {
    pub schema: String,
    pub channel_nonce: String,
    pub engine: Value,
}
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PackageArtifact {
    pub artifact: Artifact,
    pub file: String,
}
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Metadata {
    pub schema: String,
    pub engine: Value,
    pub adapters: Vec<Value>,
    pub artifacts: Vec<PackageArtifact>,
}

pub fn requested(args: &[String]) -> bool {
    args.get(1).is_some_and(|x| x == FLAG)
}
pub fn hex(value: &str, n: usize) -> bool {
    value.len() == n
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}
fn identifier(value: &str) -> bool {
    (1..=160).contains(&value.len())
        && value
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"._:-".contains(&c))
}
pub fn arguments(args: &[String]) -> Result<([usize; 7], String)> {
    if args.len() != 10 || !requested(args) || !hex(&args[9], 32) {
        return Err("invalid_bootstrap");
    }
    let mut handles = [0; 7];
    for (i, value) in args[2..9].iter().enumerate() {
        let n: usize = value.parse().map_err(|_| "invalid_bootstrap")?;
        if n < 4 || n == usize::MAX || n.to_string() != *value || handles[..i].contains(&n) {
            return Err("invalid_bootstrap");
        }
        handles[i] = n;
    }
    Ok((handles, args[9].clone()))
}

// Value's default parser accepts duplicate members. Reject them at every level.
struct ClosedValue(Value);
impl<'de> Deserialize<'de> for ClosedValue {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> std::result::Result<Self, D::Error> {
        struct Visitor;
        impl<'de> serde::de::Visitor<'de> for Visitor {
            type Value = ClosedValue;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("finite JSON with unique members")
            }
            fn visit_bool<E: serde::de::Error>(
                self,
                v: bool,
            ) -> std::result::Result<Self::Value, E> {
                Ok(ClosedValue(v.into()))
            }
            fn visit_i64<E: serde::de::Error>(self, v: i64) -> std::result::Result<Self::Value, E> {
                Ok(ClosedValue(v.into()))
            }
            fn visit_u64<E: serde::de::Error>(self, v: u64) -> std::result::Result<Self::Value, E> {
                Ok(ClosedValue(v.into()))
            }
            fn visit_f64<E: serde::de::Error>(self, v: f64) -> std::result::Result<Self::Value, E> {
                serde_json::Number::from_f64(v)
                    .map(|n| ClosedValue(Value::Number(n)))
                    .ok_or_else(|| E::custom("nonfinite"))
            }
            fn visit_str<E: serde::de::Error>(
                self,
                v: &str,
            ) -> std::result::Result<Self::Value, E> {
                Ok(ClosedValue(v.into()))
            }
            fn visit_string<E: serde::de::Error>(
                self,
                v: String,
            ) -> std::result::Result<Self::Value, E> {
                Ok(ClosedValue(v.into()))
            }
            fn visit_unit<E: serde::de::Error>(self) -> std::result::Result<Self::Value, E> {
                Ok(ClosedValue(Value::Null))
            }
            fn visit_seq<A: serde::de::SeqAccess<'de>>(
                self,
                mut a: A,
            ) -> std::result::Result<Self::Value, A::Error> {
                let mut out = Vec::new();
                while let Some(ClosedValue(v)) = a.next_element()? {
                    out.push(v);
                }
                Ok(ClosedValue(Value::Array(out)))
            }
            fn visit_map<A: serde::de::MapAccess<'de>>(
                self,
                mut a: A,
            ) -> std::result::Result<Self::Value, A::Error> {
                let mut out = serde_json::Map::new();
                while let Some((k, ClosedValue(v))) = a.next_entry::<String, ClosedValue>()? {
                    if out.insert(k, v).is_some() {
                        return Err(serde::de::Error::custom("duplicate"));
                    }
                }
                Ok(ClosedValue(Value::Object(out)))
            }
        }
        d.deserialize_any(Visitor)
    }
}
pub fn decode<T: serde::de::DeserializeOwned>(bytes: &[u8]) -> Result<T> {
    if bytes.is_empty() || bytes.len() > FRAME_LIMIT {
        return Err("invalid_bootstrap");
    }
    let ClosedValue(v) = serde_json::from_slice(bytes).map_err(|_| "invalid_bootstrap")?;
    serde_json::from_value(v).map_err(|_| "invalid_bootstrap")
}
fn ascii_string(value: &str, out: &mut String) {
    out.push('"');
    for c in value.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if !(' '..='~').contains(&c) => {
                for u in c.encode_utf16(&mut [0; 2]) {
                    use std::fmt::Write;
                    write!(out, "\\u{u:04x}").unwrap();
                }
            }
            c => out.push(c),
        }
    }
    out.push('"');
}
fn canonical(value: &Value, out: &mut String) {
    match value {
        Value::Object(m) => {
            out.push('{');
            let mut keys = m.keys().collect::<Vec<_>>();
            keys.sort();
            for (i, k) in keys.iter().enumerate() {
                if i > 0 {
                    out.push(',')
                }
                ascii_string(k, out);
                out.push(':');
                canonical(&m[*k], out)
            }
            out.push('}');
        }
        Value::Array(a) => {
            out.push('[');
            for (i, v) in a.iter().enumerate() {
                if i > 0 {
                    out.push(',')
                }
                canonical(v, out)
            }
            out.push(']');
        }
        Value::String(s) => ascii_string(s, out),
        other => out.push_str(&other.to_string()),
    }
}
pub fn profile(launch: &Launch, nonce: &str, reserved: &[usize]) -> Result<Value> {
    if launch.schema != "nlp-host-launch.v1"
        || launch.channel_nonce != nonce
        || !launch.profile_json.is_ascii()
        || launch.artifacts.len() > 256
    {
        return Err("invalid_bootstrap");
    }
    let value: Value = decode(launch.profile_json.as_bytes())?;
    let mut encoded = String::new();
    canonical(&value, &mut encoded);
    if encoded != launch.profile_json
        || !matches!(
            value["schema_version"].as_str(),
            Some("nlp-profile.v2" | "nlp-profile.v3" | FOUNDRY_PROFILE)
        )
        || value["canonicalization"] != "nlp-canonical.v1"
    {
        return Err("invalid_bootstrap");
    }
    let components = value["components"].as_array().ok_or("invalid_bootstrap")?;
    let foundry = value["schema_version"] == FOUNDRY_PROFILE;
    if foundry != launch.foundry.is_some() {
        return Err("invalid_bootstrap");
    }
    if !(1..=2).contains(&components.len()) {
        return Err("invalid_bootstrap");
    }
    let expected = value["artifacts"]
        .as_array()
        .ok_or("invalid_bootstrap")?
        .iter()
        .map(|v| serde_json::from_value::<Artifact>(v.clone()).map_err(|_| "invalid_bootstrap"))
        .collect::<Result<Vec<_>>>()?;
    let mut ids = BTreeSet::new();
    if expected.is_empty()
        || expected.len() > 256
        || expected
            .iter()
            .any(|a| !a.valid() || !ids.insert(a.artifact_id.clone()))
    {
        return Err("invalid_bootstrap");
    }
    let data = expected
        .iter()
        .filter(|a| !matches!(a.role.as_str(), "engine" | "runtime"))
        .collect::<Vec<_>>();
    if foundry {
        validate_foundry_profile(&value, components, &data)?;
    }
    if data.len() != launch.artifacts.len() {
        return Err("artifact_mismatch");
    }
    let mut handles = reserved.iter().copied().collect::<BTreeSet<_>>();
    let mut got = BTreeSet::new();
    for b in &launch.artifacts {
        if !data.contains(&&b.artifact)
            || !got.insert(&b.artifact.artifact_id)
            || b.handle < 4
            || b.handle >= usize::MAX as u64
            || !handles.insert(b.handle as usize)
        {
            return Err("artifact_mismatch");
        }
    }
    Ok(value)
}
fn validate_foundry_profile(
    profile: &Value,
    components: &[Value],
    data: &[&Artifact],
) -> Result<()> {
    let component = &components[0];
    let bindings = profile["bindings"].as_array().ok_or("invalid_bootstrap")?;
    let tasks = component["tasks"].as_array().ok_or("invalid_bootstrap")?;
    if components.len() != 1
        || bindings.len() != 1
        || tasks.len() != 1
        || bindings[0]["task"] != "foundry_generation"
        || bindings[0]["component_id"] != component["component_id"]
        || tasks[0]["task"] != "foundry_generation"
        || tasks[0]["task_contract"] != "foundry_generation.v1"
        || component["adapter"]["adapter_id"] != "foundry_generation"
        || component["model_revision"] != "5"
        || component["inference_threads"] != 2
        || profile["resources"]["transition_peak_memory_bytes"] != FOUNDRY_MEMORY
        || profile["resources"]["inference_threads"] != 2
        || !profile["resources"]["temporary_bytes"]
            .as_u64()
            .is_some_and(|size| size <= FOUNDRY_STATE)
        || data.len() != 8
    {
        return Err("invalid_bootstrap");
    }
    let mut sorted = data.to_vec();
    sorted.sort_by(|left, right| left.artifact_id.cmp(&right.artifact_id));
    let mut inventory = String::new();
    for artifact in sorted {
        let role = match artifact.artifact_id.as_str() {
            "genai_config.json" => "configuration",
            "model.onnx" | "model.onnx.data" => "weights",
            "added_tokens.json"
            | "special_tokens_map.json"
            | "tokenizer.json"
            | "tokenizer_config.json"
            | "vocab.json" => "tokenizer",
            _ => return Err("artifact_mismatch"),
        };
        if artifact.format_id != FOUNDRY_MODEL || artifact.role != role {
            return Err("artifact_mismatch");
        }
        use std::fmt::Write as _;
        writeln!(
            inventory,
            "{} {} {}",
            artifact.artifact_id, artifact.size_bytes, artifact.sha256
        )
        .map_err(|_| "artifact_mismatch")?;
    }
    if sha(inventory.as_bytes())
        != "083d2d0b6dae5a387d9b1cbe2c759d9424400e703f5fd20107710fd0b77c30df"
    {
        return Err("artifact_mismatch");
    }
    Ok(())
}

pub fn validate_metadata(meta: &Metadata, profile: &Value) -> Result<()> {
    let foundry = meta.schema == FOUNDRY_RELEASE;
    if profile["schema_version"].is_string()
        && (profile["schema_version"] == FOUNDRY_PROFILE) != foundry
    {
        return Err("identity_mismatch");
    }
    if !matches!(
        meta.schema.as_str(),
        "nlp-engine-release.v1" | FOUNDRY_RELEASE
    ) || meta.adapters.is_empty()
        || meta.adapters.len() > 16
        || !(2..=12).contains(&meta.artifacts.len())
    {
        return Err("artifact_mismatch");
    }
    if foundry && meta.adapters.len() != 1 {
        return Err("artifact_mismatch");
    }
    let expected = profile["artifacts"].as_array().ok_or("invalid_bootstrap")?;
    let mut names = BTreeSet::new();
    let mut ids = BTreeSet::new();
    for member in &meta.artifacts {
        if !member.artifact.valid()
            || !matches!(member.artifact.role.as_str(), "engine" | "runtime")
            || !names.insert(member.file.as_str())
            || !ids.insert(&member.artifact.artifact_id)
            || !(member.file == WORKER || runtime_file(&member.file))
            || (member.file != WORKER && member.artifact.role != "runtime")
            || (FOUNDRY_RUNTIME_FILES.contains(&member.file.as_str()) && !foundry)
            || (INSTRUCTION_RUNTIME_FILES.contains(&member.file.as_str())
                && member.artifact.format_id != "llama-b11669-cpu.dll.v1")
            || !expected
                .contains(&serde_json::to_value(&member.artifact).map_err(|_| "artifact_mismatch")?)
        {
            return Err("artifact_mismatch");
        }
    }
    let executable = meta
        .artifacts
        .iter()
        .find(|a| a.file == WORKER)
        .ok_or("artifact_mismatch")?;
    if executable.artifact.role != "engine"
        || !names.contains("onnxruntime.dll")
        || meta.engine["engine_build_sha256"] != executable.artifact.sha256
        || meta.engine["worker_protocol"] != "nlp-worker.v2"
        || meta.engine["platform"] != "windows-x64"
    {
        return Err("artifact_mismatch");
    }
    if expected
        .iter()
        .filter(|a| matches!(a["role"].as_str(), Some("engine" | "runtime")))
        .count()
        != meta.artifacts.len()
    {
        return Err("artifact_mismatch");
    }
    exact_keys(
        &meta.engine,
        &[
            "package_name",
            "package_family",
            "core_package_name",
            "core_package_version",
            "publisher",
            "package_version",
            "related_set_id",
            "engine_version",
            "platform",
            "worker_protocol",
            "engine_build_sha256",
        ],
    )?;
    for key in [
        "package_name",
        "package_family",
        "core_package_name",
        "core_package_version",
        "package_version",
        "related_set_id",
        "engine_version",
    ] {
        if !meta.engine[key].as_str().is_some_and(identifier) {
            return Err("artifact_mismatch");
        }
    }
    if !meta.engine["publisher"]
        .as_str()
        .is_some_and(|s| !s.is_empty() && s.chars().count() <= 512)
    {
        return Err("artifact_mismatch");
    }
    let mut adapter_ids = BTreeSet::new();
    if foundry
        && (names.len() != 1 + RUNTIME_FILES.len() + FOUNDRY_RUNTIME_FILES.len()
            || !RUNTIME_FILES
                .iter()
                .chain(FOUNDRY_RUNTIME_FILES.iter())
                .all(|name| names.contains(name)))
    {
        return Err("artifact_mismatch");
    }
    for cap in &meta.adapters {
        exact_keys(
            cap,
            &[
                "adapter",
                "task_contracts",
                "score_kinds",
                "max_source_codepoints",
                "max_batch_items",
                "max_windows",
                "max_candidates",
                "max_output_findings",
                "runtime_requirements_sha256",
            ],
        )?;
        let a = &cap["adapter"];
        exact_keys(
            a,
            &[
                "adapter_id",
                "adapter_version",
                "adapter_build_sha256",
                "abi",
                "architecture",
                "artifact_format",
                "tokenizer_format",
            ],
        )?;
        if !adapter_ids.insert((
            a["adapter_id"].to_string(),
            a["adapter_version"].to_string(),
        )) {
            return Err("artifact_mismatch");
        }
        let is_foundry_adapter = a["adapter_id"] == "foundry_generation";
        if is_foundry_adapter != foundry {
            return Err("artifact_mismatch");
        }
        let task_contract = match (a["adapter_id"].as_str(), a["artifact_format"].as_str()) {
            (Some("foundry_generation"), Some(FOUNDRY_MODEL)) => "foundry_generation.v1",
            (Some("boundary_entities"), Some("onnx-boundary-entity.v1")) => "concept_mentions.v1",
            (Some("boundary_topics"), Some("onnx-boundary-classification.v1")) => {
                "message_topics.v1"
            }
            (Some("encoder_topics"), Some("onnx-encoder-classification.v1")) => "message_topics.v1",
            (Some("instruction_topics"), Some("gguf-model.v1")) => "message_topics.v1",
            _ => return Err("artifact_mismatch"),
        };
        let instruction = a["adapter_id"] == "instruction_topics";
        let encoder = a["adapter_id"] == "encoder_topics";
        let topics = task_contract == "message_topics.v1";
        if a["adapter_build_sha256"] != executable.artifact.sha256
            || a["adapter_version"] != "1"
            || a["abi"] != "nlp-adapter.v1"
            || a["architecture"]
                != if foundry {
                    "foundry-local-2.5.0-cpu-v1"
                } else if instruction {
                    "llama-b11669-cpu-v1"
                } else if encoder {
                    "encoder-cls-v1"
                } else {
                    "boundary-shared-v1"
                }
            || a["tokenizer_format"]
                != if foundry {
                    FOUNDRY_MODEL
                } else if instruction {
                    "gguf-embedded.v1"
                } else {
                    "huggingface-tokenizer-json.v1"
                }
            || cap["task_contracts"] != serde_json::json!([task_contract])
        {
            return Err("artifact_mismatch");
        }
        for (name, bound) in [
            ("max_source_codepoints", 131072),
            ("max_batch_items", 16),
            ("max_windows", if topics { 1 } else { 256 }),
            ("max_candidates", if topics { 64 } else { 8192 }),
            ("max_output_findings", if topics { 64 } else { 576 }),
        ] {
            if !cap[name].as_u64().is_some_and(|n| n >= 1 && n <= bound) {
                return Err("artifact_mismatch");
            }
        }
        if !cap["runtime_requirements_sha256"]
            .as_str()
            .is_some_and(|s| hex(s, 64))
        {
            return Err("artifact_mismatch");
        }
        let allowed = if instruction || foundry {
            vec!["none"]
        } else if topics {
            vec!["probability", "none"]
        } else {
            vec!["probability", "logit", "margin", "none"]
        };
        let scores = cap["score_kinds"].as_array().ok_or("artifact_mismatch")?;
        let mut seen = BTreeSet::new();
        if scores.is_empty()
            || scores.iter().any(|s| {
                !s.as_str()
                    .is_some_and(|s| allowed.contains(&s) && seen.insert(s))
            })
        {
            return Err("artifact_mismatch");
        }
    }
    let instruction = meta
        .adapters
        .iter()
        .any(|cap| cap["adapter"]["adapter_id"] == "instruction_topics");
    if instruction {
        if !RUNTIME_FILES.iter().all(|name| names.contains(name))
            || !["libomp.dll", "ggml-base.dll", "ggml.dll", "llama.dll"]
                .iter()
                .all(|name| names.contains(name))
            || ["ggml-cpu-x64.dll", "ggml-cpu-alderlake.dll"]
                .iter()
                .filter(|name| names.contains(**name))
                .count()
                != 1
        {
            return Err("artifact_mismatch");
        }
    } else if INSTRUCTION_RUNTIME_FILES
        .iter()
        .any(|name| names.contains(name))
    {
        return Err("artifact_mismatch");
    }
    for c in profile["components"]
        .as_array()
        .ok_or("invalid_bootstrap")?
    {
        if c["engine"] != meta.engine
            || meta
                .adapters
                .iter()
                .filter(|a| a["adapter"] == c["adapter"])
                .count()
                != 1
        {
            return Err("identity_mismatch");
        }
    }
    Ok(())
}
fn exact_keys(value: &Value, keys: &[&str]) -> Result<()> {
    let m = value.as_object().ok_or("artifact_mismatch")?;
    if m.len() != keys.len() || keys.iter().any(|k| !m.contains_key(*k)) {
        return Err("artifact_mismatch");
    }
    Ok(())
}
pub fn sha(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}
pub fn control(bytes: &[u8], nonce: &str, operation: &str) -> Result<()> {
    let c: Control = decode(bytes)?;
    if c.schema != "nlp-host-control.v1" || c.channel_nonce != nonce || c.operation != operation {
        return Err("invalid_bootstrap");
    }
    Ok(())
}
pub fn observe(bytes: &[u8], nonce: &str, engine: &Value) -> Result<()> {
    let request: Observe = decode(bytes)?;
    if request.schema != "nlp-host-observe.v1"
        || request.channel_nonce != nonce
        || &request.engine != engine
    {
        return Err("identity_mismatch");
    }
    Ok(())
}
pub fn frame_length(bytes: [u8; 4]) -> Result<usize> {
    let n = u32::from_le_bytes(bytes) as usize;
    if n == 0 || n > FRAME_LIMIT {
        return Err("invalid_bootstrap");
    }
    Ok(n)
}
pub(crate) use crate::worker_diagnostics::FailureStage;

pub(crate) fn status_value_with_stage(
    nonce: &str,
    state: &str,
    reason: &str,
    pid: Option<u32>,
    tree_drained: bool,
    stage: Option<FailureStage>,
) -> Result<Value> {
    let mut value = status_value(nonce, state, reason, pid, tree_drained)?;
    if let Some(stage) = stage {
        if state != "failed" {
            return Err("invalid_bootstrap");
        }
        value["failure_stage"] = serde_json::to_value(stage).map_err(|_| "invalid_bootstrap")?;
    }
    Ok(value)
}

pub fn status_value(
    nonce: &str,
    state: &str,
    reason: &str,
    pid: Option<u32>,
    tree_drained: bool,
) -> Result<Value> {
    let coherent = match state {
        "ready" => pid.is_none() && tree_drained && reason == "none",
        "running" => pid.is_some_and(|p| p > 0) && !tree_drained && reason == "none",
        "drained" => tree_drained && reason == "none",
        "failed" => [
            "invalid_bootstrap",
            "identity_mismatch",
            "artifact_mismatch",
            "resource_limit",
            "launch_failure",
            "io_failure",
            "parent_lost",
            "timeout",
            "worker_failure",
        ]
        .contains(&reason),
        _ => false,
    };
    if !coherent {
        return Err("invalid_bootstrap");
    }
    Ok(
        serde_json::json!({"schema":"nlp-host-status.v1","channel_nonce":nonce,"state":state,"reason":reason,"worker_pid":pid,"tree_drained":tree_drained}),
    )
}

#[cfg(windows)]
#[path = "worker_host_windows.rs"]
mod platform;
#[cfg(windows)]
pub fn run(args: &[String]) -> Result<()> {
    platform::run(args)
}

#[cfg(windows)]
pub(crate) fn inspect_installed_engine() -> Result<()> {
    platform::inspect_installed_engine()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn failed_status_stage_is_finite_and_absent_on_success() {
        let value = status_value_with_stage(
            "n",
            "failed",
            "identity_mismatch",
            None,
            true,
            Some(FailureStage::DescriptorValidation),
        )
        .unwrap();
        assert_eq!(value["failure_stage"], "descriptor_validation");
        assert_eq!(value["reason"], "identity_mismatch");
        assert_eq!(value["tree_drained"], true);
        assert!(serde_json::from_str::<FailureStage>(r#""exception detail""#).is_err());
        assert!(status_value_with_stage(
            "n",
            "ready",
            "none",
            None,
            true,
            Some(FailureStage::ParentAccess)
        )
        .is_err());
        let ready = status_value_with_stage("n", "ready", "none", None, true, None).unwrap();
        assert!(ready.get("failure_stage").is_none());
        assert!(status_value("n", "failed", "identity_mismatch", None, true)
            .unwrap()
            .get("failure_stage")
            .is_none());
    }
    #[test]
    fn strict_private_arguments() {
        let args = [
            "Bridge",
            FLAG,
            "4",
            "8",
            "12",
            "16",
            "20",
            "24",
            "28",
            "0123456789abcdef0123456789abcdef",
        ]
        .map(str::to_string);
        assert!(arguments(&args).is_ok());
        for i in 2..9 {
            let mut bad = args.clone();
            bad[i] = "4".into();
            if i != 2 {
                assert!(arguments(&bad).is_err())
            }
        }
        let mut bad = args.clone();
        bad[2] = "04".into();
        assert!(arguments(&bad).is_err());
    }
    #[test]
    fn duplicate_json_never_dispatches() {
        for raw in [
            br#"{"a":1,"a":2}"#.as_slice(),
            br#"{"a":{"x":1,"x":2}}"#,
            br#"{"a":NaN}"#,
        ] {
            assert!(decode::<Value>(raw).is_err())
        }
    }
    #[test]
    fn ascii_descriptor_spelling() {
        let v: Value = serde_json::from_str(r#"{"z":"\u007fé😀","a":true}"#).unwrap();
        let mut s = String::new();
        canonical(&v, &mut s);
        assert_eq!(s, r#"{"a":true,"z":"\u007f\u00e9\ud83d\ude00"}"#);
    }
    #[test]
    fn identifier_matches_task_contract() {
        for s in [".a", ":a", "_a", "-a", &"x".repeat(160)] {
            assert!(identifier(s))
        }
        for s in ["", &"x".repeat(161), "é", "a/b"] {
            assert!(!identifier(s))
        }
    }
    #[test]
    fn control_is_nonce_and_operation_bound() {
        let raw = br#"{"schema":"nlp-host-control.v1","channel_nonce":"one","operation":"commit"}"#;
        assert!(control(raw, "one", "commit").is_ok());
        assert!(control(raw, "two", "commit").is_err());
        assert!(control(raw, "one", "close").is_err());
    }
    #[test]
    fn frame_bound_is_checked_before_allocation() {
        for n in [0, FRAME_LIMIT + 1, u32::MAX as usize] {
            assert!(frame_length((n as u32).to_le_bytes()).is_err())
        }
        assert_eq!(
            frame_length((FRAME_LIMIT as u32).to_le_bytes()).unwrap(),
            FRAME_LIMIT
        );
    }
    #[test]
    fn physical_drain_never_implies_successful_unload() {
        assert!(status_value("n", "failed", "worker_failure", Some(1), true).is_ok());
        assert!(status_value("n", "failed", "worker_failure", Some(1), false).is_ok());
        assert!(status_value("n", "drained", "none", Some(1), false).is_err());
        assert!(status_value("n", "ready", "none", None, false).is_err());
        assert!(status_value("n", "running", "none", Some(1), true).is_err());
        assert!(status_value("n", "failed", "exception_text", None, true).is_err());
    }
    #[test]
    fn observe_cannot_commit_or_supply_paths() {
        let engine = serde_json::json!({"engine_version":"1"});
        let value =
            serde_json::json!({"schema":"nlp-host-observe.v1","channel_nonce":"n","engine":engine});
        let bytes = serde_json::to_vec(&value).unwrap();
        assert!(observe(&bytes, "n", &engine).is_ok());
        assert!(observe(&bytes, "x", &engine).is_err());
        let mut bad = value;
        bad["path"] = "caller.exe".into();
        assert!(decode::<Observe>(&serde_json::to_vec(&bad).unwrap()).is_err());
    }
    fn fixture() -> (Metadata, Value) {
        let engine = serde_json::json!({"package_name":"Example.Engine","package_family":"Example.Engine_publisher","core_package_name":"Example.Main","core_package_version":"1.0.2.0","publisher":"CN=Example","package_version":"1.0.9.0","related_set_id":"set","engine_version":"1","platform":"windows-x64","worker_protocol":"nlp-worker.v2","engine_build_sha256":"a".repeat(64)});
        let adapter = serde_json::json!({"adapter_id":"boundary_entities","adapter_version":"1","adapter_build_sha256":"a".repeat(64),"abi":"nlp-adapter.v1","architecture":"boundary-shared-v1","artifact_format":"onnx-boundary-entity.v1","tokenizer_format":"huggingface-tokenizer-json.v1"});
        let capability = serde_json::json!({"adapter":adapter,"task_contracts":["concept_mentions.v1"],"score_kinds":["probability"],"max_source_codepoints":4096,"max_batch_items":1,"max_windows":1,"max_candidates":192,"max_output_findings":576,"runtime_requirements_sha256":"b".repeat(64)});
        let assets = vec![
            PackageArtifact {
                artifact: Artifact {
                    artifact_id: "worker".into(),
                    sha256: "a".repeat(64),
                    size_bytes: 5,
                    role: "engine".into(),
                    format_id: "pe".into(),
                },
                file: WORKER.into(),
            },
            PackageArtifact {
                artifact: Artifact {
                    artifact_id: "ort".into(),
                    sha256: "c".repeat(64),
                    size_bytes: 6,
                    role: "runtime".into(),
                    format_id: "dll".into(),
                },
                file: "onnxruntime.dll".into(),
            },
        ];
        let profile = serde_json::json!({"schema_version":"nlp-profile.v3","canonicalization":"nlp-canonical.v1","components":[{"engine":engine,"adapter":adapter}],"artifacts":assets.iter().map(|a|serde_json::to_value(&a.artifact).unwrap()).collect::<Vec<_>>()});
        (
            Metadata {
                schema: "nlp-engine-release.v1".into(),
                engine,
                adapters: vec![capability],
                artifacts: assets,
            },
            profile,
        )
    }
    #[test]
    fn signed_metadata_cannot_substitute_code_or_capability() {
        let (mut meta, profile) = fixture();
        assert!(validate_metadata(&meta, &profile).is_ok());
        meta.artifacts[0].artifact.sha256 = "d".repeat(64);
        assert!(validate_metadata(&meta, &profile).is_err());
        let (mut meta, profile) = fixture();
        meta.engine["unexpected"] = true.into();
        assert!(validate_metadata(&meta, &profile).is_err());
        let (mut meta, profile) = fixture();
        meta.adapters[0]["score_kinds"] = serde_json::json!(["probability", "probability"]);
        assert!(validate_metadata(&meta, &profile).is_err());
        let (mut meta, profile) = fixture();
        meta.artifacts[1].file = "../onnxruntime.dll".into();
        assert!(validate_metadata(&meta, &profile).is_err());
    }
    fn topic_fixture() -> (Metadata, Value) {
        let (mut meta, mut profile) = fixture();
        let cap = &mut meta.adapters[0];
        cap["adapter"]["adapter_id"] = "boundary_topics".into();
        cap["adapter"]["artifact_format"] = "onnx-boundary-classification.v1".into();
        cap["task_contracts"] = serde_json::json!(["message_topics.v1"]);
        cap["score_kinds"] = serde_json::json!(["probability", "none"]);
        cap["max_candidates"] = 64.into();
        cap["max_output_findings"] = 64.into();
        profile["components"][0]["adapter"] = cap["adapter"].clone();
        (meta, profile)
    }
    fn encoder_fixture() -> (Metadata, Value) {
        let (mut meta, mut profile) = topic_fixture();
        let cap = &mut meta.adapters[0];
        cap["adapter"]["adapter_id"] = "encoder_topics".into();
        cap["adapter"]["architecture"] = "encoder-cls-v1".into();
        cap["adapter"]["artifact_format"] = "onnx-encoder-classification.v1".into();
        profile["components"][0]["adapter"] = cap["adapter"].clone();
        (meta, profile)
    }
    #[test]
    fn encoder_metadata_and_serial_entity_profile_bind_exact_capabilities() {
        let (mut meta, topic_profile) = encoder_fixture();
        assert_eq!(meta.artifacts.len(), 2);
        assert!(validate_metadata(&meta, &topic_profile).is_ok());
        let (entities, mut serial) = fixture();
        serial["execution_mode"] = "serial_unload".into();
        serial["components"]
            .as_array_mut()
            .unwrap()
            .push(topic_profile["components"][0].clone());
        meta.adapters.insert(0, entities.adapters[0].clone());
        assert!(validate_metadata(&meta, &serial).is_ok());
        meta.adapters.pop();
        assert_eq!(validate_metadata(&meta, &serial), Err("identity_mismatch"));
    }
    #[test]
    fn encoder_metadata_refuses_substituted_adapter_and_task_declarations() {
        for (key, value) in [
            ("adapter_id", "boundary_topics"),
            ("adapter_id", "boundary_entities"),
            ("adapter_version", "2"),
            ("abi", "nlp-adapter.v2"),
            ("architecture", "boundary-shared-v1"),
            ("architecture", "llama-b11669-cpu-v1"),
            ("artifact_format", "onnx-boundary-classification.v1"),
            ("artifact_format", "onnx-boundary-entity.v1"),
            ("artifact_format", "gguf-model.v1"),
            ("tokenizer_format", "gguf-embedded.v1"),
        ] {
            let (mut meta, mut profile) = encoder_fixture();
            meta.adapters[0]["adapter"][key] = value.into();
            profile["components"][0]["adapter"] = meta.adapters[0]["adapter"].clone();
            assert_eq!(
                validate_metadata(&meta, &profile),
                Err("artifact_mismatch"),
                "{key} {value}"
            );
        }
        let (mut meta, mut profile) = encoder_fixture();
        meta.adapters[0]["adapter"]["adapter_build_sha256"] = "d".repeat(64).into();
        profile["components"][0]["adapter"] = meta.adapters[0]["adapter"].clone();
        assert_eq!(validate_metadata(&meta, &profile), Err("artifact_mismatch"));
        for tasks in [
            serde_json::json!([]),
            serde_json::json!(["concept_mentions.v1"]),
            serde_json::json!(["message_topics.v1", "concept_mentions.v1"]),
            serde_json::json!(["message_topics.v1", "message_topics.v1"]),
        ] {
            let (mut meta, profile) = encoder_fixture();
            meta.adapters[0]["task_contracts"] = tasks;
            assert_eq!(validate_metadata(&meta, &profile), Err("artifact_mismatch"));
        }
    }
    #[test]
    fn encoder_metadata_scores_and_limits_match_compiled_topic_bounds() {
        for scores in [
            serde_json::json!(["probability"]),
            serde_json::json!(["none"]),
            serde_json::json!(["probability", "none"]),
        ] {
            let (mut meta, profile) = encoder_fixture();
            meta.adapters[0]["score_kinds"] = scores;
            meta.adapters[0]["max_source_codepoints"] = 131072.into();
            meta.adapters[0]["max_batch_items"] = 16.into();
            assert!(validate_metadata(&meta, &profile).is_ok());
        }
        for scores in [
            serde_json::json!([]),
            serde_json::json!(["logit"]),
            serde_json::json!(["margin"]),
            serde_json::json!(["probability", "probability"]),
            serde_json::json!(["unknown"]),
        ] {
            let (mut meta, profile) = encoder_fixture();
            meta.adapters[0]["score_kinds"] = scores;
            assert_eq!(validate_metadata(&meta, &profile), Err("artifact_mismatch"));
        }
        for (key, value) in [
            ("max_source_codepoints", 131073),
            ("max_batch_items", 17),
            ("max_windows", 2),
            ("max_candidates", 65),
            ("max_output_findings", 65),
            ("max_candidates", 0),
        ] {
            let (mut meta, profile) = encoder_fixture();
            meta.adapters[0][key] = value.into();
            assert_eq!(
                validate_metadata(&meta, &profile),
                Err("artifact_mismatch"),
                "{key}"
            );
        }
    }
    #[test]
    fn encoder_metadata_does_not_admit_undeclared_instruction_runtimes() {
        let (mut meta, mut profile) = encoder_fixture();
        let extra = PackageArtifact {
            artifact: Artifact {
                artifact_id: "runtime.llama".into(),
                sha256: "b".repeat(64),
                size_bytes: 16,
                role: "runtime".into(),
                format_id: "llama-b11669-cpu.dll.v1".into(),
            },
            file: "llama.dll".into(),
        };
        profile["artifacts"]
            .as_array_mut()
            .unwrap()
            .push(serde_json::to_value(&extra.artifact).unwrap());
        meta.artifacts.push(extra);
        assert_eq!(validate_metadata(&meta, &profile), Err("artifact_mismatch"));
    }
    #[test]
    fn topic_metadata_and_serial_split_profile_bind_exact_capabilities() {
        let (mut topics, topic_profile) = topic_fixture();
        assert!(validate_metadata(&topics, &topic_profile).is_ok());
        let (entities, mut serial) = fixture();
        assert!(validate_metadata(&entities, &serial).is_ok());
        serial["execution_mode"] = "serial_unload".into();
        serial["components"]
            .as_array_mut()
            .unwrap()
            .push(topic_profile["components"][0].clone());
        topics.adapters.insert(0, entities.adapters[0].clone());
        assert!(validate_metadata(&topics, &serial).is_ok());
        topics.adapters.pop();
        assert_eq!(
            validate_metadata(&topics, &serial),
            Err("identity_mismatch")
        );
        topics.adapters.push(topics.adapters[0].clone());
        assert_eq!(
            validate_metadata(&topics, &serial),
            Err("artifact_mismatch")
        );
        topics.adapters.clear();
        assert_eq!(
            validate_metadata(&topics, &serial),
            Err("artifact_mismatch")
        );
    }
    #[test]
    fn compiled_adapter_tuples_cannot_be_cross_paired_or_substituted() {
        for topics in [false, true] {
            for (key, value) in [
                ("adapter_id", "unknown"),
                ("adapter_version", "2"),
                ("abi", "nlp-adapter.v2"),
                ("architecture", "other"),
                ("tokenizer_format", "other"),
                (
                    "artifact_format",
                    if topics {
                        "onnx-boundary-entity.v1"
                    } else {
                        "onnx-boundary-classification.v1"
                    },
                ),
                (
                    "adapter_id",
                    if topics {
                        "boundary_entities"
                    } else {
                        "boundary_topics"
                    },
                ),
            ] {
                let (mut meta, mut profile) = if topics { topic_fixture() } else { fixture() };
                meta.adapters[0]["adapter"][key] = value.into();
                profile["components"][0]["adapter"] = meta.adapters[0]["adapter"].clone();
                assert_eq!(
                    validate_metadata(&meta, &profile),
                    Err("artifact_mismatch"),
                    "{topics} {key} {value}"
                );
            }
        }
    }
    #[test]
    fn adapter_task_claims_cannot_expand_or_cross_task_boundaries() {
        for topics in [false, true] {
            let own = if topics {
                "message_topics.v1"
            } else {
                "concept_mentions.v1"
            };
            let other = if topics {
                "concept_mentions.v1"
            } else {
                "message_topics.v1"
            };
            for tasks in [
                serde_json::json!([]),
                serde_json::json!([other]),
                serde_json::json!([own, other]),
                serde_json::json!([own, own]),
                serde_json::json!(["unknown.v1"]),
            ] {
                let (mut meta, profile) = if topics { topic_fixture() } else { fixture() };
                meta.adapters[0]["task_contracts"] = tasks;
                assert_eq!(validate_metadata(&meta, &profile), Err("artifact_mismatch"));
            }
        }
    }
    #[test]
    fn topic_capability_limits_scores_and_package_roles_are_closed() {
        for scores in [
            serde_json::json!(["probability"]),
            serde_json::json!(["none"]),
            serde_json::json!(["probability", "none"]),
        ] {
            let (mut meta, profile) = topic_fixture();
            meta.adapters[0]["score_kinds"] = scores;
            assert!(validate_metadata(&meta, &profile).is_ok());
        }
        for scores in [
            serde_json::json!([]),
            serde_json::json!(["logit"]),
            serde_json::json!(["margin"]),
            serde_json::json!(["probability", "probability"]),
            serde_json::json!(["probability", "unknown"]),
        ] {
            let (mut meta, profile) = topic_fixture();
            meta.adapters[0]["score_kinds"] = scores;
            assert_eq!(validate_metadata(&meta, &profile), Err("artifact_mismatch"));
        }
        for (key, value) in [
            ("max_windows", 2),
            ("max_candidates", 65),
            ("max_output_findings", 65),
        ] {
            let (mut meta, profile) = topic_fixture();
            meta.adapters[0][key] = value.into();
            assert_eq!(validate_metadata(&meta, &profile), Err("artifact_mismatch"));
        }
        for index in 0..2 {
            let (mut meta, mut profile) = topic_fixture();
            meta.artifacts[index].artifact.role =
                if index == 0 { "runtime" } else { "weights" }.into();
            profile["artifacts"][index] =
                serde_json::to_value(&meta.artifacts[index].artifact).unwrap();
            assert_eq!(validate_metadata(&meta, &profile), Err("artifact_mismatch"));
        }
    }
    #[test]
    fn foundry_scope_and_candidate_metadata_cannot_escalate_ordinary_profiles() {
        let (mut meta, mut descriptor) = fixture();
        let explicit_null_scope = br#"{"schema":"nlp-host-launch.v1","channel_nonce":"n","profile_json":"{}","artifacts":[],"foundry":null}"#;
        assert!(decode::<Launch>(explicit_null_scope).is_err());
        let launch = |profile_value: &Value, foundry| {
            let mut profile_json = String::new();
            canonical(profile_value, &mut profile_json);
            Launch {
                schema: "nlp-host-launch.v1".into(),
                channel_nonce: "n".into(),
                profile_json,
                artifacts: Vec::new(),
                foundry,
            }
        };
        let scope = || FoundryScope {
            state_dir: "R:/state".into(),
            deadline_tick_ms: 123,
        };
        assert!(profile(&launch(&descriptor, None), "n", &[]).is_ok());
        assert_eq!(
            profile(&launch(&descriptor, Some(scope())), "n", &[]),
            Err("invalid_bootstrap")
        );
        meta.schema = FOUNDRY_RELEASE.into();
        assert_eq!(
            validate_metadata(&meta, &descriptor),
            Err("identity_mismatch")
        );
        descriptor["schema_version"] = FOUNDRY_PROFILE.into();
        assert_eq!(
            profile(&launch(&descriptor, None), "n", &[]),
            Err("invalid_bootstrap")
        );
        assert_eq!(
            profile(&launch(&descriptor, Some(scope())), "n", &[]),
            Err("invalid_bootstrap")
        );
        assert_eq!(
            validate_metadata(&meta, &descriptor),
            Err("artifact_mismatch")
        );
        meta.schema = "nlp-engine-release.v1".into();
        assert_eq!(
            validate_metadata(&meta, &descriptor),
            Err("identity_mismatch")
        );
    }

    #[test]
    fn data_handles_are_exact_and_not_control_aliases() {
        let (_, mut value) = fixture();
        let asset = Artifact {
            artifact_id: "weights".into(),
            sha256: "e".repeat(64),
            size_bytes: 9,
            role: "weights".into(),
            format_id: "safetensors".into(),
        };
        value["artifacts"]
            .as_array_mut()
            .unwrap()
            .push(serde_json::to_value(&asset).unwrap());
        let mut json = String::new();
        canonical(&value, &mut json);
        let mut launch = Launch {
            schema: "nlp-host-launch.v1".into(),
            foundry: None,
            channel_nonce: "n".into(),
            profile_json: json,
            artifacts: vec![Binding {
                artifact: asset,
                handle: 40,
            }],
        };
        assert!(profile(&launch, "n", &[4, 8]).is_ok());
        launch.artifacts[0].handle = 4;
        assert!(profile(&launch, "n", &[4, 8]).is_err());
        launch.artifacts.clear();
        assert!(profile(&launch, "n", &[4, 8]).is_err());
    }
    fn instruction_fixture() -> (Metadata, Value) {
        let (mut meta, mut profile) = topic_fixture();
        let cap = &mut meta.adapters[0];
        cap["adapter"]["adapter_id"] = "instruction_topics".into();
        cap["adapter"]["architecture"] = "llama-b11669-cpu-v1".into();
        cap["adapter"]["artifact_format"] = "gguf-model.v1".into();
        cap["adapter"]["tokenizer_format"] = "gguf-embedded.v1".into();
        cap["score_kinds"] = serde_json::json!(["none"]);
        profile["components"][0]["adapter"] = cap["adapter"].clone();
        for name in RUNTIME_FILES.into_iter().chain([
            "libomp.dll",
            "ggml-base.dll",
            "ggml.dll",
            "llama.dll",
            "ggml-cpu-alderlake.dll",
        ]) {
            if meta.artifacts.iter().any(|a| a.file == name) {
                continue;
            }
            let a = PackageArtifact {
                artifact: Artifact {
                    artifact_id: format!("runtime.{name}"),
                    sha256: "b".repeat(64),
                    size_bytes: 16,
                    role: "runtime".into(),
                    format_id: if INSTRUCTION_RUNTIME_FILES.contains(&name) {
                        "llama-b11669-cpu.dll.v1"
                    } else {
                        "native.v1"
                    }
                    .into(),
                },
                file: name.into(),
            };
            profile["artifacts"]
                .as_array_mut()
                .unwrap()
                .push(serde_json::to_value(&a.artifact).unwrap());
            meta.artifacts.push(a);
        }
        (meta, profile)
    }
    #[test]
    fn instruction_metadata_requires_the_complete_closed_cpu_runtime() {
        let (meta, profile) = instruction_fixture();
        assert_eq!(meta.artifacts.len(), 12);
        assert!(validate_metadata(&meta, &profile).is_ok());
        for name in RUNTIME_FILES.into_iter().chain([
            "libomp.dll",
            "ggml-base.dll",
            "ggml.dll",
            "llama.dll",
            "ggml-cpu-alderlake.dll",
        ]) {
            let (mut meta, mut profile) = instruction_fixture();
            let omitted = meta.artifacts.iter().position(|a| a.file == name).unwrap();
            let id = meta.artifacts.remove(omitted).artifact.artifact_id;
            profile["artifacts"]
                .as_array_mut()
                .unwrap()
                .retain(|a| a["artifact_id"] != id);
            assert!(validate_metadata(&meta, &profile).is_err(), "{name}");
        }
        let (mut meta, mut profile) = instruction_fixture();
        let last = meta.artifacts.last().unwrap();
        let mut extra = PackageArtifact {
            artifact: last.artifact.clone(),
            file: last.file.clone(),
        };
        extra.file = "ggml-cpu-x64.dll".into();
        extra.artifact.artifact_id = "runtime.othercpu".into();
        profile["artifacts"]
            .as_array_mut()
            .unwrap()
            .push(serde_json::to_value(&extra.artifact).unwrap());
        meta.artifacts.push(extra);
        assert!(validate_metadata(&meta, &profile).is_err());
        let (mut meta, profile) = instruction_fixture();
        meta.artifacts.last_mut().unwrap().file = "../ggml-cpu-alderlake.dll".into();
        assert!(validate_metadata(&meta, &profile).is_err());
        let (mut meta, profile) = instruction_fixture();
        meta.adapters[0]["score_kinds"] = serde_json::json!(["probability"]);
        assert!(validate_metadata(&meta, &profile).is_err());
    }
}
