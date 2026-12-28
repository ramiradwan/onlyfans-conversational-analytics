"""The independent verifier reads existing encrypted stores and fails closed."""

from datetime import datetime, timedelta, timezone
import json

import pytest

from app.persistence.database import LocalSQLite
from app.security.local_data_key import MASTER_KEY_FILENAME
from tests.continuous_analytics_fixture import ACCOUNT, advance, cleanup, insert_message, make_fixture
from tools import analytics_qualification_package_oracle as oracle


pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]


def current_snapshot(fixture):
    fixture.follow()
    with fixture.rows.snapshot(ACCOUNT) as (state, cut):
        token = fixture.source.observed_token_in(state.messages, ACCOUNT)
        snapshot, _ = oracle.question_snapshot(state, token, cut, None)
        return snapshot.model_dump(mode="json")


@pytest.fixture
def packaged(tmp_path):
    directory = tmp_path / "data"
    fixture = make_fixture(directory, conversations=2, messages=2)
    fixture.clock.now = datetime.now(timezone.utc)
    with fixture.repositories.database.transaction() as db:
        db.execute("UPDATE account_messages SET sent_at=?", (
            (fixture.clock.now - timedelta(days=2)).isoformat(),))
    reference = current_snapshot(fixture)
    (directory / MASTER_KEY_FILENAME).write_bytes(b"synthetic-test-key-marker")
    (directory / "runtime.env").write_text(
        f'CANONICAL_DATABASE_PATH="{(directory / "canonical.sqlite3").as_posix()}"\n'
        f'ANALYTICS_PROJECTION_DATABASE_PATH="{(directory / "analytics.sqlite3").as_posix()}"\n',
        encoding="utf-8",
    )
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    inputs = {"data_directory": str(directory), "runtime_directory": str(runtime),
              "synthetic_account_id": ACCOUNT}
    yield fixture, reference, inputs, tmp_path / "verification.json"
    cleanup(fixture)


def test_oracle_replays_canonical_and_revalidates_persisted_content(packaged, monkeypatch):
    fixture, reference, inputs, output = packaged
    canonical = fixture.repositories.database.path
    before = canonical.read_bytes()
    monkeypatch.setattr(LocalSQLite, "connect", lambda self: pytest.fail("writable open"))
    result = oracle.verify_package(inputs, reference, output)
    assert result["expected"] == result["actual"]
    assert set(result["actual"]) == set(oracle._DIGESTS)
    assert all(result[field] is True for field in (
        "canonical_unchanged", "independent_rebuild_equal", "persisted_content_revalidated",
        "no_unpermitted_orphans"))
    assert result["stale_reference_rejected"] is None
    assert result["persisted_verifier_binding"]["snapshot"] == reference
    assert json.loads(output.read_text(encoding="utf-8")) == result
    assert canonical.read_bytes() == before
    assert "synthetic-test-key-marker" not in output.read_text(encoding="utf-8")


def test_oracle_checks_retired_reference_with_current_publication(packaged):
    fixture, previous, inputs, output = packaged
    with fixture.repositories.database.transaction() as db:
        db.execute("UPDATE account_messages SET text='Synthetic changed text' "
                   "WHERE creator_account_id=? AND message_id='m-0-0'", (ACCOUNT,))
        advance(db)
    current = current_snapshot(fixture)
    with pytest.raises(ValueError, match="oracle_snapshot_mismatch"):
        oracle.verify_package(inputs, previous, output)
    result = oracle.verify_package(inputs, current, output, previous)
    assert result["stale_reference_rejected"] is True


def test_repeated_read_is_bound_to_the_same_position(packaged):
    _fixture, reference, inputs, output = packaged
    result = oracle.verify_package(inputs, reference, output, reference)
    assert result["stale_reference_rejected"] is None
    assert result["source_snapshot_digest"] == result["previous_source_snapshot_digest"]


@pytest.mark.parametrize("failure", ["digest", "revision", "count", "deadline", "account", "predecessor"])
def test_oracle_refuses_mismatched_bindings(packaged, failure):
    _fixture, reference, inputs, output = packaged
    previous = None
    if failure == "digest":
        reference["source_snapshot_digest"] = "sha256:" + "0" * 64
    elif failure == "revision":
        reference["source_revision"] += 1
    elif failure == "count":
        reference["source_message_count"] += 1
    elif failure == "deadline":
        reference["retention_due_at"] = "2050-01-01T00:00:00Z"
    elif failure == "account":
        inputs["synthetic_account_id"] = "synthetic-other-owner"
    else:
        previous = dict(reference, source_revision=reference["source_revision"] + 1)
    with pytest.raises(ValueError):
        oracle.verify_package(inputs, reference, output, previous)
    assert not output.exists()


