import hashlib
import json
import math
import sqlite3
import warnings
from contextlib import closing
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from app.nlp import profiles, v2
from app.nlp.contracts import NlpBoundaryError

pytestmark = pytest.mark.ci_tier("fast")
ROOT = Path(__file__).resolve().parents[1]


def fixture(version, name):
    return (ROOT / "shared/nlp" / version / "fixtures" / (name + ".json")).read_bytes()


def legacy_record(version, name):
    profile = profiles.read_profile(fixture(version, name + "-profile"))
    response_name = name + "-joint" if version == "v2" else name
    response = v2.WorkerResponse.model_validate_json(fixture(version, response_name + "-response"))
    record_type = v2.EnrichmentRecord if version == "v2" else v2.SubsetEnrichmentRecord
    source = v2.SourceBinding(account_scope="account.1", source_ref="source.1",
                              source_version="1" * 64, speaker_ref="speaker.1")
    return record_type(
        source=source,
        profile=profile,
        analyzed_at="2026-01-01T00:00:00Z",
        tasks=tuple(v2.StoredTask(source=source, profile_sha256=profile.identity_digest(), result=task)
                    for task in response.items[0].tasks),
    )


@pytest.mark.contract_integrity
def test_v4_schema_matches_published_snapshot():
    from tools import generate_nlp_contracts

    schemas = generate_nlp_contracts.documents_v4()
    assert set(schemas) == {"EnrichmentRecord.schema.json"}
    for name, schema in schemas.items():
        published = (ROOT / "shared/nlp/v4" / name).read_bytes()
        assert published.replace(b"\r\n", b"\n") == (json.dumps(schema, indent=2) + "\n").encode()
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        for version, family in (("v2", "joint"), ("v3", "mentions"), ("v3", "joint")):
            validator.validate(json.loads(v2.encode_record(legacy_record(version, family), reference_profile=True)))


@pytest.mark.parametrize("version,family", [("v2", "joint"), ("v3", "mentions"), ("v3", "joint")])
def test_v4_round_trip(version, family):
    record = legacy_record(version, family)
    profile_bytes = profiles.canonical_bytes(record.profile)
    encoded = v2.encode_record(record, reference_profile=True)
    document = json.loads(encoded)
    assert document.keys() == {"schema_version", "source", "profile_sha256", "analyzed_at", "tasks"}
    assert document["schema_version"] == "nlp-result.v4"
    assert document["profile_sha256"] == hashlib.sha256(profile_bytes).hexdigest()
    assert encoded == json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    resolved = v2.read_record(encoded, profile=record.profile)
    assert resolved == v2.read_record(v2.encode_record(record)) == record
    assert profiles.canonical_bytes(resolved.profile) == profile_bytes
    assert v2.encode_record(resolved, reference_profile=True) == encoded


def test_v4_frame_is_canonical():
    record = legacy_record("v3", "joint")
    frame = v2.encode_record(record, reference_profile=True)
    parsed = v2.ReferencedEnrichmentRecord.model_validate_json(frame)
    assert frame == profiles.canonical_bytes(parsed)


def test_v4_refuses_missing_profile():
    record = legacy_record("v3", "mentions")
    with pytest.raises(NlpBoundaryError, match="nlp_profile_required"):
        v2.read_record(v2.encode_record(record, reference_profile=True))


def test_v4_refuses_wrong_profile_digest():
    record = legacy_record("v3", "mentions")
    encoded = v2.encode_record(record, reference_profile=True)
    wrong_profile = profiles.read_profile(fixture("v3", "joint-profile"))
    document = json.loads(encoded)
    document["profile_sha256"] = wrong_profile.identity_digest()
    with pytest.raises(NlpBoundaryError, match="nlp_profile_mismatch"):
        v2.read_record(json.dumps(document).encode(), profile=record.profile)
    with pytest.raises(NlpBoundaryError, match="nlp_profile_mismatch"):
        v2.read_record(encoded, profile=wrong_profile)


def test_checked_profile_reads_only_its_own_records():
    record = legacy_record("v3", "mentions")
    frame = v2.encode_record(record, reference_profile=True)
    checked = profiles.CheckedProfile(profiles.canonical_bytes(record.profile))
    resolved = v2.read_record(frame, profile=checked)
    assert resolved == record and resolved.profile is checked.profile
    with pytest.raises(NlpBoundaryError, match="nlp_profile_mismatch"):
        v2.read_record(frame, profile=profiles.CheckedProfile(fixture("v3", "joint-profile")))
    other = record.profile.model_copy(update={"revision": "another"})
    with pytest.raises(ValueError, match="record provenance mismatch"):
        type(resolved).model_validate({**dict(resolved), "profile": other}, context=checked)


