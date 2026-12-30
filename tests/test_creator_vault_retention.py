from __future__ import annotations

import json
import random
import shutil
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from app.persistence import history, sqlite_api as sqlite3
from app.persistence.backup import backup_canonical_database
from app.persistence.database import CanonicalSQLite
from app.persistence.managed_recovery import prune_managed_recovery_files
from app.persistence.migrations import MigrationRunner
from app.persistence.retention import CreatorVaultRetention, RetentionPolicyError
from app.persistence.retention_restore import restore_canonical_with_deletion_barriers

from tests import test_history_v2 as snapshots

pytestmark = [pytest.mark.ci_tier('integration')]

ACCOUNT = "creator-account"
NOW = datetime(2026, 8, 31, 0, 0, tzinfo=timezone.utc)


def database(path: Path) -> CanonicalSQLite:
    value = CanonicalSQLite(path)
    MigrationRunner(value).run()
    return value


def seed_message(
    db: CanonicalSQLite,
    *,
    message_id: str = "message-1",
    chat_id: str = "chat-1",
    sender_id: str = "participant-1",
    sent_at: datetime = NOW - timedelta(days=2),
    origin: str = "ordinary",
    deleted: bool = False,
) -> int:
    now = NOW.isoformat()
    with db.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO account_heads(creator_account_id,updated_at) VALUES (?,?)",
            (ACCOUNT, now),
        )
        connection.execute(
            """INSERT OR IGNORE INTO account_chats(
                   creator_account_id,chat_id,record_kind,platform_user_id,display_name,
                   upstream_updated_at,content_hash,winning_stream_epoch,winning_source_seq,
                   winning_event_id,is_deleted,updated_at,lifecycle_origin,lifecycle_started_at)
               VALUES (?,?,'full',?,'Participant',?,'chat-hash',1,1,'chat-event',0,?,?,?)""",
            (ACCOUNT, chat_id, sender_id, now, now, origin, now),
        )
        return connection.execute(
            """INSERT OR IGNORE INTO account_messages(
                   creator_account_id,message_id,chat_id,sender_platform_user_id,text,sent_at,
                   direction,upstream_updated_at,content_hash,winning_stream_epoch,
                   winning_source_seq,winning_event_id,is_deleted,updated_at,
                   lifecycle_origin,lifecycle_started_at)
               VALUES (?,?,?,?,?,?,'inbound',NULL,'message-hash',1,1,'message-event',?,?,?,?)""",
            (ACCOUNT, message_id, chat_id, sender_id, "private text", sent_at.isoformat(),
             int(deleted), now, origin, now),
        ).rowcount


def get_message(db: CanonicalSQLite, message_id: str = "message-1"):
    with db.read() as connection:
        return connection.execute(
            "SELECT * FROM account_messages WHERE creator_account_id=? AND message_id=?",
            (ACCOUNT, message_id),
        ).fetchone()


def legacy_account(db, account=ACCOUNT):
    """Model the working period preserved for an account present at upgrade."""
    with db.transaction() as cx:
        cx.execute("INSERT OR IGNORE INTO account_heads(creator_account_id,updated_at) VALUES (?,?)",
                   (account, NOW.isoformat()))
        assert cx.execute("UPDATE archive_policies SET working_days=30 WHERE creator_account_id=?", (account,)).rowcount == 1


def test_upgrading_keeps_existing_periods_and_only_new_accounts_get_ninety_days(tmp_path):
    db = _previous_store(tmp_path, 49)
    old = CreatorVaultRetention(db, clock=lambda: NOW)
    assert old.policy(ACCOUNT).working_days == 30
    saved = old.set_policy("long", "finite", finite_horizon_days=365, creator_action_ref="old")
    assert seed_message(db, sent_at=NOW - timedelta(days=30))
    assert MigrationRunner(db).run() == [50]
    vault = CreatorVaultRetention(db, clock=lambda: NOW)
    assert vault.policy("long") == saved
    assert vault.policy(ACCOUNT).working_days == 30
    assert vault.enforce(ACCOUNT) == ["message-1"]
    fresh = vault.policy("new")
    assert fresh.working_days == fresh.source_days == 90
    assert not fresh.enabled
    assert vault.set_policy("new", "finite", finite_horizon_days=365, creator_action_ref="long").source_days == 90
    assert vault.set_policy("new", "disabled", creator_action_ref="off").working_days == 90
    assert vault.set_policy("long", "disabled", creator_action_ref="off").working_days == 30


def test_export_excludes_records_expiring_between_sweeps(tmp_path: Path) -> None:
    from app.persistence.archive_export import CreatorVaultExporter

    db = database(tmp_path / "canonical.sqlite3")
    legacy_account(db)
    seed_message(db, sent_at=NOW)
    seed_message(db, message_id="surviving", chat_id="chat-2", sent_at=NOW + timedelta(hours=12))
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    retention.set_policy(ACCOUNT, "finite", finite_horizon_days=40, creator_action_ref="test")
    export = CreatorVaultExporter(db, clock=lambda: NOW + timedelta(days=40)).build(ACCOUNT)
    assert [row["message_id"] for row in export.messages] == ["surviving"], "export included an expired record"
    assert [row["conversation_id"] for row in export.conversations] == ["chat-2"]


def test_vault_disabled_by_default(tmp_path: Path) -> None:
    retention = CreatorVaultRetention(database(tmp_path / "canonical.sqlite3"), clock=lambda: NOW)
    policy = retention.policy(ACCOUNT)
    assert policy.enabled is False
    assert policy.working_days == policy.source_days == 90
    assert policy.policy_type == "disabled"


def test_existing_rows_are_working_purpose_until_explicit_vault_enable(tmp_path: Path) -> None:
    db = database(tmp_path / "canonical.sqlite3")
    seed_message(db)
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    with db.read() as connection:
        before = connection.execute(
            "SELECT working_purpose,vault_purpose FROM archive_membership WHERE creator_account_id=?",
            (ACCOUNT,),
        ).fetchone()
    assert tuple(before) == (1, 0)
    retention.set_policy(ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="enable")
    with db.read() as connection:
        after = connection.execute(
            "SELECT working_purpose,vault_purpose FROM archive_membership WHERE creator_account_id=?",
            (ACCOUNT,),
        ).fetchone()
    assert tuple(after) == (1, 1)


@pytest.mark.parametrize("working,days", [(30, None), (30, 30), (90, None), (90, 90)])
def test_extension_finishes_old_deadlines_across_restart(tmp_path, monkeypatch, working, days):
    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "closed")
    monkeypatch.setattr("app.persistence.retention.EXPIRY_GROUP_SIZE", 1)
    path = tmp_path / "deadline.db"
    db = database(path)
    vault = CreatorVaultRetention(db, clock=lambda: NOW)
    if working == 30:
        legacy_account(db)
    if days:
        vault.set_policy(ACCOUNT, "finite", finite_horizon_days=days, creator_action_ref="first")
    before = vault.policy(ACCOUNT)
    cut = NOW - timedelta(days=days or working)
    for offset in (-1, 0, 1):
        assert seed_message(db, message_id=str(offset), sent_at=cut + timedelta(microseconds=offset))
    change = dict(finite_horizon_days=365, creator_action_ref="extend",
                  expected_revision=before.revision, sweep_seconds=0)
    assert vault.set_policy(ACCOUNT, "finite", **change) is None
    assert {row["scope_key"] for row in vault.barriers(ACCOUNT)} == {"-1"}

    reopened = CanonicalSQLite(path)
    vault = CreatorVaultRetention(reopened, clock=lambda: NOW)
    assert vault.policy(ACCOUNT) == before
    if days:
        with pytest.raises(RetentionPolicyError, match="outside the archive period"):
            vault.import_message(ACCOUNT, action_ref="late", conversation=snapshots.chat(),
                                 message=snapshots.raw_message("late", sent_at=cut.isoformat()))
    saved = vault.set_policy(ACCOUNT, "finite", **change)
    assert not saved.shared and saved.source_days == 90
    assert {row["scope_key"] for row in vault.barriers(ACCOUNT)} == {"-1", "0"}
    assert get_message(reopened, "1") is not None
    assert not seed_message(reopened, message_id="0", sent_at=cut)