@pytest.mark.parametrize("pending", ["canonical", "findings", "missing"])
def test_visible_question_alone_does_not_prove_all_rows_and_erasure_are_current(packaged, pending):
    fixture, reference, inputs, output = packaged
    assert oracle.ready_position(inputs, reference) == {
        "applied_revision": reference["source_revision"], "completed_deletion_revision": 0}
    if pending == "canonical":
        with fixture.repositories.database.transaction() as db:
            db.execute("INSERT INTO derived_deletion_work(creator_account_id,target_revision) VALUES (?,1)",
                       (ACCOUNT,))
    else:
        with fixture.stores.projections.database.transaction() as db:
            if pending == "findings":
                db.execute("INSERT INTO nlp_erasure_state(account_ref,target_revision,account_wide,phase) "
                           "VALUES (?,1,0,'scan')", (reference["account_ref"],))
            else:
                db.execute("INSERT INTO message_analysis_missing SELECT 98765,account_no,conversation_ref,1,1 "
                           "FROM message_analysis_chats LIMIT 1")
    assert oracle.ready_position(inputs, reference) is None
    with pytest.raises(ValueError):
        oracle.verify_package(inputs, reference, output)
    assert not output.exists()


def test_closed_progress_requires_a_committed_unapplied_update(packaged):
    fixture, reference, inputs, _output = packaged
    with pytest.raises(ValueError, match="oracle_interrupted_catch_up_not_observed"):
        oracle.closed_progress(inputs)
    for index in range(2):
        with fixture.repositories.database.transaction() as db:
            insert_message(db, "chat-0", f"extra-{index}", fixture.clock.now - timedelta(days=1), index)
            advance(db)
        if index == 0:
            fixture.follow()
    with pytest.raises(ValueError, match="oracle_snapshot_mismatch"):
        oracle.ready_position(inputs, reference)
    assert oracle.closed_progress(inputs) == {
        "source_revision": reference["source_revision"] + 2,
        "applied_revision": reference["source_revision"] + 1, "message_count": 6, "stored_message_count": 5}
    fixture.follow()
    with pytest.raises(ValueError, match="oracle_interrupted_catch_up_not_observed"):
        oracle.closed_progress(inputs)


def test_oracle_requires_existing_key_before_opening_data(packaged, monkeypatch):
    _fixture, reference, inputs, output = packaged
    key = oracle.Path(inputs["data_directory"]) / MASTER_KEY_FILENAME
    key.unlink()
    monkeypatch.setattr(LocalSQLite, "__init__", lambda *a, **k: pytest.fail("database opened"))
    with pytest.raises(ValueError, match="oracle_existing_key_required"):
        oracle.verify_package(inputs, reference, output)
    assert not key.exists()


def test_oracle_refuses_stale_canonical_content_at_same_revision(packaged):
    fixture, reference, inputs, output = packaged
    with fixture.repositories.database.transaction() as db:
        db.execute("UPDATE account_messages SET text='Synthetic changed text' "
                   "WHERE creator_account_id=? AND message_id='m-0-0'", (ACCOUNT,))
    with pytest.raises(ValueError, match="oracle_source_not_current"):
        oracle.verify_package(inputs, reference, output)
    assert not output.exists()


def test_oracle_requires_the_offered_conflicts_even_when_rows_stay_equal(packaged):
    fixture, reference, inputs, output = packaged
    with pytest.raises(ValueError, match="oracle_conflicting_observations_mismatch"):
        oracle.verify_package(inputs, reference, output, expected_conflicts={"m-0-0"})
    assert not output.exists()
    with fixture.repositories.database.transaction() as db:
        db.execute("""INSERT INTO entity_conflicts(creator_account_id,entity_kind,entity_id,existing_hash,
                   incoming_hash,stream_epoch,source_seq,observed_at,reason)
                   VALUES (?,'message','m-0-0','message-hash','changed',1,20,?,'stored_version_kept')""",
                   (ACCOUNT, fixture.clock.now.isoformat()))
        advance(db)
    result = oracle.verify_package(inputs, current_snapshot(fixture), output, previous_snapshot=reference,
                                   expected_messages=_expected_messages(fixture), expected_conflicts={"m-0-0"})
    assert result["confirmed_conflicts"] == 1
    assert result["fixture_content_equal"] is True
    assert "m-0-0" not in output.read_text(encoding="utf-8")