def test_checked_profile_cannot_be_changed_or_assembled():
    checked = profiles.CheckedProfile(fixture("v3", "mentions-profile"))
    other = profiles.CheckedProfile(fixture("v3", "joint-profile"))
    with pytest.raises(FrozenInstanceError):
        checked.profile = other.profile
    with pytest.raises(TypeError):
        checked.components["component.1"] = "0" * 64
    with pytest.raises(TypeError):
        profiles.CheckedProfile(profile=checked.profile, digest=other.digest, components=other.components)

    class Subclass(profiles.CheckedProfile):
        pass

    frame = v2.encode_record(legacy_record("v3", "mentions"), reference_profile=True)
    with pytest.raises(NlpBoundaryError, match="nlp_invalid_profile"):
        v2.read_record(frame, profile=Subclass(fixture("v3", "mentions-profile")))


@pytest.mark.parametrize("raw", [b"\\ud800", b"\xed\xa0\x80"], ids=["escaped", "encoded"])
def test_checked_profile_refuses_invalid_unicode(raw):
    document = json.loads(fixture("v3", "mentions-profile"))
    document["revision"] = "REPLACED"
    frame = json.dumps(document).encode()
    assert profiles.CheckedProfile(frame).profile.revision == "REPLACED"
    with pytest.raises(ValueError):
        profiles.CheckedProfile(frame.replace(b"REPLACED", raw))


@pytest.mark.parametrize("operation", ["read", "encode"])
@pytest.mark.parametrize("version,family", [("v2", "joint"), ("v3", "mentions")])
def test_v4_refuses_unchecked_profile(version, family, operation):
    record = legacy_record(version, family)
    unchecked = record.profile.model_copy(update={"revision": ""})
    digest = unchecked.identity_digest()
    tasks = tuple(task.model_copy(update={"profile_sha256": digest}) for task in record.tasks)
    invalid = record.model_copy(update={"profile": unchecked, "tasks": tasks})
    with pytest.raises(NlpBoundaryError, match="nlp_invalid_record"):
        v2.encode_record(invalid)

    reference = v2.ReferencedEnrichmentRecord(schema_version="nlp-result.v4", source=record.source,
                                             profile_sha256=digest, analyzed_at=record.analyzed_at, tasks=tasks)
    with pytest.raises(NlpBoundaryError, match="nlp_invalid_profile"):
        if operation == "read":
            v2.read_record(profiles.canonical_bytes(reference), profile=unchecked)
        else:
            v2.encode_record(invalid, reference_profile=True)


@pytest.mark.parametrize("operation", ["read", "encode"])
@pytest.mark.parametrize("changed", [False, True], ids=["same-bytes", "substituted"])
def test_v4_refuses_digest_overriding_profile(changed, operation):
    record = legacy_record("v3", "mentions")
    claimed_digest = record.profile.identity_digest()

    class DigestOverride(profiles.SubsetAnalysisProfile):
        def identity_digest(self) -> str:
            return claimed_digest

    profile_data = record.profile.model_dump()
    if changed:
        profile_data["revision"] = "substitute"
    spoofed = DigestOverride.model_validate(profile_data)
    frame = v2.encode_record(record, reference_profile=True)
    with pytest.raises(NlpBoundaryError, match="nlp_invalid_profile"):
        if operation == "read":
            v2.read_record(frame, profile=spoofed)
        else:
            v2.encode_record(record.model_copy(update={"profile": spoofed}), reference_profile=True)


@pytest.mark.parametrize(("operation", "error"), [
    ("read", "nlp_profile_mismatch"),
    ("encode", "nlp_invalid_record"),
])
def test_v4_refuses_instance_serializer_override(operation, error):
    record = legacy_record("v3", "mentions")
    frame = v2.encode_record(record, reference_profile=True)
    substitute = record.profile.model_copy(update={
        "revision": "substitute",
        "model_dump": record.profile.model_dump,
        "model_dump_json": record.profile.model_dump_json,
    })
    with pytest.raises(NlpBoundaryError, match=error):
        if operation == "read":
            v2.read_record(frame, profile=substitute)
        else:
            v2.encode_record(record.model_copy(update={"profile": substitute}), reference_profile=True)


@pytest.mark.parametrize("operation", ["read", "encode"])
def test_v4_refuses_nested_profile_without_serializer_warning(operation):
    record = legacy_record("v3", "mentions")
    frame = v2.encode_record(record, reference_profile=True)
    component = record.profile.components[0].model_copy(update={"tasks": ("synthetic.invalid.task",)})
    invalid = record.profile.model_copy(update={"components": (component,)})
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(NlpBoundaryError, match="nlp_invalid_profile"):
            if operation == "read":
                v2.read_record(frame, profile=invalid)
            else:
                v2.encode_record(record.model_copy(update={"profile": invalid}), reference_profile=True)
    warning_count = len(caught)
    assert warning_count == 0