def test_extension_waits_for_an_import_and_uses_the_old_deadline(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "closed")
    db = database(tmp_path / "import.db")
    vault = CreatorVaultRetention(db, clock=lambda: NOW)
    before = vault.set_policy(ACCOUNT, "finite", finite_horizon_days=90, creator_action_ref="first")
    started, extending = Event(), Event()

    def import_clock():
        # The import already owns the writer. Its message expires while the change waits.
        started.set()
        assert extending.wait(5)
        return NOW - timedelta(microseconds=1)

    def extend():
        extending.set()
        return vault.set_policy(ACCOUNT, "finite", finite_horizon_days=365,
                                expected_revision=before.revision, creator_action_ref="extend")

    importer = CreatorVaultRetention(db, clock=import_clock)
    cut = NOW - timedelta(days=90)
    with ThreadPoolExecutor(2) as pool:
        importing = pool.submit(importer.import_message, ACCOUNT, action_ref="first", conversation=snapshots.chat(),
                                message=snapshots.raw_message("incoming", sent_at=cut.isoformat()))
        assert started.wait(5)
        changing = pool.submit(extend)
        importing.result()
        assert changing.result().finite_horizon_days == 365
    assert get_message(db, "incoming") is None
    assert {row["scope_key"] for row in vault.barriers(ACCOUNT)} == {"incoming"}


def test_indefinite_policy_fails_closed_and_can_be_exercised_with_explicit_gate(tmp_path: Path) -> None:
    db = database(tmp_path / "canonical.sqlite3")
    with pytest.raises(RetentionPolicyError, match="gate is closed"):
        CreatorVaultRetention(db, clock=lambda: NOW).set_policy(
            ACCOUNT, "indefinite_until_delete", creator_action_ref="request"
        )
    policy = CreatorVaultRetention(db, indefinite_gate=lambda: True, clock=lambda: NOW).set_policy(
        ACCOUNT, "indefinite_until_delete", creator_action_ref="test-gate"
    )
    assert policy.enabled and policy.indefinite_gate_open


def test_finite_expiry_uses_original_source_time_and_stale_replay_is_blocked(tmp_path: Path) -> None:
    db = database(tmp_path / "canonical.sqlite3")
    legacy_account(db)
    source_time = NOW - timedelta(days=45)
    seed_message(db, sent_at=source_time)
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    retention.set_policy(ACCOUNT, "finite", finite_horizon_days=30, creator_action_ref="finite")
    assert get_message(db) is None
    assert retention.enforce(ACCOUNT, now=NOW) == []
    assert seed_message(db, sent_at=source_time) == 0
    assert get_message(db) is None
    assert retention.barriers(ACCOUNT)[0]["provenance"] == "retention_expiry"


def test_shortening_finite_policy_enforces_new_boundary_before_return(tmp_path: Path) -> None:
    db = database(tmp_path / "canonical.sqlite3")
    legacy_account(db)
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    retention.set_policy(ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="long")
    seed_message(db, message_id="old", chat_id="old-chat", sent_at=NOW - timedelta(days=120))
    seed_message(db, message_id="young", chat_id="young-chat", sent_at=NOW - timedelta(days=10))
    assert get_message(db, "old") is not None

    retention.set_policy(ACCOUNT, "finite", finite_horizon_days=30, creator_action_ref="short")

    assert get_message(db, "old") is None
    assert get_message(db, "young") is not None
    assert any(row["scope_key"] == "old" and row["provenance"] == "retention_expiry"
               for row in retention.barriers(ACCOUNT))


@pytest.mark.parametrize(
    "stale_path",
    [
        "passive-capture",
        "history-acquisition",
        "durable-outbox-retry",
        "snapshot-repair",
        "reconnect",
        "reinstall",
        "projection-rebuild",
        "migration-recovery",
        "stale-extension",
        "stale-local-runtime",
    ],
)
def test_durable_barrier_blocks_ordinary_reentry(tmp_path: Path, stale_path: str) -> None:
    db = database(tmp_path / f"{stale_path}.sqlite3")
    seed_message(db)
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    retention.delete_message(ACCOUNT, "message-1")
    assert seed_message(db) == 0
    assert get_message(db) is None


def test_selective_and_delete_all_scopes(tmp_path: Path) -> None:
    db = database(tmp_path / "canonical.sqlite3")
    seed_message(db, message_id="m1", chat_id="c1", sender_id="p1")
    seed_message(db, message_id="m2", chat_id="c2", sender_id="p2")
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    retention.delete_conversation(ACCOUNT, "c1")
    assert get_message(db, "m1") is None
    assert get_message(db, "m2") is not None
    retention.delete_all(ACCOUNT)
    assert get_message(db, "m2") is None


def test_barrier_survives_reopen_and_vault_disable_reenable(tmp_path: Path) -> None:
    path = tmp_path / "canonical.sqlite3"
    db = database(path)
    seed_message(db)
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    retention.set_policy(ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="enable-1")
    retention.delete_message(ACCOUNT, "message-1")
    retention.set_policy(ACCOUNT, "disabled", creator_action_ref="disable")
    retention.set_policy(ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="enable-2")
    reopened = CanonicalSQLite(path)
    assert seed_message(reopened) == 0
    assert get_message(reopened) is None
    assert CreatorVaultRetention(reopened, clock=lambda: NOW).barriers(ACCOUNT)


def test_unlink_deletes_archive_after_confirmation(tmp_path: Path) -> None:
    db = database(tmp_path / "canonical.sqlite3")
    seed_message(db)
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    policy = retention.set_policy(
        ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="enable"
    )

    with pytest.raises(RetentionPolicyError, match="archive_policy_changed"):
        retention.unlink(ACCOUNT, expected_revision=policy.revision - 1)
    assert get_message(db) is not None
    deletion_revision = retention.unlink(ACCOUNT, expected_revision=policy.revision)
    assert isinstance(deletion_revision, int)
    assert get_message(db) is None
    disconnected = retention.policy(ACCOUNT)
    assert not disconnected.enabled and not disconnected.shared
    assert disconnected.revision == policy.revision + 1


def test_explicit_creator_import_cannot_reuse_deleted_id(tmp_path: Path) -> None:
    db = database(tmp_path / "canonical.sqlite3")
    seed_message(db)
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    retention.set_policy(ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="enable")
    retention.delete_message(ACCOUNT, "message-1")
    conversation = {"chat_id": "chat-1", "platform_user_id": "participant-1"}
    original = snapshots.raw_message("message-1", sent_at=(NOW - timedelta(days=2)).isoformat())
    with pytest.raises(RetentionPolicyError, match="message was deleted"):
        retention.import_message(ACCOUNT, action_ref="retry", conversation=conversation, message=original)
    retention.import_message(ACCOUNT, action_ref="new", conversation=conversation, message=dict(original, message_id="new"))
    assert get_message(db, "new")["lifecycle_origin"] == "creator_import"
    assert seed_message(db) == 0
    assert get_message(db) is None


def test_delete_queues_projection_reseed(tmp_path: Path) -> None:
    db = database(tmp_path / "canonical.sqlite3")
    seed_message(db)
    CreatorVaultRetention(db, clock=lambda: NOW).delete_message(ACCOUNT, "message-1")
    with db.read() as connection:
        rows = connection.execute(
            "SELECT work_kind,conversation_id,canonical_revision FROM projection_work WHERE creator_account_id=?",
            (ACCOUNT,),
        ).fetchall()
        head = connection.execute(
            "SELECT canonical_revision FROM account_heads WHERE creator_account_id=?", (ACCOUNT,),
        ).fetchone()[0]
    assert [tuple(row) for row in rows] == [("entity", "chat-1", head)]
    assert head == 1


def test_deletion_fence_follows_transaction_outcome(tmp_path: Path, monkeypatch) -> None:
    from contextlib import contextmanager

    from app.persistence.deletion_operations import ManagedDeletionOperations

    db = database(tmp_path / "canonical.sqlite3")
    db.track_deletion_fences(frozenset())
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    transaction = db.transaction

    @contextmanager
    def rollback():
        with transaction() as connection:
            yield connection
            assert db.deletion_fenced(ACCOUNT)
            raise RuntimeError("synthetic rollback")

    with monkeypatch.context() as fault:
        fault.setattr(db, "transaction", rollback)
        with pytest.raises(RuntimeError, match="synthetic rollback"):
            retention.delete_message(ACCOUNT, "message-1")
    assert not db.deletion_fenced(ACCOUNT)
    assert not ManagedDeletionOperations(db).fenced_accounts()

    revision = retention.delete_message(ACCOUNT, "message-1")
    assert db.deletion_fenced(ACCOUNT)

    @contextmanager
    def fail_after_commit():
        with transaction() as connection:
            yield connection
            assert db.deletion_fenced(ACCOUNT)
        raise RuntimeError("synthetic post-commit failure")

    receipt = json.dumps({"target_revision": revision, "account_revision": revision, "store_identity": "synthetic-store",
                          "deletion_evidence": ManagedDeletionOperations(db).evidence(ACCOUNT, revision)})
    with monkeypatch.context() as fault:
        fault.setattr(db, "transaction", fail_after_commit)
        with pytest.raises(RuntimeError, match="synthetic post-commit failure"):
            ManagedDeletionOperations(db).acknowledge(ACCOUNT, revision, "synthetic-store", receipt)
    assert not db.deletion_fenced(ACCOUNT)
    assert not ManagedDeletionOperations(db).fenced_accounts()