def test_oracle_detects_canonical_commit_during_replay(packaged, monkeypatch):
    fixture, reference, inputs, output = packaged
    rebuild = oracle.expected_digests

    def changing(source, account, now):
        result = rebuild(source, account, now)
        with fixture.repositories.database.transaction() as db:
            advance(db)
        return result

    monkeypatch.setattr(oracle, "expected_digests", changing)
    with pytest.raises(ValueError, match="oracle_source_changed_during_verification"):
        oracle.verify_package(inputs, reference, output)
    assert not output.exists()


@pytest.mark.parametrize(("damage", "reason"), [
    ("UPDATE message_analysis_sums SET messages=999 WHERE scope=0", "oracle_snapshot_mismatch"),
    ("UPDATE message_analysis_sums SET runs=999 WHERE scope=0", "analysis_sums_mismatch"),
    ("INSERT INTO message_analysis_mentions VALUES (98765,1,1,1)", "oracle_orphan_content"),
])
def test_oracle_revalidates_derived_rows(packaged, damage, reason):
    fixture, reference, inputs, output = packaged
    with fixture.stores.projections.database.transaction() as db:
        db.execute(damage)
    with pytest.raises(ValueError, match=reason):
        oracle.verify_package(inputs, reference, output)
    assert not output.exists()


def test_oracle_output_cannot_mutate_runtime_data(packaged):
    _fixture, reference, inputs, _output = packaged
    with pytest.raises(ValueError, match="oracle_output_inside_data_directory"):
        oracle.verify_package(inputs, reference, oracle.Path(inputs["data_directory"]) / "verification.json")


def _expected_messages(fixture):
    at = (fixture.clock.now - timedelta(days=2)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return [[f"m-{chat}-{message}", f"chat-{chat}", "synthetic-fan", "Thanks pricing", at,
             "inbound" if message % 2 == 0 else "outbound"]
            for chat in range(2) for message in range(2)]


def test_oracle_compares_offered_fixture_content_without_writing_it(packaged):
    fixture, reference, inputs, output = packaged
    expected = _expected_messages(fixture)
    result = oracle.verify_package(inputs, reference, output, expected_messages=expected)
    from tools.analytics_qualification_packaged import _verified_rows
    content_hash = result["expected_messages_sha256"]
    assert _verified_rows(result, reference, 4, content_hash)
    assert not _verified_rows(result, dict(reference, source_revision=500), 4, content_hash)
    assert not _verified_rows(result, dict(reference, retention_due_at="2050-01-01T00:00:00Z"), 4, content_hash)
    assert not _verified_rows(dict(result, schema="analytics-package-oracle.v1"), reference, 4, content_hash)
    assert result["fixture_content_equal"] is True
    assert result["expected_message_count"] == 4
    assert result["expected_messages_sha256"] == result["actual_messages_sha256"]
    assert len(result["expected_messages_sha256"]) == 64
    assert "Thanks pricing" not in output.read_text(encoding="utf-8")


@pytest.mark.parametrize("field", range(6))
def test_oracle_refuses_equal_count_fixture_field_loss(packaged, field):
    fixture, reference, inputs, output = packaged
    expected = _expected_messages(fixture)
    expected[0][field] = "2000-01-01T00:00:00.000Z" if field == 4 else "altered"
    expected.sort(key=lambda row: row[0])
    with pytest.raises(ValueError, match="oracle_fixture_content_mismatch"):
        oracle.verify_package(inputs, reference, output, expected_messages=expected)
    assert not output.exists()


def test_oracle_refuses_missing_expected_message(packaged):
    fixture, reference, inputs, output = packaged
    with pytest.raises(ValueError, match="oracle_fixture_content_mismatch"):
        oracle.verify_package(inputs, reference, output, expected_messages=_expected_messages(fixture)[1:])
    assert not output.exists()