@pytest.mark.parametrize("version,family", [("v2", "joint"), ("v3", "joint")])
@pytest.mark.parametrize("fault", ["missing_task", "component_digest", "task_profile_digest", "source_binding"])
def test_v4_resolves_through_legacy_family_validation(version, family, fault):
    record = legacy_record(version, family)
    document = json.loads(v2.encode_record(record, reference_profile=True))
    if fault == "missing_task":
        document["tasks"].pop()
    elif fault == "component_digest":
        document["tasks"][0]["result"]["component_sha256"] = "0" * 64
    elif fault == "task_profile_digest":
        document["tasks"][0]["profile_sha256"] = "0" * 64
    elif fault == "source_binding":
        document["tasks"][0]["source"]["source_version"] = "0" * 64

    for profile in (record.profile, profiles.CheckedProfile(profiles.canonical_bytes(record.profile))):
        with pytest.raises(NlpBoundaryError, match="nlp_invalid_record"):
            v2.read_record(json.dumps(document).encode(), profile=profile)
    document.pop("profile_sha256")
    document.update(schema_version=record.schema_version, profile=record.profile.model_dump(mode="json"))
    with pytest.raises(NlpBoundaryError, match="nlp_invalid_record"):
        v2.read_record(json.dumps(document).encode())


def test_v4_record_size():
    record = legacy_record("v3", "joint")
    legacy = v2.encode_record(record)
    compact = v2.encode_record(record, reference_profile=True)
    assert len(legacy) - len(compact) >= len(profiles.canonical_bytes(record.profile)) - 128


@pytest.mark.parametrize("version,family", [("v2", "joint"), ("v3", "mentions")])
def test_verify_profile(version, family):
    from app.persistence import seal_integrity

    profile = profiles.read_profile(fixture(version, family + "-profile"))
    canonical = profiles.canonical_bytes(profile)
    digest = profile.identity_digest()
    assert seal_integrity.verify_profile(canonical, digest) == profile
    with pytest.raises(NlpBoundaryError, match="nlp_profile_mismatch"):
        seal_integrity.verify_profile(canonical, "0" * 64)
    with pytest.raises(NlpBoundaryError, match="nlp_invalid_profile"):
        seal_integrity.verify_profile(b"{", digest)


def test_verify_profile_refuses_noncanonical_bytes():
    from app.persistence import seal_integrity

    profile = profiles.read_profile(fixture("v3", "mentions-profile"))
    noncanonical = profiles.canonical_bytes(profile) + b"\n"
    assert profiles.read_profile(noncanonical) == profile
    with pytest.raises(NlpBoundaryError, match="nlp_noncanonical_profile"):
        seal_integrity.verify_profile(noncanonical, profile.identity_digest())


def test_stored_profile_size_limit():
    from app.persistence import seal_integrity

    limit = 1_048_576
    document = json.loads(fixture("v3", "mentions-profile"))
    labels = [dict(task="concept_mentions", label_id=f"synthetic.{index}", description="")
              for index in range(48)]
    document["components"][0]["executed_labels"].extend(labels)
    empty_descriptions = profiles.read_profile(json.dumps(document))
    available = limit - len(profiles.canonical_bytes(empty_descriptions))
    escaped, ascii_chars = divmod(available, 12)
    per_label, extra_labels = divmod(escaped, len(labels))
    for index, label in enumerate(labels):
        label["description"] = "\U0001f600" * (per_label + (index < extra_labels))
    labels[-1]["description"] += "a" * ascii_chars

    profile = profiles.read_profile(json.dumps(document))
    frame = profiles.canonical_bytes(profile)
    assert len(frame) == limit
    assert seal_integrity.verify_profile(frame, profile.identity_digest()) == profile

    labels[-1]["description"] += "a"
    oversized = profiles.read_profile(json.dumps(document))
    frame = profiles.canonical_bytes(oversized)
    assert len(frame) == limit + 1
    with pytest.raises(NlpBoundaryError, match="nlp_frame_too_large"):
        seal_integrity.verify_profile(frame, oversized.identity_digest())


def origin(value):
    return f"00000000-0000-4000-8000-{value:012}"