@pytest.mark.parametrize("expiry", [False, True])
def test_restore_reconciles_current_deletion_barrier_before_publication(tmp_path: Path, expiry) -> None:
    path = tmp_path / "canonical.sqlite3"
    db = database(path)
    legacy_account(db)
    seed_message(db)
    with db.transaction() as cx:
        cx.execute("""INSERT INTO entity_conflicts(
                      creator_account_id,entity_kind,entity_id,existing_hash,incoming_hash,
                      stream_epoch,source_seq,observed_at,reason)
                      VALUES (?,'message','message-1','original-hash','changed-hash',1,2,?,'stored_version_kept')""",
                   (ACCOUNT, NOW.isoformat()))
    backup = tmp_path / "before-delete.backup"
    backup_canonical_database(db, backup)
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    if expiry:
        assert retention.enforce(ACCOUNT, now=NOW + timedelta(days=30)) == ["message-1"]
    else:
        retention.delete_message(ACCOUNT, "message-1")
    restore_canonical_with_deletion_barriers(backup, path, overwrite=True)
    restored = CanonicalSQLite(path)
    assert get_message(restored) is None
    with restored.read() as cx:
        assert not cx.execute("SELECT 1 FROM entity_conflicts").fetchone()
    assert CreatorVaultRetention(restored, clock=lambda: NOW).barriers(ACCOUNT)


def test_managed_recovery_helper_prunes_complete_cohort_after_thirty_days(tmp_path: Path) -> None:
    old = NOW - timedelta(days=31)
    recent = NOW - timedelta(days=1)
    for name, created in (("old.backup", old), ("recent.backup", recent)):
        backup = tmp_path / name
        backup.write_text("encrypted", encoding="utf-8")
        backup.with_name(name + ".manifest.json").write_text(
            json.dumps({"created_at": created.isoformat()}), encoding="utf-8"
        )
        backup.with_name(name + ".key.dpapi").write_text("wrapped", encoding="utf-8")
    removed = prune_managed_recovery_files(tmp_path, now=NOW)
    assert {path.name for path in removed} == {
        "old.backup", "old.backup.manifest.json", "old.backup.key.dpapi"
    }
    assert (tmp_path / "recent.backup").exists()


@pytest.mark.parametrize("policy,days", [
    ("disabled", None), ("finite", 7), ("finite", 365),
    ("export_and_delete", None), ("indefinite_until_delete", None),
])
@pytest.mark.parametrize("baseline", [30, 90])
def test_exact_purpose_boundaries(tmp_path, policy, days, baseline):
    db = database(tmp_path / "clock.db")
    if baseline == 30:
        legacy_account(db)
    clock = NOW + timedelta(microseconds=543210)
    retention = CreatorVaultRetention(db, clock=lambda: clock, indefinite_gate=lambda: True)
    retention.set_policy(ACCOUNT, policy, finite_horizon_days=days, creator_action_ref="choose")
    expected = set()
    for working, vault in ((0, 0), (0, 1), (1, 0), (1, 1)):
        horizon = max(baseline * working, (days or 0) * vault)
        for offset in (-8, 5):
            for us in (-1, 0, 1):
                key = f"{working}-{vault}-{offset}-{us}"
                sent = (clock - timedelta(days=horizon, microseconds=us)).astimezone(
                    timezone(timedelta(hours=offset, minutes=30)))
                assert seed_message(db, message_id=key, sent_at=sent, deleted=offset < 0)
                with db.transaction() as cx:
                    cx.execute("UPDATE archive_membership SET working_purpose=?,vault_purpose=? "
                               "WHERE message_id=?", (working, vault, key))
                if vault and policy == "indefinite_until_delete":
                    continue
                if not horizon or us >= 0:
                    expected.add(key)
    assert set(retention.enforce(ACCOUNT)) == expected
    assert {row["scope_key"] for row in retention.barriers(ACCOUNT)} == expected


def _previous_store(root, version=31):
    folder = root / "previous"
    folder.mkdir()
    for path in (Path(__file__).parents[1] / "app/persistence/sql").glob("*.sql"):
        if int(path.name[:4]) <= version:
            shutil.copyfile(path, folder / path.name)
    db = CanonicalSQLite(root / "previous.db")
    MigrationRunner(db, migrations_dir=folder).run()
    return db


def _raw(cx, seq, document, stream="a", account=ACCOUNT):
    cx.execute("INSERT OR IGNORE INTO ingest_streams VALUES (?,?,?,?)",
               (account, "installation", stream, NOW.isoformat()))
    cx.execute("INSERT INTO raw_ingest_events VALUES (?,?,?,?,?,'passive',?,?,?,?)",
               (account, "installation", stream, str(seq), seq, NOW.isoformat(),
                str(seq), document, NOW.isoformat()))


def test_index_install_preserves_verified_safety_history(tmp_path):
    from app.analytics.nlp_report_maintenance import verify_tracking

    db = _previous_store(tmp_path)
    seed_message(db)
    CreatorVaultRetention(db, clock=lambda: NOW).delete_message(ACCOUNT, "message-1")

    def history():
        with db.read() as cx:
            _, digest = verify_tracking(cx, None)
            revision, identity = cx.execute(
                "SELECT safety_revision,safety_identity FROM analytics_change_heads WHERE creator_account_id=?",
                (ACCOUNT,)).fetchone()
            assert revision > 0 and len(identity) == 16
            return digest, revision, identity

    prior = history()
    assert MigrationRunner(db).run() == list(range(32, 51))
    assert history() == prior


def test_upgrade_expired_deleted_rows_and_missing_membership(tmp_path):
    db = _previous_store(tmp_path)
    for initial in (False, True):
        assert seed_message(db, message_id=str(initial), sent_at=NOW - timedelta(days=31), deleted=initial)
    with db.transaction() as cx:
        cx.execute("UPDATE account_messages SET is_deleted=1")
        _raw(cx, 1, '{"list":[{"message_id":"True"},{"message_id":"False"}]}')
    assert MigrationRunner(db).run() == list(range(32, 51))
    assert set(CreatorVaultRetention(db, clock=lambda: NOW).enforce(ACCOUNT)) == {"True", "False"}
    with db.read() as cx:
        for table in ("account_messages", "raw_ingest_events", "raw_event_references"):
            assert not cx.execute(f"SELECT 1 FROM {table}").fetchall()


def test_upgrade_refuses_unparseable_raw_and_rolls_back(tmp_path):
    db = _previous_store(tmp_path)
    with db.transaction() as cx:
        _raw(cx, 1, '{"message_id":1}')
        _raw(cx, 2, '{')
    with pytest.raises(sqlite3.DatabaseError, match="malformed JSON"):
        MigrationRunner(db).run()
    with db.read() as cx:
        assert cx.execute("PRAGMA user_version").fetchone()[0] == 31
        assert cx.execute("SELECT COUNT(*) FROM raw_ingest_events").fetchone()[0] == 2
        assert not cx.execute("SELECT 1 FROM sqlite_master WHERE name='raw_event_references'").fetchall()


def test_raw_reference_lifecycle_does_not_stamp(tmp_path):
    db = database(tmp_path / "raw.db")
    seed_message(db)
    CreatorVaultRetention(db, clock=lambda: NOW).delete_message(ACCOUNT, "gone")

    def stamps(cx):
        return [tuple(row) for row in cx.execute("SELECT * FROM canonical_change_record ORDER BY 1,2,3")]

    with db.read() as cx:
        before = stamps(cx)
    with db.transaction() as cx:
        _raw(cx, 1, '{"message_id":1,"message_id":"1"}')
        _raw(cx, 2, '{"message_id":"gone"}')
        assert [x[0] for x in cx.execute("SELECT scope_key FROM raw_event_references")] == ["1"]
        cx.execute("""UPDATE raw_ingest_events SET event_json='{"chat_id":"else"}' WHERE source_seq=1""")
        assert [x[0] for x in cx.execute("SELECT scope_key FROM raw_event_references")] == ["else"]
        cx.execute("INSERT OR REPLACE INTO raw_ingest_events SELECT * FROM raw_ingest_events WHERE source_seq=1")
        assert [x[0] for x in cx.execute("SELECT scope_key FROM raw_event_references")] == ["else"]
        cx.execute("""UPDATE raw_ingest_events SET event_json='{"message_id":"gone"}' WHERE source_seq=1""")
        assert not cx.execute("SELECT 1 FROM raw_event_references").fetchall()
        assert all(json.loads(row[0]) == {"redacted_by_deletion_barrier": True} for row in
                   cx.execute("SELECT event_json FROM raw_ingest_events"))
        _raw(cx, 3, '{"conversation_id":"active"}')
        cx.execute("DELETE FROM ingest_streams")
        assert not cx.execute("SELECT 1 FROM raw_event_references").fetchall()
        assert stamps(cx) == before
    with db.read() as cx:
        assert stamps(cx) == before


