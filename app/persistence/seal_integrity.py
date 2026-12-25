"""Pure digest and profile checks for durable analysis results."""
from __future__ import annotations

import hashlib
from typing import Annotated

from pydantic import AfterValidator, Field, field_validator

from app.models.knowledge_contributions import Count, Fence, MemberIdentity, Name, UUIDRecord
from app.nlp.contracts import Digest, Identifier, NlpBoundaryError
from app.nlp.profiles import AnalysisProfile, CheckedProfile, canonical_bytes

# Match canonical contribution profile admission.
MAX_STORED_PROFILE_BYTES = 1_048_576

# SQLite REAL columns can round-trip negative zero as positive zero.
Timestamp = Annotated[float, Field(allow_inf_nan=False), AfterValidator(lambda value: value + 0.0)]


class SealMember(MemberIdentity):
    creator_account_id: Name
    conversation_id: Name
    message_id: Name
    participant_id: Name
    source_ref: Identifier
    source_version: Digest
    source_revision: Annotated[int, Field(ge=0)]
    text_sha256: Digest


class SealDigestInput(UUIDRecord):
    job_id: str
    contribution_id: str
    installation_id: Name
    organization_id: Name
    creator_account_id: Name
    account_ref: Identifier
    spec_sha256: Digest
    profile_sha256: Digest
    authorization_epoch: Annotated[int, Field(ge=0)]
    sealing_attempt_fence: Fence
    sealing_job_attempt_id: str
    member_count: Count
    manifest_sha256: Digest
    source_valid_until: Timestamp | None
    created_at: Timestamp
    sealed_at: Timestamp
    members: Annotated[tuple[SealMember, ...], Field(max_length=100_000)]

    @field_validator("sealing_job_attempt_id")
    @classmethod
    def sealing_attempt_uuid(cls, value: str) -> str:
        return cls.uuid4(value)


def seal_digest(seal: SealDigestInput) -> str:
    """Bind the seal and ordered members, including digests of the stored record bytes."""
    return hashlib.sha256(b"knowledge-seal.v1\0" + canonical_bytes(seal)).hexdigest()


def check_profile(frame: bytes, expected_sha256: str) -> CheckedProfile:
    """Decode a stored profile and check its canonical bytes and identity."""
    if len(frame) > MAX_STORED_PROFILE_BYTES:
        raise NlpBoundaryError("nlp_frame_too_large")
    try:
        checked = CheckedProfile(frame)
    except (ValueError, RecursionError, OverflowError):
        raise NlpBoundaryError("nlp_invalid_profile") from None
    if frame != canonical_bytes(checked.profile):
        raise NlpBoundaryError("nlp_noncanonical_profile")
    if checked.digest != expected_sha256:
        raise NlpBoundaryError("nlp_profile_mismatch")
    return checked


def verify_profile(frame: bytes, expected_sha256: str) -> AnalysisProfile:
    return check_profile(frame, expected_sha256).profile