@pytest.fixture
def seal_data():
    member = dict(
        ordinal=0, creator_account_id="account.1", conversation_id="conversation.1",
        message_id="message.1", participant_id="participant.1", source_ref="source.1",
        source_version="0" * 64, source_revision=1, text_sha256="1" * 64,
        source_member_sha256="2" * 64, record_sha256="3" * 64,
        producing_attempt_fence=1, producing_job_attempt_id=origin(1),
    )
    return dict(
        job_id=origin(2), contribution_id=origin(3), installation_id="installation.1",
        organization_id="organization.1", creator_account_id="account.1", account_ref="account.ref.1",
        spec_sha256="4" * 64, profile_sha256="5" * 64, authorization_epoch=1,
        sealing_attempt_fence=2, sealing_job_attempt_id=origin(4), member_count=2,
        manifest_sha256="6" * 64, source_valid_until=10.5, created_at=1.5, sealed_at=2.5,
        members=(member, dict(member, ordinal=1, message_id="message.2", source_ref="source.2")),
    )


@pytest.mark.parametrize(("field", "changed"), [
    ("job_id", origin(5)),
    ("contribution_id", origin(5)),
    ("installation_id", "installation.2"),
    ("organization_id", "organization.2"),
    ("creator_account_id", "account.2"),
    ("account_ref", "account.ref.2"),
    ("spec_sha256", "7" * 64),
    ("profile_sha256", "7" * 64),
    ("authorization_epoch", 2),
    ("sealing_attempt_fence", 3),
    ("sealing_job_attempt_id", origin(5)),
    ("member_count", 1),
    ("manifest_sha256", "7" * 64),
    ("source_valid_until", None),
    ("created_at", 1.75),
    ("sealed_at", 2.75),
])
def test_seal_digest_binds_each_header_value(seal_data, field, changed):
    from app.persistence import seal_integrity as seal

    before = seal.SealDigestInput.model_validate(seal_data)
    after = seal.SealDigestInput.model_validate(dict(seal_data, **{field: changed}))
    assert seal.seal_digest(before) != seal.seal_digest(after)


@pytest.mark.parametrize(("field", "changed"), [
    ("ordinal", 2),
    ("creator_account_id", "account.2"),
    ("conversation_id", "conversation.2"),
    ("message_id", "message.3"),
    ("participant_id", "participant.2"),
    ("source_ref", "source.3"),
    ("source_version", "7" * 64),
    ("source_revision", 2),
    ("text_sha256", "7" * 64),
    ("source_member_sha256", "7" * 64),
    ("record_sha256", "7" * 64),
    ("producing_attempt_fence", 2),
    ("producing_job_attempt_id", origin(5)),
])
def test_seal_digest_binds_each_member_value(seal_data, field, changed):
    from app.persistence import seal_integrity as seal

    before = seal.SealDigestInput.model_validate(seal_data)
    first, second = seal_data["members"]
    seal_data["members"] = (dict(first, **{field: changed}), second)
    assert seal.seal_digest(before) != seal.seal_digest(seal.SealDigestInput.model_validate(seal_data))


def test_seal_digest_binds_ordered_members(seal_data):
    from app.persistence import seal_integrity as seal

    before = seal.SealDigestInput.model_validate(seal_data)
    seal_data["members"] = seal_data["members"][::-1]
    assert seal.seal_digest(before) != seal.seal_digest(seal.SealDigestInput.model_validate(seal_data))


def test_seal_digest_domain_and_canonical_encoding(seal_data):
    from app.persistence import seal_integrity as seal

    value = seal.SealDigestInput.model_validate(seal_data)
    expected = hashlib.sha256(b"knowledge-seal.v1\0" + profiles.canonical_bytes(value)).hexdigest()
    assert seal.seal_digest(value) == expected


@pytest.mark.parametrize("field", ["created_at", "sealed_at", "source_valid_until"])
def test_seal_digest_round_trips_sqlite_real_signed_zero(seal_data, field):
    from app.persistence import seal_integrity as seal

    original = seal.SealDigestInput.model_validate(dict(seal_data, **{field: -0.0}))
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE TABLE timestamps (value REAL)")
        connection.execute("INSERT INTO timestamps VALUES (?)", (-0.0,))
        (stored,) = connection.execute("SELECT value FROM timestamps").fetchone()
    assert stored == 0.0 and math.copysign(1.0, stored) == 1.0
    restored = seal.SealDigestInput.model_validate(dict(seal_data, **{field: stored}))
    assert seal.seal_digest(original) == seal.seal_digest(restored)


def test_seal_digest_fixed_vector(seal_data):
    from app.persistence import seal_integrity as seal

    value = seal.SealDigestInput.model_validate(dict(seal_data, member_count=0, members=(), source_valid_until=None))
    assert seal.seal_digest(value) == "12959364788e2995e1ea1dee7458710d458e4864d3195158c64152f93c0e1405"