def test_barrier_predicate_matches_previous_triggers_after_every_step(tmp_path):
    old = _previous_store(tmp_path)
    new = database(tmp_path / "current.db")
    rng = random.Random(4813)
    keys = ("message_id", "chat_id", "conversation_id", "sender_platform_user_id",
            "platform_user_id", "other")
    values = (7, "7", True, False, None, "participant-1", "chat-1", "message-1",
              "unrelated", ["a"], {"k": 1})
    events = ['{"message_id":7,"message_id":"other","v":[{"chat_id":"chat-1"}]}',
              '{"outer":[{"conversation_id":"chat-1"}]}', '{"message_id":"message-1"}',
              '{"message_id":["a"]}', '{"sender_platform_user_id":"participant-1"}']
    for _ in range(60):
        event = [{rng.choice(keys): rng.choice(values)} for _ in range(rng.randrange(1, 6))]
        events.append(json.dumps({"a": [event, {"b": event}]}, separators=(",", ":")))

    for db in (old, new):
        seed_message(db)
        seed_message(db, message_id="other", chat_id="other", sender_id="other")

    def survivors(cx):
        return {table: sorted(tuple(row) for row in cx.execute(f"SELECT * FROM {table}"))
                for table in ("raw_ingest_events", "participant_deletion_chat_scopes", "account_messages",
                              "account_chats", "deletion_barriers")}

    with old.transaction() as reference, new.transaction() as indexed:
        def both(operation):
            operation(reference)
            operation(indexed)
            assert survivors(reference) == survivors(indexed)

        for seq, event in enumerate(events, 1):
            for stream in ("a", "b"):
                both(lambda cx: _raw(cx, seq, event, stream))
        both(lambda cx: _raw(cx, 1, events[0], account="unrelated"))
        both(lambda cx: cx.execute("INSERT INTO deletion_barriers VALUES (?,'message','unused',1,?,'test')",
                                   (ACCOUNT, NOW.isoformat())))
        both(lambda cx: cx.execute("UPDATE deletion_barriers SET scope_key='other',deletion_revision=2 "
                                   "WHERE scope_key='unused'"))
        for revision, (kind, key) in enumerate((
            ("message", "7"), ("message", '["a"]'), ("message", "message-1"),
            ("participant", "participant-1"), ("conversation", "other"), ("account", "*")
        ), 3):
            both(lambda cx: cx.execute("INSERT INTO deletion_barriers VALUES (?,?,?,?,?,?)",
                                       (ACCOUNT, kind, key, revision, NOW.isoformat(), "test")))
            for event in events[:10]:
                seq += 1
                both(lambda cx: _raw(cx, seq, event))
            both(lambda cx: cx.execute("UPDATE deletion_barriers SET deletion_revision=deletion_revision+1 "
                                       "WHERE scope_kind=? AND scope_key=?", (kind, key)))


def test_staged_upload_removal_seeks_only_matching_cohorts(tmp_path):
    db = database(tmp_path / "uploads.db")
    assert seed_message(db)

    def upload(cx, index):
        key = (ACCOUNT, "installation", "stream", str(index))
        now = NOW.isoformat()
        cx.execute("""INSERT INTO snapshot_uploads(
                       creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,through_seq,
                       chunk_count,expected_chats,expected_messages,expected_coverage_evidence,
                       begin_fingerprint,state,created_at)
                       VALUES (?,?,?,?,0,2,1,1,0,'fingerprint','staging',?)""", (*key, now))
        for chunk, kind in enumerate(("chat", "message")):
            cx.execute("INSERT INTO snapshot_chunks VALUES (?,?,?,?,?,?,1,'fingerprint',?)",
                       (*key, chunk, kind, now))
        cx.execute("""INSERT INTO snapshot_chat_records(
                       creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,chat_id,
                       chunk_index,record_json,is_tombstone,record_kind,content_hash)
                       VALUES (?,?,?,?,?,0,'{}',0,'placeholder','hash')""", (*key, f"chat-{index}"))
        cx.execute("""INSERT INTO snapshot_message_records(
                       creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,message_id,
                       chat_id,chunk_index,record_json,is_tombstone,sender_platform_user_id,text,
                       sent_at,direction,content_hash)
                       VALUES (?,?,?,?,?,?,1,'{}',0,'sender','body',?,'inbound','hash')""",
                   (*key, f"message-{index}", f"chat-{index}", now))

    def measure(cx, size):
        counts = []
        for scope, key in (("message", "message-1"), ("conversation", "chat-1")):
            cx.execute("SAVEPOINT removal")
            counts.append(0)

            def tick():
                counts[-1] += 1
                return 0

            cx.set_progress_handler(tick, 100)
            try:
                CreatorVaultRetention._record_barrier(cx, ACCOUNT, scope, key, "creator_delete", NOW)
            finally:
                cx.set_progress_handler(None, 0)
            for table in ("snapshot_chat_records", "snapshot_message_records", "snapshot_uploads"):
                assert cx.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == size - 1
                assert not cx.execute(f"SELECT 1 FROM {table} WHERE snapshot_id='1'").fetchone()
            cx.execute("ROLLBACK TO removal")
            cx.execute("RELEASE removal")
        return counts

    with db.transaction() as cx:
        upload(cx, 1)
        measure(cx, 1)
        small = measure(cx, 1)
        for index in range(2, 1026):
            upload(cx, index)
        large = measure(cx, 1025)
    assert all(abs(big - prior) <= 3 for prior, big in zip(small, large, strict=True)), (small, large)


def _stage_snapshot(repo, snapshot_id, chats, messages, *, tombstones=()):
    stream = uuid4()
    key = history.StreamKey(snapshots.ACCOUNT_ID, snapshots.INSTALLATION_ID, stream)
    start = snapshots.begin(snapshot_id, stream_id=stream, chats=len(chats), messages=len(messages) + len(tombstones))
    assert repo.begin_snapshot(key, start).status == "accepted"
    for index, (kind, items) in enumerate((("chat", chats), ("message", messages))):
        records = [{"tombstone": False, kind: item} for item in items]
        if kind == "message":
            records.extend({"tombstone": True, "message_id": mid, "chat_id": chat} for mid, chat in tombstones)
        chunk = snapshots.chunk(snapshot_id, index, kind, records, stream_id=stream)
        assert repo.add_snapshot_chunk(key, chunk).status == "accepted"
    return key, snapshots.commit(snapshot_id, 2, stream_id=stream)


@pytest.mark.parametrize("repeat", [False, True], ids=["insert", "update"])
@pytest.mark.parametrize("scope", ["conversation", "sender", "mapped"])
def test_deletion_discards_staged_canonical_identity(tmp_path, monkeypatch, scope, repeat):
    monkeypatch.setattr(history, "utc_now", lambda: NOW)
    db = database(tmp_path / "source.db")
    repo = history.HistoryRepository(db)
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    retention.set_policy(snapshots.ACCOUNT_ID, "finite", finite_horizon_days=365, creator_action_ref="enable")
    original = snapshots.raw_message("shared")
    original["sender_platform_user_id"] = "author"
    snapshots.commit_base_snapshot(repo, messages=[original])

    def remove():
        if scope == "conversation":
            return retention.delete_conversation(snapshots.ACCOUNT_ID, "chat-1")
        return retention.delete_participant(snapshots.ACCOUNT_ID, "author" if scope == "sender" else "fan-chat-1")

    if repeat:
        assert remove() == 1
        retention = CreatorVaultRetention(db, clock=lambda: NOW + timedelta(seconds=1))
        original["sent_at"] = (NOW + timedelta(seconds=1)).isoformat()
        retention.import_message(snapshots.ACCOUNT_ID, action_ref="import", conversation=snapshots.chat(), message=original)

    room = "chat-1" if scope == "sender" else "chat-2"
    upload = uuid4()
    conflict = _stage_snapshot(repo, upload, [snapshots.chat(room)], [snapshots.raw_message("shared", room)])
    # Another stream may use the same snapshot ID.
    other = _stage_snapshot(repo, upload, [snapshots.chat("chat-3")], [snapshots.raw_message("independent", "chat-3")])
    backup = tmp_path / "prior.db"
    backup_canonical_database(db, backup)
    assert remove() == 1 + repeat

    def check():
        with db.read() as cx:
            assert not cx.execute("SELECT 1 FROM account_messages WHERE message_id='shared'").fetchone()
            assert not cx.execute("SELECT 1 FROM snapshot_message_records WHERE message_id='shared'").fetchone()
        assert repo.commit_snapshot(*conflict).status == "rejected"
        assert repo.commit_snapshot(*other).status == "accepted"
        with db.read() as cx:
            assert [r[0] for r in cx.execute("SELECT message_id FROM account_messages")] == ["independent"]

    check()
    restore_canonical_with_deletion_barriers(backup, db.path, overwrite=True)
    check()


