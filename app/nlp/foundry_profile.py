"""Private, signed-engine qualification profile for the Foundry CPU adapter."""

from __future__ import annotations

import hashlib
from typing import Literal

from pydantic import model_validator

from app.nlp.profiles import AnalysisProfile, Artifact, ComponentDescriptor, TaskBinding, TaskDescriptor, canonical_bytes

SCHEMA = "nlp-foundry-qualification.v1"
ADAPTER = "foundry_generation"
MODEL_FORMAT = "foundry-phi4-mini-cpu-v5.v1"
ARCHITECTURE = "foundry-local-2.5.0-cpu-v1"
MAX_MEMORY = 6 * 1024**3
MAX_STATE = 256 * 1024**2
MODEL_INVENTORY = "083d2d0b6dae5a387d9b1cbe2c759d9424400e703f5fd20107710fd0b77c30df"
MODEL_FILES = {
    "added_tokens.json": "tokenizer",
    "genai_config.json": "configuration",
    "model.onnx": "weights",
    "model.onnx.data": "weights",
    "special_tokens_map.json": "tokenizer",
    "tokenizer.json": "tokenizer",
    "tokenizer_config.json": "tokenizer",
    "vocab.json": "tokenizer",
}


class FoundryTask(TaskDescriptor):
    task: Literal["foundry_generation"]
    task_contract: Literal["foundry_generation.v1"]

    @model_validator(mode="after")
    def closed_task(self):
        if self.enabled_ids or self.score_policy.kind != "none":
            raise ValueError("invalid generation task")
        return self


class FoundryBinding(TaskBinding):
    task: Literal["foundry_generation"]


class FoundryComponent(ComponentDescriptor):
    tasks: tuple[FoundryTask]

    @model_validator(mode="after")
    def generation_component(self):
        adapter = self.adapter
        if (
            adapter.adapter_id != ADAPTER
            or adapter.adapter_version != "1"
            or adapter.architecture != ARCHITECTURE
            or adapter.artifact_format != MODEL_FORMAT
            or adapter.tokenizer_format != MODEL_FORMAT
            or self.model_revision != "5"
            or set(self.artifact_ids) != MODEL_FILES.keys()
            or self.executed_labels
            or self.inference_threads != 2
            or self.max_batch_items != 1
            or self.max_windows != 1
            or self.max_candidates != 1
            or self.max_output_findings != 1
        ):
            raise ValueError("invalid generation component")
        return self


class FoundryQualificationProfile(AnalysisProfile):
    schema_version: Literal["nlp-foundry-qualification.v1"] = SCHEMA
    components: tuple[FoundryComponent]
    bindings: tuple[FoundryBinding]

    @model_validator(mode="after")
    def generation_profile(self):
        resources = self.resources
        if (
            resources.transition_peak_memory_bytes != MAX_MEMORY
            or resources.temporary_bytes > MAX_STATE
            or resources.inference_threads != 2
            or sum(asset.role == "engine" for asset in self.artifacts) != 1
            or sum(asset.role == "runtime" for asset in self.artifacts) != 9
        ):
            raise ValueError("invalid generation resources")
        files = sorted(
            (asset for asset in self.artifacts if asset.role not in ("engine", "runtime")),
            key=lambda asset: asset.artifact_id,
        )
        if (
            len(files) != len(MODEL_FILES)
            or any(not model_member(asset) for asset in files)
            or hashlib.sha256("".join(
                f"{asset.artifact_id} {asset.size_bytes} {asset.sha256}\n" for asset in files
            ).encode("ascii")).hexdigest() != MODEL_INVENTORY
        ):
            raise ValueError("invalid generation model")
        return self


def model_member(artifact: Artifact) -> bool:
    return artifact.format_id == MODEL_FORMAT and MODEL_FILES.get(artifact.artifact_id) == artifact.role


def read_foundry_profile(frame: bytes) -> FoundryQualificationProfile:
    profile = FoundryQualificationProfile.model_validate_json(frame)
    if canonical_bytes(profile) != frame:
        raise ValueError("invalid canonical generation profile")
    return profile