@pytest.mark.parametrize("scope", ["chat", "sender"])
def test_staged_only_participant_keeps_unrelated_work(tmp_path, monkeypatch, scope):
    monkeypatch.setattr(history, "utc_now", lambda: NOW)
    db = database(tmp_path / "mixed.db")
    repo = history.HistoryRepository(db)
    snapshots.commit_base_snapshot(repo)
    removed = snapshots.raw_message("affected", "chat-2")
    removed["sender_platform_user_id"] = "author"
    old = dict(snapshots.raw_message("old", "chat-2"), direction="outbound",
               sender_platform_user_id=snapshots.ACCOUNT_ID)
    affected = [removed, old] if scope == "chat" else [removed]
    pending = _stage_snapshot(repo, uuid4(), [snapshots.chat("chat-2"), snapshots.chat("chat-3")],
                              [*affected, snapshots.raw_message("unrelated", "chat-3")])
    participant = "fan-chat-2" if scope == "chat" else "author"
    CreatorVaultRetention(db, clock=lambda: NOW).delete_participant(snapshots.ACCOUNT_ID, participant)
    with db.read() as cx:
        assert [row[0] for row in cx.execute("SELECT message_id FROM snapshot_message_records")] == ["unrelated"]
        assert not cx.execute("SELECT 1 FROM snapshot_chat_records WHERE platform_user_id=?", (participant,)).fetchone()
    assert repo.commit_snapshot(*pending).status == "accepted"
    with db.read() as cx:
        assert {r[0] for r in cx.execute("SELECT message_id FROM account_messages")} == {"message-1", "unrelated"}
        assert not cx.execute("SELECT 1 FROM account_chats WHERE platform_user_id=?", (participant,)).fetchone()
    if scope == "chat":
        later = (NOW + timedelta(seconds=1)).isoformat()
        for seq, change in enumerate((
            dict(type="message.upsert", message=dict(old, message_id="new", sent_at=later)),
            dict(type="chat.upsert", chat=dict(snapshots.chat("chat-2"), updated_at=later)),
            dict(type="message.upsert", message=old),
        ), 1):
            assert repo.commit_delta(pending[0], snapshots.delta(
                seq, change, stream_id=pending[0].agent_stream_id)).status == "accepted"
        with db.read() as cx:
            assert [r[0] for r in cx.execute(
                "SELECT message_id FROM account_messages WHERE chat_id='chat-2'")] == ["new"]


def test_expiry_revision_order_uses_source_instant_and_message_id(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "utc_now", lambda: NOW)
    db = database(tmp_path / "order.db")
    due = NOW - timedelta(days=90)
    tied = due.astimezone(timezone(timedelta(hours=3)))
    messages = [snapshots.raw_message("b", sent_at=due.isoformat()),
                snapshots.raw_message("z", sent_at=(due - timedelta(microseconds=1)).isoformat()),
                snapshots.raw_message("a", sent_at=tied.isoformat())]
    snapshots.commit_base_snapshot(history.HistoryRepository(db), messages=messages)
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    connect = db.connect

    def reversed_scans(**kwargs):
        cx = connect(**kwargs)
        cx.execute("PRAGMA reverse_unordered_selects=ON")
        return cx

    monkeypatch.setattr(db, "connect", reversed_scans)
    assert retention.enforce(snapshots.ACCOUNT_ID) == ["z", "a", "b"]
    assert [(row["deletion_revision"], row["scope_key"]) for row in retention.barriers(snapshots.ACCOUNT_ID)] == [
        (1, "z"), (2, "a"), (3, "b"),
    ]


def test_participant_deletion_seeks_mapped_and_authored_chats(tmp_path):
    db = database(tmp_path / "canonical.sqlite3")
    seed_message(db)
    seed_message(db, message_id="second", chat_id="chat-2", sender_id="participant-2")
    seed_message(db, message_id="third", chat_id="chat-2", deleted=True)
    seed_message(db, message_id="fourth", chat_id="chat-3", sender_id="participant-2")
    plan = []

    with db.read() as connection:
        class PlannedConnection:
            def execute(self, sql, parameters):
                plan.extend(row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + sql, parameters))
                return connection.execute(sql, parameters)

        chats = CreatorVaultRetention._deletion_conversations(
            PlannedConnection(), ACCOUNT, "participant", "participant-1"
        )

    assert sorted(chats) == ["chat-1", "chat-2"]
    for table, column in (("account_chats", "platform_user_id"), ("account_messages", "sender_platform_user_id")):
        accesses = [step for step in plan if table in step]
        assert accesses, plan
        # A search on the account alone still visits its entire history.
        for step in accesses:
            assert "SEARCH" in step and "creator_account_id=?" in step and f"{column}=?" in step, plan


def test_small_deletions_do_not_scan_unrelated_conflicts(tmp_path):
    db = database(tmp_path / "conflicts.db")
    seed_message(db)
    seed_message(db, message_id="other", chat_id="other")
    with db.transaction() as cx:
        def measure():
            ticks = [0, 0]
            for index in range(2):
                cx.execute("SAVEPOINT removal")

                def tick():
                    ticks[index] += 1
                    return 0

                cx.set_progress_handler(tick, 100)
                try:
                    if index == 0:
                        CreatorVaultRetention._expire_messages(
                            cx, ACCOUNT, [("chat-1", "message-1")], NOW.isoformat(), 0)
                    else:
                        history.HistoryRepository._delete_entity(
                            cx, ACCOUNT, "message", "message-1", "chat-1", 1, 2, None, NOW.isoformat())
                finally:
                    cx.set_progress_handler(None, 0)
                assert not cx.execute("SELECT 1 FROM entity_conflicts WHERE entity_id='message-1'").fetchone()
                cx.execute("ROLLBACK TO removal")
                cx.execute("RELEASE removal")
            return ticks

        def mark(message, sequence):
            cx.execute("""INSERT INTO entity_conflicts(
                          creator_account_id,entity_kind,entity_id,existing_hash,incoming_hash,
                          stream_epoch,source_seq,observed_at,reason)
                          VALUES (?,'message',?,'a','b',1,?,?,'conflict')""",
                       (ACCOUNT, message, sequence, NOW.isoformat()))

        mark("message-1", 1)
        measure()
        small = measure()
        for i in range(1024):
            mark("other", i)
        large = measure()
        assert all(abs(a - b) <= 3 for a, b in zip(small, large)), (small, large)


def test_participant_snapshot_work_is_independent_of_unrelated_uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "utc_now", lambda: NOW)

    def cost(extra):
        db = database(tmp_path / f"uploads-{extra}.db")
        repo = history.HistoryRepository(db)
        snapshots.commit_base_snapshot(repo)
        # Keep setup on one connection while using the normal staging writers.
        with db.transaction() as cx, monkeypatch.context() as setup:
            setup.setattr(db, "transaction", lambda: nullcontext(cx))
            for i in range(extra):
                room = f"other-{i}"
                _stage_snapshot(repo, uuid4(), [snapshots.chat(room)], [snapshots.raw_message(room, room)])
            _stage_snapshot(repo, uuid4(), [snapshots.chat("moved")], [snapshots.raw_message("message-1", "moved")])
            _stage_snapshot(repo, uuid4(), [snapshots.chat("chat-1")], [snapshots.raw_message("new")])

        ticks = 0

        def tick():
            nonlocal ticks
            ticks += 1
            return 0

        connect = db.connect

        def measured(**kwargs):
            cx = connect(**kwargs)
            cx.set_progress_handler(tick, 100)
            return cx

        with monkeypatch.context() as meter:
            meter.setattr(db, "connect", measured)
            CreatorVaultRetention(db, clock=lambda: NOW).delete_participant(snapshots.ACCOUNT_ID, "fan-chat-1")
        with db.read() as cx:
            assert cx.execute("SELECT COUNT(*) FROM snapshot_message_records").fetchone()[0] == extra
        return ticks

    small, large = cost(0), cost(256)
    assert 0 < small and abs(large - small) <= 3, (small, large)


def _has_message_marker(db, message_id):
    with db.read() as cx:
        return cx.execute(
            "SELECT 1 FROM entity_tombstones WHERE creator_account_id=? AND entity_kind='message' AND entity_id=?",
            (snapshots.ACCOUNT_ID, message_id),
        ).fetchone() is not None


@pytest.mark.parametrize("kind,hidden", [("chat", True), ("message", True), ("chat", False)])
def test_upgrade_erases_old_hidden_bodies_and_queue_copies(tmp_path, kind, hidden):
    db = _previous_store(tmp_path, 46)
    repo = history.HistoryRepository(db)
    account = snapshots.ACCOUNT_ID
    item = snapshots.raw_message("gone", sent_at=(NOW + timedelta(minutes=1)).isoformat())
    item["text"] = "obsolete words"
    snapshots.commit_base_snapshot(repo, messages=[item])
    pending = _stage_snapshot(repo, uuid4(), [snapshots.chat("other")],
                              [dict(item, chat_id="other"), snapshots.raw_message("safe", "other", sent_at=NOW.isoformat())])
    with db.transaction() as cx:
        # Schema 46 left all three bodies behind after the marker.
        _raw(cx, 1, json.dumps({"change": {"type": "message.upsert", "message": item}}), account=account)
        if hidden:
            cx.execute("UPDATE account_messages SET is_deleted=1")
        cx.execute("INSERT INTO entity_tombstones VALUES (?,?,?,'chat-1',1,1,NULL,?)",
                   (account, kind, "gone" if kind == "message" else "chat-1", NOW.isoformat()))
    assert MigrationRunner(db).run() == [47, 48, 49, 50]
    with db.read() as cx:
        assert not cx.execute("SELECT 1 FROM account_messages").fetchone()
        assert not cx.execute("SELECT 1 FROM archive_membership").fetchone()
        assert not cx.execute("SELECT 1 FROM snapshot_message_records WHERE message_id='gone'").fetchone()
        assert not cx.execute("SELECT 1 FROM raw_ingest_events WHERE instr(event_json,'obsolete words')").fetchone()
        assert cx.execute("SELECT 1 FROM projection_work WHERE work_kind='reseed' AND erase=1").fetchone()
    assert repo.commit_snapshot(*pending).status == "accepted"
    vault = CreatorVaultRetention(db, clock=lambda: NOW + timedelta(hours=1))
    vault.set_policy(account, "finite", creator_action_ref="test", finite_horizon_days=90)
    with pytest.raises(RetentionPolicyError, match="message was deleted"):
        vault.import_message(account, action_ref="retry", message=dict(item, chat_id="other"),
                             conversation=snapshots.chat("other"))
    with db.read() as cx:
        assert [r[0] for r in cx.execute("SELECT message_id FROM account_messages")] == ["safe"]


@pytest.mark.parametrize("source", ["snapshot", "delta", "chat"])
def test_received_deletion_erases_staged_and_restored_messages(tmp_path, source):
    db = database(tmp_path / "source.db")
    repo = history.HistoryRepository(db)
    account = snapshots.ACCOUNT_ID
    vault = CreatorVaultRetention(db, clock=lambda: NOW)
    vault.set_policy(account, "finite", creator_action_ref="test", finite_horizon_days=90)
    key, _ = snapshots.commit_base_snapshot(repo)
    item = dict(snapshots.raw_message("gone"), text="unique fictional phrase")
    event = snapshots.delta(1, dict(type="message.upsert", message=item))
    assert repo.commit_delta(key, event).status == "accepted"
    altered = snapshots.delta(1, dict(type="message.upsert", message=dict(item, text="another phrase")))
    altered = altered.model_copy(update={"event_id": event.event_id})
    assert repo.commit_delta(key, altered).status == "rejected"
    assert repo.commit_delta(key, event).status == "duplicate"
    other = dict(item, chat_id="other")
    staged = _stage_snapshot(repo, uuid4(), [snapshots.chat("other")], [other, snapshots.raw_message("second", "other")])
    backup = tmp_path / "before.db"
    backup_canonical_database(db, backup)
    if source == "snapshot":
        deletion = _stage_snapshot(repo, uuid4(), [snapshots.chat()], [], tombstones=[("gone", "chat-1")])
        assert repo.commit_snapshot(*deletion).status == "accepted"
    else:
        change = (dict(type="chat.delete", chat_id="chat-1") if source == "chat"
                  else dict(type="message.delete", message_id="gone", chat_id="chat-1"))
        marker = snapshots.delta(2, change)
        assert repo.commit_delta(key, marker).status == "accepted"

    def check():
        replay = _stage_snapshot(repo, uuid4(), [snapshots.chat("other")], [other])
        with db.read() as cx:
            assert not cx.execute("SELECT 1 FROM account_messages WHERE message_id='gone'").fetchone()
            assert not cx.execute("SELECT 1 FROM archive_membership WHERE message_id='gone'").fetchone()
            assert not cx.execute("SELECT 1 FROM snapshot_message_records WHERE message_id='gone'").fetchone()
            assert not cx.execute("SELECT 1 FROM raw_ingest_events WHERE instr(event_json,?)", (item["text"],)).fetchone()
        assert repo.commit_snapshot(*staged).status == "accepted"
        assert repo.commit_snapshot(*replay).status == "accepted"
        retry = snapshots.delta(repo.checkpoint(key) + 1, dict(type="message.upsert", message=other))
        assert repo.commit_delta(key, retry).status == "accepted"
        assert repo.commit_delta(key, retry).status == "duplicate"
        with pytest.raises(RetentionPolicyError, match="message was deleted"):
            vault.import_message(account, action_ref="retry", message=other, conversation=snapshots.chat("other"))
        with db.read() as cx:
            expected = {"second"} if source == "chat" else {"second", "message-1"}
            assert {r[0] for r in cx.execute("SELECT message_id FROM account_messages")} == expected

    check()
    restore_canonical_with_deletion_barriers(backup, db.path)
    check()


def test_new_import_does_not_readmit_ordinary_messages_in_a_deleted_chat(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "utc_now", lambda: NOW)
    db = database(tmp_path / "source.db")
    repo = history.HistoryRepository(db)
    account = snapshots.ACCOUNT_ID
    active = snapshots.raw_message("message-1", sent_at=NOW.isoformat())
    key, _ = snapshots.commit_base_snapshot(repo, messages=[active])
    marker = snapshots.delta(1, dict(type="chat.delete", chat_id="other"))
    assert repo.commit_delta(key, marker).status == "accepted"
    vault = CreatorVaultRetention(db, clock=lambda: NOW + timedelta(hours=1))
    vault.set_policy(account, "finite", creator_action_ref="test", finite_horizon_days=90)
    new = snapshots.raw_message("later", "other", sent_at=(NOW + timedelta(minutes=1)).isoformat())
    vault.import_message(account, action_ref="new", message=new, conversation=snapshots.chat("other"))
    old = snapshots.raw_message("old", "other")
    replay = snapshots.delta(2, dict(type="message.upsert", message=old))
    assert repo.commit_delta(key, replay).status == "accepted"
    assert repo.commit_delta(key, replay).status == "duplicate"
    with db.read() as cx:
        assert {r[0] for r in cx.execute("SELECT message_id FROM account_messages")} == {"later", "message-1"}


def test_import_must_clear_both_clocks_before_and_after_restore(tmp_path):
    from app.persistence.deletion_scope import covered

    migration = Path(__file__).parents[1] / "app/persistence/sql/0047_erase_deleted_messages.sql"
    assert covered("m", message=True) in migration.read_text("utf-8")
    db = _previous_store(tmp_path, 46)
    seed_message(db)
    vault = CreatorVaultRetention(db, clock=lambda: NOW)
    vault.set_policy(ACCOUNT, "finite", creator_action_ref="test", finite_horizon_days=90)
    vault.delete_conversation(ACCOUNT, "chat-1")
    later = NOW + timedelta(seconds=1)
    # An older copy admitted an import at the deletion instant.
    assert seed_message(db, origin="creator_import", sent_at=later) == 1
    assert MigrationRunner(db).run() == [47, 48, 49, 50]
    assert get_message(db) is None
    fresh = snapshots.raw_message("fresh", sent_at=later.isoformat())
    with pytest.raises(RetentionPolicyError, match="message was deleted"):
        vault.import_message(ACCOUNT, action_ref="too-early", message=fresh, conversation=snapshots.chat())
    vault = CreatorVaultRetention(db, clock=lambda: later)
    with pytest.raises(RetentionPolicyError, match="message was deleted"):
        vault.import_message(ACCOUNT, action_ref="too-old", message=dict(fresh, sent_at=NOW.isoformat()),
                             conversation=snapshots.chat())
    vault.import_message(ACCOUNT, action_ref="fresh", message=fresh, conversation=snapshots.chat())
    assert get_message(db, "fresh") is not None
    seed_message(db, chat_id="different", message_id="other")
    backup = tmp_path / "before.db"
    backup_canonical_database(db, backup)
    vault.delete_message(ACCOUNT, "other")
    restore_canonical_with_deletion_barriers(backup, db.path)
    assert get_message(db, "fresh") is not None
    assert get_message(db, "other") is None


@pytest.mark.parametrize("upgrade", [False, True], ids=["insert", "update"])
def test_staged_participant_preserves_message_tombstone(tmp_path, monkeypatch, upgrade):
    from app.analytics.canonical_source import HistoryAnalyticsSource
    from app.analytics.evidence_contracts import EvidenceLocation
    from app.analytics.query_execution import QuestionBudget, QuestionLimits

    monkeypatch.setattr(history, "utc_now", lambda: NOW)
    db = _previous_store(tmp_path) if upgrade else database(tmp_path / "source.db")
    repo = history.HistoryRepository(db)
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    stub = {"chat_id": "chat-1", "record_kind": "placeholder", "platform_user_id": None,
            "display_name": None, "updated_at": None}
    outbound = snapshots.raw_message("prior", sent_at=NOW.isoformat()) | {
        "direction": "outbound", "sender_platform_user_id": "author",
    }
    snapshots.commit_base_snapshot(repo, chats=[stub], messages=[outbound])

    def readable():
        location = EvidenceLocation(conversation_id="chat-1", message_id="prior")
        return HistoryAnalyticsSource(repo).read_evidence_message(
            snapshots.ACCOUNT_ID, location, QuestionBudget(QuestionLimits()), now=NOW
        ) is not None

    assert readable()
    pending = _stage_snapshot(
        repo, uuid4(), [snapshots.chat(), snapshots.chat("other")], [snapshots.raw_message("safe", "other")],
        tombstones=[("prior", "chat-1")],
    )
    if upgrade:
        # A pending upload can predate both the first barrier and the migration.
        assert retention.delete_participant(snapshots.ACCOUNT_ID, "fan-chat-1") == 1
        assert MigrationRunner(db).run() == list(range(32, 51))
    backup = tmp_path / "pending.db"
    backup_canonical_database(db, backup)
    assert retention.delete_participant(snapshots.ACCOUNT_ID, "fan-chat-1") == 1 + upgrade

    def check_commit():
        assert repo.commit_snapshot(*pending).status == "accepted"
        with db.read() as cx:
            assert dict(cx.execute("SELECT message_id,is_deleted FROM account_messages")) == {"safe": 0}
        assert _has_message_marker(db, "prior")
        assert not readable()

    check_commit()
    restore_canonical_with_deletion_barriers(backup, db.path, overwrite=True)
    check_commit()


@pytest.mark.parametrize("scope", ["conversation", "participant"])
def test_marker_only_chat_keeps_upload_and_blocks_replay(tmp_path, monkeypatch, scope):
    monkeypatch.setattr(history, "utc_now", lambda: NOW)
    db = database(tmp_path / "source.db")
    repo = history.HistoryRepository(db)
    retention = CreatorVaultRetention(db, clock=lambda: NOW)
    snapshots.commit_base_snapshot(repo, chats=[snapshots.chat(), snapshots.chat("kept")],
                                   messages=[snapshots.raw_message("prior", "kept")])
    pending = _stage_snapshot(
        repo, uuid4(), [snapshots.chat("other")], [snapshots.raw_message("safe", "other")],
        tombstones=[("unseen", "chat-1")],
    )
    assert not _has_message_marker(db, "unseen")
    if scope == "conversation":
        retention.delete_conversation(snapshots.ACCOUNT_ID, "chat-1")
    else:
        retention.delete_participant(snapshots.ACCOUNT_ID, "fan-chat-1")

    assert repo.commit_snapshot(*pending).status == "accepted"
    assert _has_message_marker(db, "unseen")
    replay = _stage_snapshot(repo, uuid4(), [snapshots.chat("kept")], [snapshots.raw_message("unseen", "kept")])
    assert repo.commit_snapshot(*replay).status == "accepted"
    with db.read() as cx:
        live = {row[0] for row in cx.execute("SELECT message_id FROM account_messages WHERE is_deleted=0")}
    assert live == {"prior", "safe"}


@pytest.mark.parametrize("days", [90, 365, None])
@pytest.mark.parametrize("sweep_first", [False, True])
def test_shared_archive_extends_only_unexpired_messages(tmp_path, monkeypatch, days, sweep_first):
    from app.persistence.archive_export import CreatorVaultExporter
    from app.persistence.retention import account_retention

    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "open")
    path = tmp_path / "deadline.db"
    db = database(path)
    now = datetime(2024, 2, 29, 11, 0, tzinfo=timezone.utc)
    retention = CreatorVaultRetention(db, clock=lambda: now)
    before = retention.set_policy(ACCOUNT, "finite", finite_horizon_days=90, creator_action_ref="first")
    assert before.shared and before.analysis_days == 90
    cut = now - timedelta(days=90)
    with pytest.raises(RetentionPolicyError, match="outside the archive period"):
        retention.import_message(ACCOUNT, action_ref="expired", conversation=snapshots.chat(),
                                 message=snapshots.raw_message("too-old", sent_at=cut.isoformat()))
    assert get_message(db, "too-old") is None
    for offset in (-1, 0, 1):
        assert seed_message(db, message_id=str(offset), sent_at=cut + timedelta(microseconds=offset))
    if sweep_first:
        assert set(retention.enforce(ACCOUNT)) == {"-1", "0"}
    after = retention.set_policy(ACCOUNT, "finite" if days else "indefinite_until_delete",
                                 finite_horizon_days=days, expected_revision=before.revision,
                                 creator_action_ref="change")
    assert after.shared and after.analysis_days == days
    with db.read() as c:
        assert after == account_retention(c, ACCOUNT)
    assert after.analysis_cutoff(now) == (now - timedelta(days=days) if days else None)
    if days == 365:
        assert after.analysis_due(now) == datetime(2025, 2, 28, 11, 0, tzinfo=timezone.utc)
    assert after.analysis_due(now) == (now + timedelta(days=days) if days else None)
    assert retention.oldest_message_at(ACCOUNT) == cut + timedelta(microseconds=1)
    assert get_message(db, "0") is None
    assert {row["scope_key"] for row in retention.barriers(ACCOUNT)} == {"-1", "0"}
    assert not seed_message(db, message_id="0", sent_at=cut)
    expired = snapshots.raw_message("0", sent_at=cut.isoformat())
    with pytest.raises(RetentionPolicyError, match="message was deleted"):
        retention.import_message(ACCOUNT, action_ref="late", message=expired, conversation=snapshots.chat("other"))
    if days is None:
        # A first delivery after the new choice is different from a replay of a removed ID.
        assert seed_message(db, message_id="older", sent_at=now - timedelta(days=1200))
    reopened = CanonicalSQLite(path)
    expected = {"1", "older"} if days is None else {"1"}
    export = CreatorVaultExporter(reopened, clock=lambda: now).build(ACCOUNT)
    assert {item["message_id"] for item in export.messages} == expected
    assert {item["vault_policy_revision"] for item in export.messages} == {after.revision}
    assert get_message(reopened, "0") is None
    with pytest.raises(RetentionPolicyError, match="archive_policy_changed"):
        retention.set_policy(ACCOUNT, "disabled", expected_revision=before.revision, creator_action_ref="stale")
    assert retention.policy(ACCOUNT) == after


@pytest.mark.parametrize("old_days", [7, 30, 365])
def test_previous_choice_requires_an_explicit_shared_period(tmp_path, monkeypatch, old_days):
    from app.persistence.retention import account_retention
    db = _previous_store(tmp_path, 47)
    vault = CreatorVaultRetention(db, clock=lambda: NOW)
    old = vault.set_policy(ACCOUNT, "finite", finite_horizon_days=old_days, creator_action_ref="previous")
    assert seed_message(db, sent_at=NOW - timedelta(days=old_days // 2))
    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "open")
    assert MigrationRunner(db).run() == [48, 49, 50]
    with db.read() as c:
        policy = account_retention(c, ACCOUNT)
        assert policy == old and policy.finite_horizon_days == old_days
        assert not policy.shared and policy.analysis_days == 90
    assert vault.enforce(ACCOUNT) == []
    changed = vault.set_policy(ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="confirmed")
    assert changed.shared and changed.analysis_days == 365
    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "closed")
    with db.read() as c:
        assert account_retention(c, ACCOUNT).analysis_days == 90
    assert get_message(db) is not None


def test_analysis_only_removal_survives_restore_without_deleting_text(tmp_path, monkeypatch):
    from app.analytics.source_tokens import publication_cut
    from app.persistence.retention import analysis_allowed_sql, analysis_excluded

    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "open")
    path = tmp_path / "canonical.db"
    db = database(path)
    now = datetime.now(timezone.utc)
    assert seed_message(db, sent_at=now)
    assert seed_message(db, message_id="kept", sent_at=now)
    vault = CreatorVaultRetention(db, clock=lambda: now)
    vault.set_policy(ACCOUNT, "finite", finite_horizon_days=90, creator_action_ref="first")
    backup = tmp_path / "before.backup"
    backup_canonical_database(db, backup)
    with db.read() as c:
        before = publication_cut(c, ACCOUNT)
    db.track_deletion_fences(frozenset())
    vault.exclude_analysis(ACCOUNT, "message-1")
    assert db.deletion_count(ACCOUNT) == 1
    with db.read() as c:
        after = publication_cut(c, ACCOUNT)
        assert before is not None and after is not None
        assert after[:8] != before[:8] and after[8] > before[8]
        assert not analysis_excluded(c, "other-account", "message-1")
    vault.exclude_analysis(ACCOUNT, "message-1")
    with db.read() as c:
        assert publication_cut(c, ACCOUNT) == after
    current = vault.set_policy(ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="second")
    restore_canonical_with_deletion_barriers(backup, path, overwrite=True)
    reopened = CanonicalSQLite(path)
    assert CreatorVaultRetention(reopened).policy(ACCOUNT) == current
    assert get_message(reopened) is not None
    with reopened.read() as c:
        assert analysis_excluded(c, ACCOUNT, "message-1")
        assert [x[0] for x in c.execute(
            f"SELECT message_id FROM account_messages m WHERE {analysis_allowed_sql(c)}"
        )] == ["kept"]


@pytest.mark.parametrize("days", [30, 90])
def test_shortening_then_extending_across_interrupted_cleanup(tmp_path, monkeypatch, days):
    from itertools import count
    from app.analytics.canonical_source import read_transaction_evidence
    from app.analytics.evidence_contracts import EvidenceLocation
    from app.analytics.query_execution import QuestionBudget, QuestionLimits
    from app.persistence import retention
    from app.persistence.archive_export import CreatorVaultExporter

    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "open")
    # Limit each writer turn to a single pair, even on a fast test machine.
    monkeypatch.setattr(retention, "EXPIRY_GROUP_SIZE", 2)
    monkeypatch.setattr(retention, "monotonic", count().__next__)
    path = tmp_path / "policy.db"
    db = database(path)
    legacy_account(db)
    vault = CreatorVaultRetention(db, clock=lambda: NOW)
    vault.set_policy(ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="start")
    for age in (365, days):
        for suffix, micros in (("before", -1), ("at1", 0), ("at2", 0), ("after", 1)):
            assert seed_message(db, message_id=f"{age}-{suffix}",
                                sent_at=NOW - timedelta(days=age) + timedelta(microseconds=micros))
    changed = vault.set_policy(ACCOUNT, "disabled" if days == 30 else "finite",
                               finite_horizon_days=None if days == 30 else days, creator_action_ref="short",
                               sweep_seconds=0.5)
    assert changed.analysis_days == 90
    assert changed.analysis_cutoff(NOW) == NOW - timedelta(days=days)
    assert changed.analysis_due(NOW - timedelta(days=days)) == NOW
    assert len(vault.barriers(ACCOUNT)) == 2
    # The first batch cannot have reached this source. An open quote must
    # already be unavailable while a newer message in the same chat survives.
    waiting = EvidenceLocation(conversation_id="chat-1", message_id=f"{days}-at2")
    assert get_message(db, waiting.message_id) is not None
    with db.read() as c:
        assert read_transaction_evidence(c, ACCOUNT, waiting, QuestionBudget(QuestionLimits()), now=NOW) is None
    assert vault.oldest_message_at(ACCOUNT) == NOW - timedelta(days=days) + timedelta(microseconds=1)
    expected = {f"{days}-after"}
    export = CreatorVaultExporter(db, clock=lambda: NOW).build(ACCOUNT)
    assert {row["message_id"] for row in export.messages} == (expected if days == 90 else set())
    attempt = dict(creator_action_ref="extend", expected_revision=changed.revision, sweep_seconds=0.5)
    assert vault.set_policy(ACCOUNT, "indefinite_until_delete", **attempt) is None
    assert len(vault.barriers(ACCOUNT)) == 4

    reopened = CanonicalSQLite(path)
    vault = CreatorVaultRetention(reopened, clock=lambda: NOW)
    assert vault.policy(ACCOUNT) == changed
    assert vault.set_policy(ACCOUNT, "indefinite_until_delete", **attempt) is None
    assert vault.set_policy(ACCOUNT, "indefinite_until_delete", **attempt).analysis_days is None
    assert len(vault.barriers(ACCOUNT)) == 7
    export = CreatorVaultExporter(reopened, clock=lambda: NOW).build(ACCOUNT)
    assert {row["message_id"] for row in export.messages} == expected
    assert not seed_message(reopened, message_id=f"{days}-at2", sent_at=NOW - timedelta(days=days))


@pytest.mark.parametrize("operation", ["backup", "restore", "migration"])
@pytest.mark.parametrize("short_days", [30, 90])
def test_archive_recovery_finishes_partial_shortening(tmp_path, monkeypatch, operation, short_days):
    from contextlib import closing
    from app.persistence import retention
    from app.persistence.backup import _backup_key, verify_backup
    from app.persistence.database import open_encrypted_sqlite
    from app.persistence.retention_restore import restore_migration_backup_with_deletion_barriers

    now = datetime.now(timezone.utc)
    monkeypatch.setattr(retention, "EXPIRY_GROUP_SIZE", 1)
    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "open")
    path = tmp_path / "live.db"
    db = _previous_store(tmp_path, 47) if operation == "migration" else database(path)
    if operation != "migration" and short_days == 30:
        legacy_account(db)
    vault = CreatorVaultRetention(db, clock=lambda: now)
    vault.set_policy(ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="start")
    cutoff = now - timedelta(days=short_days)
    for name, sent in (("first", cutoff - timedelta(days=5)), ("due", cutoff), ("kept", now)):
        assert seed_message(db, message_id=name, sent_at=sent)

    backup = tmp_path / "copy.backup"
    if operation == "migration":
        runner = MigrationRunner(db)
        runner.run()
        assert runner.last_backup_path
        assert get_message(db, "due") is not None
    elif operation == "restore":
        backup_canonical_database(db, backup)

    # This delivery is absent from both earlier copies. Expiry must still prevent its return.
    assert seed_message(db, message_id="late", sent_at=cutoff)
    vault.set_policy(ACCOUNT, "disabled" if short_days == 30 else "finite",
                     finite_horizon_days=None if short_days == 30 else short_days,
                     creator_action_ref="short", sweep_seconds=0)
    assert len(vault.barriers(ACCOUNT)) == 1 and get_message(db, "due") is not None

    if operation == "backup":
        manifest = backup_canonical_database(db, backup)
        assert verify_backup(backup, expected_store="canonical") == manifest
        with closing(open_encrypted_sqlite(backup, _backup_key(backup, "canonical"), read_only=True)) as copy:
            assert [row[0] for row in copy.execute("SELECT message_id FROM account_messages")] == ["kept"]
            assert {row[0] for row in copy.execute("SELECT scope_key FROM deletion_barriers")} == {"first", "due", "late"}
    elif operation == "migration":
        restore_migration_backup_with_deletion_barriers(db, runner.last_backup_path)
    else:
        restore_canonical_with_deletion_barriers(backup, db.path)
    reopened = CanonicalSQLite(db.path)
    vault = CreatorVaultRetention(reopened)
    assert vault.policy(ACCOUNT).working_days == (30 if operation == "migration" else short_days)
    assert {row["scope_key"] for row in vault.barriers(ACCOUNT)} == {"first", "due", "late"}
    assert get_message(reopened, "due") is None and get_message(reopened, "kept") is not None
    vault.set_policy(ACCOUNT, "indefinite_until_delete", creator_action_ref="long")
    assert not seed_message(reopened, message_id="late", sent_at=cutoff)


def test_archive_backup_honors_legacy_scope_and_refuses_a_stale_pinned_copy(tmp_path, monkeypatch):
    from app.persistence.backup import (
        SQLiteBackupError, _canonical_high_water, _pinned_read_snapshot, create_online_backup, verify_backup,
    )

    db = database(tmp_path / "live.db")
    now = datetime.now(timezone.utc)
    vault = CreatorVaultRetention(db, clock=lambda: now)
    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "closed")
    vault.set_policy(ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="old")
    old = now - timedelta(days=180)
    assert seed_message(db, sent_at=old)
    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "open")
    before = tmp_path / "before.backup"
    legacy = backup_canonical_database(db, before)
    assert get_message(db) is not None
    assert not vault.policy(ACCOUNT).shared

    vault.set_policy(ACCOUNT, "finite", finite_horizon_days=90, creator_action_ref="short")
    assert seed_message(db, message_id="late", sent_at=old)
    with _pinned_read_snapshot(db) as pinned:
        with pytest.raises(SQLiteBackupError, match="archive_cleanup_pending"):
            create_online_backup(db, before, store_name="canonical", high_water_reader=_canonical_high_water,
                                 overwrite=True, _pinned_source=pinned)
    assert verify_backup(before, expected_store="canonical") == legacy
    assert get_message(db, "late") is not None
