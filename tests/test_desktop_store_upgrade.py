"""A desktop update leaves each retained store as that store's own runner would."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sys

import pytest

from app.analytics.database import ProjectionsDatabase
from app.core import packaged_extension_identity
from app.core.first_run import VerifiedGrantBindings, initialize_production_configuration
from app.core.startup_maintenance import StartupRefused, admit_retained_schemas, inspect_retained_state
from app.core.trusted_extensions import STORE_EXTENSIONS
from app.persistence import upgrade_lifecycle as upgrade
from app.persistence.auth import SQLiteAuthenticationStore
from app.persistence.contributions import ContributionRepository
from app.persistence.database import AuthSQLite, CanonicalSQLite, ProjectionsSQLite, open_encrypted_sqlite
from app.persistence.migrations import MigrationRunner
from app.persistence.private_files import apply_private_file_security
from app.security.companion_session_authority import CompanionSessionAuthority
from app.security.extension_storage import extension_storage_key
from app.security.local_data_key import database_key
from test_companion_pairing_proof import contract, grant_references
from test_companion_pairing_service import _awaiting, local
from tests.message_analysis_fixture import World, check_equal
from tests.retired_graph_fixture import seed_legacy_summary
from tests.test_startup_maintenance import _owner, _retained_stores
from tests.test_text_analysis_enrollment import apply, authority_basis, command, contribution_data, enrolled, execution

pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]
STORES = {store.filename: store for store in _retained_stores()}
ANALYTICS = STORES["analytics-projections.sqlite3"]
CANONICAL = STORES["canonical.sqlite3"]
CLASSES = {"auth": AuthSQLite, "canonical": CanonicalSQLite, "projection": ProjectionsSQLite,
           "analytics-projection": ProjectionsSQLite}
# Migrations draw these values at random.
RANDOM = {"store_id", "restore_incarnation", "membership_nonce"}


def catalog(store, version, tmp_path):
    directory = tmp_path / f"{store.key_scope}-{version}"
    if not directory.exists():
        directory.mkdir()
        for path in sorted(store.catalog.glob("*.sql"))[:version]:
            shutil.copyfile(path, directory / path.name)
    return directory


def seed(root, store, version, tmp_path):
    """Create a store the way an installation at this version left it."""
    database = CLASSES[store.key_scope](root / store.filename, key_scope=store.key_scope)
    if version:
        MigrationRunner(database, migrations_dir=catalog(store, version, tmp_path)).run()
    else:
        with database.fresh(create=True) as connection:
            MigrationRunner._ensure_ledger(connection)


def install(root, **files):
    """Configure a root that holds copies of closed stores."""
    root.mkdir(exist_ok=True)
    for name, source in files.items():
        assert not source.with_name(source.name + "-wal").exists()
        target = root / (name.replace("_", "-") + ".sqlite3")
        shutil.copyfile(source, target)
        apply_private_file_security(target)
    if not (root / "auth.sqlite3").exists():
        _owner(STORES["auth.sqlite3"])(root / "auth.sqlite3")
    initialize_production_configuration(bindings=VerifiedGrantBindings("synthetic-installation", "creator"),
                                        extension_id="a" * 32, data_directory=root)
    return root


def admit(root, **options):
    state = inspect_retained_state(root)
    assert state.mode == "configured"
    admit_retained_schemas(state, **options)


@contextmanager
def opened(root, store):
    path = root / store.filename
    key = database_key(path, store.key_scope, create_if_missing=False)
    with closing(open_encrypted_sqlite(path, key, read_only=True, canonical=store.key_scope == "canonical",
                                       immutable=not path.with_name(path.name + "-wal").exists())) as connection:
        yield connection


def version(root, store):
    with opened(root, store) as connection:
        return connection.execute("PRAGMA user_version").fetchone()[0]


def contents(root, store, ignored=()):
    """The whole schema and every row, without the time a migration ran."""
    with opened(root, store) as connection:
        schema = [tuple(row) for row in connection.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name")]
        rows = {}
        for kind, name, *_ in schema:
            if kind == "table":
                cursor = connection.execute(f'SELECT * FROM "{name}"')
                names = [column[0] for column in cursor.description]
                rows[name] = sorted(([(column, value) for column, value in zip(names, row)
                                      if column not in ignored and (name, column) != ("schema_migrations", "applied_at")]
                                     for row in cursor), key=repr)
        return schema, rows


@pytest.mark.parametrize("oldest", [0, 1])
def test_oldest_stores_reach_the_newest_schema_of_their_owners(tmp_path, monkeypatch, oldest):
    desktop, owned = tmp_path / "desktop", tmp_path / "owned"
    for root in (desktop, owned):
        for store in STORES.values():
            seed(root, store, oldest, tmp_path)
    install(desktop)
    used, process = {}, MigrationRunner._process_migrations

    def observe(runner, *args, **options):
        # The connection's functions and triggers follow the store name.
        used.setdefault(runner.database.path, set()).add((type(runner), runner.database.store_name))
        return process(runner, *args, **options)

    monkeypatch.setattr(MigrationRunner, "_process_migrations", observe)
    admit(desktop)
    for store in STORES.values():
        _owner(store)(owned / store.filename)
        if oldest == 0 and store.key_scope in ("projection", "analytics-projection"):
            # A new one of these is left to its opener.
            assert version(desktop, store) == 0
            _owner(store)(desktop / store.filename)
        # An empty store cannot show a step that only existing rows need, so compare the runners too.
        assert used[desktop / store.filename] == used[owned / store.filename]
        assert version(desktop, store) == len(list(store.catalog.glob("*.sql")))
        assert contents(desktop, store, RANDOM) == contents(owned, store, RANDOM)


def test_a_pairing_keeps_its_extension_and_storage_key(local, tmp_path, monkeypatch):
    """A pairing without a recorded extension is the first one's, the only one the app then accepted."""
    auth, first = STORES["auth.sqlite3"], next(iter(STORE_EXTENSIONS))
    monkeypatch.setattr(packaged_extension_identity, "EXTENSION_ID", first)
    identifier, view = _awaiting(local, first)
    local.service.confirm(local.policy, view["pairing_id"], view["version"])
    path = local.store.database.path
    owner = dict(extension_id=first, creator_account_id=local.account)
    key = extension_storage_key(path, **owner)
    with local.store.database.transaction() as db:
        for table in ("companion_pairing_windows", "agent_pairings"):
            db.execute(f"DROP TRIGGER {table}_extension_guard")
            db.execute(f"ALTER TABLE {table} DROP COLUMN extension_id")
        db.execute("DELETE FROM schema_migrations WHERE version=63")
        db.execute("PRAGMA user_version=62")
    prior = tmp_path / "prior"
    seed(prior, auth, 62, tmp_path)
    assert contents(tmp_path, auth)[0] == contents(prior, auth)[0]
    admit(install(tmp_path))
    assert version(tmp_path, auth) == 63
    authority = CompanionSessionAuthority(SQLiteAuthenticationStore(path, clock=lambda: local.clock.now))
    snapshot = authority.prepare(identifier)
    assert authority.authorize(snapshot) and snapshot.pin.extension_id == first
    if extension_storage_key(path, **owner) != key:
        pytest.fail("the update changed the storage key", pytrace=False)


def test_saved_choice_is_adopted_before_its_migration(enrolled, tmp_path, monkeypatch):
    from app.analytics.nlp_findings_store import digest
    from app.analytics.opaque_refs import account_ref

    x = enrolled
    current = apply(x, command(x)).current
    profile = x.profile.identity_digest()
    with x.repo.database.transaction() as db:
        # Before the report migration the choice was only in the analytics store.
        db.execute("DELETE FROM findings_selections")
        store = db.execute("SELECT store_id FROM knowledge_store_identity").fetchone()[0]
    prior = tmp_path / "prior"
    seed(prior, ANALYTICS, 37, tmp_path)
    ref = account_ref(current.creator_account_id)
    with ProjectionsSQLite(prior / ANALYTICS.filename, key_scope=ANALYTICS.key_scope).transaction() as db:
        db.execute("INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode) VALUES(?,?,1,?)",
                   (ref, x.profile.model_dump_json(), current.state))
        db.execute("INSERT INTO nlp_enrollment_reconciliation VALUES(?,?,?,?,?,?)",
                   (ref, store, current.enrollment_id, current.mode_version, profile,
                    digest({"current": current.model_dump(), "profile": profile})))
    files = dict(auth=x.auth.database.path, canonical=x.repo.database.path,
                 analytics_projections=prior / ANALYTICS.filename)
    desktop, owned = install(tmp_path / "desktop", **files), install(tmp_path / "owned", **files)
    # Stop at this migration, so that a later one cannot hide what it left out.
    reports = catalog(ANALYTICS, 38, tmp_path)
    maintain = upgrade.maintain_existing_stores
    monkeypatch.setattr(upgrade, "maintain_existing_stores", lambda root, stores, **options: maintain(root, tuple(
        replace(store, catalog=reports) if store.filename == ANALYTICS.filename else store for store in stores), **options))
    before, cancelled, migrate = contents(desktop, ANALYTICS), [], MigrationRunner._apply

    def cancel(connection, migration):
        cancelled.append(migration.name)
        migrate(connection, migration)

    with monkeypatch.context() as patch:
        patch.setattr(MigrationRunner, "_apply", staticmethod(cancel))
        with pytest.raises(StartupRefused, match="startup_cancelled"):
            admit(desktop, should_cancel=lambda: bool(cancelled))
    assert cancelled == ["findings_reports"] and contents(desktop, ANALYTICS) == before
    # The history store already holds the choice. Writing it again would raise its version.
    adopted = contents(desktop, CANONICAL)
    with opened(desktop, CANONICAL) as db:
        assert [tuple(row) for row in db.execute("SELECT state,enrollment_id,profile_sha256 FROM findings_selections")] == [
            ("selected", current.enrollment_id, profile)]
    admit(desktop)
    assert contents(desktop, CANONICAL) == adopted
    ProjectionsDatabase(owned / ANALYTICS.filename, migrations_dir=reports,
                        contributions=ContributionRepository(CanonicalSQLite(owned / CANONICAL.filename)))
    for store in (CANONICAL, ANALYTICS):
        assert contents(desktop, store) == contents(owned, store)


def test_summary_buckets_are_computed_for_existing_metrics(tmp_path, monkeypatch):
    from app.analytics import summary_buckets

    source = tmp_path / "source"
    source.mkdir()
    seed_legacy_summary(source / ANALYTICS.filename, version=46)
    files = dict(analytics_projections=source / ANALYTICS.filename)
    desktop, owned = install(tmp_path / "desktop", **files), install(tmp_path / "owned", **files)
    backfill, buckets = summary_buckets.backfill, []

    def observe(*args):
        raw = backfill(*args)
        buckets.append(json.loads(raw))
        return raw

    with monkeypatch.context() as patch:
        patch.setattr(summary_buckets, "backfill", observe)
        admit(desktop)
    assert len(buckets) == 1 and buckets[0]
    ProjectionsDatabase(owned / ANALYTICS.filename)
    with opened(desktop, ANALYTICS) as db:
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='analysis_metrics'").fetchone()
    assert contents(desktop, ANALYTICS) == contents(owned, ANALYTICS)


def test_messages_keep_their_row_numbers_and_get_their_analysis(tmp_path):
    root = tmp_path / "desktop"
    root.mkdir()
    world = World(root, catalogs=(catalog(CANONICAL, 39, tmp_path), catalog(ANALYTICS, 52, tmp_path)))
    world.fill(world.accounts[0], 40, 4)
    for _ in range(5):
        world.retention.delete_message("first", world.pick(world.accounts[0])["message_id"])
    install(root)

    def numbers():
        with opened(root, CANONICAL) as db:
            return db.execute("SELECT rowid,message_id FROM account_messages ORDER BY 1").fetchall()
    before = numbers()
    assert len(before) < before[-1][0]
    admit(root)
    assert (version(root, CANONICAL), version(root, ANALYTICS)) == (50, 55) and numbers() == before
    world.catalogs = None, None
    world.open(root)
    assert world.retention.policy("first").working_days == 30
    world.working_days = 30
    world.follow()
    check_equal(world)


@pytest.mark.parametrize("ignored", ["set", "restored"])
def test_validation_cache_failure_is_a_refused_start(tmp_path, monkeypatch, ignored):
    from app.analytics.database import STARTUP_VALIDATION_CACHE_KIB
    from app.persistence.database import _TrackedConnection

    desktop = tmp_path / "desktop"
    desktop.mkdir()
    _owner(CANONICAL)(desktop / CANONICAL.filename)
    seed(desktop, ANALYTICS, 46, tmp_path)
    install(desktop)
    skipped, execute = [], _TrackedConnection.execute

    def skip(connection, sql, *args, **options):
        # SQLite keeps the former size without reporting an error.
        if sql.startswith("PRAGMA cache_size=") and sql.endswith(f"-{STARTUP_VALIDATION_CACHE_KIB}") == (ignored == "set"):
            skipped.append(connection._tracked_path)
            sql = "PRAGMA cache_size"
        return execute(connection, sql, *args, **options)

    monkeypatch.setattr(_TrackedConnection, "execute", skip)
    with pytest.raises(StartupRefused, match="retained_schema_incompatible"):
        admit(desktop)
    assert skipped == [desktop / ANALYTICS.filename]


def test_an_update_drops_the_list_of_replayed_work_and_keeps_the_inbox(tmp_path):
    from datetime import datetime, timezone

    from app.persistence.factory import open_bridge_repositories, open_canonical_history
    from tests import test_projection_v2 as inbox

    def message(number):
        return dict(inbox.raw_message(f"message-{number}"), sent_at=datetime.now(timezone.utc).isoformat())

    root, store = tmp_path / "desktop", STORES["projections.sqlite3"]
    root.mkdir()
    seed(root, store, 5, tmp_path)
    earlier = ProjectionsSQLite(root / store.filename, key_scope=store.key_scope)
    repositories = open_bridge_repositories(open_canonical_history(root / CANONICAL.filename), earlier.path, verified_database=earlier)
    key = inbox.commit_seed(repositories, messages=[message(1)])
    repositories.projection.catch_up(inbox.ACCOUNT)
    with earlier.transaction() as db:
        db.executemany("INSERT INTO projection_work_applied VALUES (?,?,?,?)",
                       ((inbox.ACCOUNT, slot, number, "2026-07-19T10:00:00Z") for slot in (0, 1) for number in range(1, 1000)))
        db.executemany("""INSERT INTO projection_change_log(creator_account_id,projection_slot,read_revision,generation_id,
                                  projected_revision,change_kind,touched_conversations_json,committed_at)
                              SELECT creator_account_id,projection_slot,?,generation_id||?,projected_revision,change_kind,
                                     touched_conversations_json,committed_at FROM projection_change_log LIMIT 1""",
                       ((number, number) for number in range(1000, 2000)))
    install(root)
    admit(root)
    assert version(root, store) == 6
    with opened(root, store) as db:
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE tbl_name='projection_work_applied'").fetchone()
        assert db.execute("SELECT count(*) FROM projection_change_log").fetchone()[0] == 0
    updated = open_bridge_repositories(open_canonical_history(root / CANONICAL.filename), root / store.filename)
    assert updated.projection.catch_up(inbox.ACCOUNT) is None
    for sequence in (1, 2, 3):
        items, _, _ = updated.projection.message_rows(inbox.ACCOUNT, "chat-1", before=None, limit=10)
        assert sorted(item["message_id"] for item in items) == [f"message-{number}" for number in range(1, sequence + 1)]
        inbox.commit_message_delta(updated, key, sequence=sequence, origin="passive", message=message(sequence + 1))
        updated.projection.catch_up(inbox.ACCOUNT)


def release(monkeypatch, tmp_path, number):
    """Run admission as an installed build with this version."""
    folder = tmp_path / f"build-{number}"
    folder.mkdir()
    (folder / "Brain.exe").write_bytes(f"synthetic build {number}".encode())
    (folder / "release-manifest.json").write_text(json.dumps(
        {"schema": "ofca-release-manifest/v1", "version": number, "architecture": "x64"}), encoding="utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(folder / "Brain.exe"))


@pytest.mark.parametrize("installed", [False, True], ids=["source", "installed"])
def test_next_start_completes_the_state_a_failed_update_left(tmp_path, monkeypatch, installed):
    from app.analytics import summary_buckets

    source = tmp_path / "source"
    seed(source, CANONICAL, 38, tmp_path)
    seed_legacy_summary(source / ANALYTICS.filename)
    files = dict(canonical=source / CANONICAL.filename, analytics_projections=source / ANALYTICS.filename)
    desktop, owned = install(tmp_path / "desktop", **files), install(tmp_path / "owned", **files)
    before, failed = contents(desktop, ANALYTICS), []

    def fail(*args):
        failed.append(args)
        raise RuntimeError("synthetic migration failure")

    with monkeypatch.context() as failing:
        if installed:
            release(failing, tmp_path, "0.7.5")
        failing.setattr(summary_buckets, "backfill_conversation_totals", fail)
        with pytest.raises(StartupRefused, match="retained_schema_incompatible"):
            admit(desktop)
    assert len(failed) == 1
    # Canonical storage is migrated, analytics storage is untouched and the intent is on disk.
    assert upgrade._read_protected(desktop / upgrade.JOURNAL_FILENAME)["phase"] == "intent"
    assert version(desktop, CANONICAL) == 50 and contents(desktop, ANALYTICS) == before
    if installed:
        release(monkeypatch, tmp_path, "0.7.6")
    backfill = summary_buckets.backfill_conversation_totals
    totals = []

    def observe(*args):
        raw = backfill(*args)
        totals.append(json.loads(raw)[9])
        return raw

    with monkeypatch.context() as retry:
        retry.setattr(summary_buckets, "backfill_conversation_totals", observe)
        admit(desktop)
    assert len(totals) == 1 and totals[0]["samples"] == 1 and not totals[0]["all_model"]
    assert upgrade._read_protected(desktop / upgrade.JOURNAL_FILENAME)["phase"] == "complete"
    assert not (desktop / upgrade.CHECKPOINT_DIRECTORY).exists()
    for store in (CANONICAL, ANALYTICS):
        _owner(store)(owned / store.filename)
        assert contents(desktop, store) == contents(owned, store)
    with opened(desktop, ANALYTICS) as db:
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='analysis_publications'").fetchone()


@pytest.mark.parametrize("old_state,reason", [("complete", None), ("superseded", "new_conversation_discovered")])
def test_closed_reading_keeps_its_proof_and_finds_an_unlisted_chat_before_admission(tmp_path, old_state, reason):
    from datetime import datetime, timezone
    from uuid import uuid4

    from app.analytics.query_canonical import reading
    from app.persistence.history import HistoryRepository
    from tests import test_history_v2 as frames

    root = tmp_path / "desktop"
    root.mkdir()
    seed(root, CANONICAL, 41, tmp_path)
    history = HistoryRepository(CanonicalSQLite(root / CANONICAL.filename))
    key, _ = frames.commit_base_snapshot(history, chats=[frames.chat(), frames.chat("omitted")])
    account, generation = key.creator_account_id, str(uuid4())
    now = datetime(2026, 8, 1, tzinfo=timezone.utc)
    at = now.isoformat()
    with history.database.transaction() as db:
        db.execute("INSERT INTO coverage_generations VALUES (?,?,?,?,?,?,?,?)",
                   (account, generation, "consent-1", at, old_state, at, at, reason))
        db.execute("INSERT INTO coverage_members VALUES (?,?,'chat-1',?,NULL,?)", (account, generation, at, at))
        db.execute("UPDATE account_coverage_heads SET active_generation_id=?,last_complete_generation_id=?",
                   (generation, generation))
    before = history.account_revision(account)[0]
    install(root)
    admit(root)
    assert version(root, CANONICAL) == 50
    with history.database.read() as db:
        assert not reading(db, account).complete
        applied_at, = db.execute("SELECT applied_at FROM schema_migrations WHERE version=42").fetchone()
        assert db.execute("SELECT updated_at FROM account_coverage_heads WHERE creator_account_id=?",
                          (account,)).fetchone()[0] == applied_at
        assert [tuple(row) for row in db.execute(
            "SELECT work_kind,conversation_id,created_at FROM projection_work WHERE canonical_revision>?", (before,)
        )] == [("coverage", "omitted", applied_at)]
        assert [tuple(row) for row in db.execute(
            "SELECT scope,scope_key FROM canonical_change_record WHERE revision>?", (before,)
        )] == [("conversation", "omitted")]
    coverage = history.coverage(account)
    assert coverage["generation_id"] == generation and coverage["as_of"] == at
    assert coverage["status"] == "partial" and coverage["phase"] == "repairing"
    assert (coverage["complete_conversations"], coverage["discovered_conversations"]) == (1, 2)
    history.catchup.admit(account, installation=str(frames.INSTALLATION_ID), stream=str(frames.STREAM_ID),
                          supported=True, now=now)
    assert history.coverage(account) == coverage
    assert history.account_revision(account)[0] == before + 1
    assert history.checkpoint(key) == 0


def test_delete_all_upgrade_resets_lost_receipts_and_preserves_a_valid_first_upload(tmp_path):
    from datetime import datetime, timezone
    from uuid import uuid4

    from app.persistence.history import HistoryRepository, StreamKey
    from app.persistence.retention import CreatorVaultRetention
    from tests import test_history_v2 as frames

    root = tmp_path / "desktop"
    root.mkdir()
    seed(root, CANONICAL, 40, tmp_path)
    history = HistoryRepository(CanonicalSQLite(root / CANONICAL.filename))
    key, _ = frames.commit_base_snapshot(history)
    account = key.creator_account_id
    CreatorVaultRetention(history.database, clock=lambda: datetime(2026, 8, 1, tzinfo=timezone.utc)).delete_all(account)
    newer = frames.raw_message("acknowledged", sent_at="2026-08-02T00:00:00Z")
    chat = dict(frames.chat(), updated_at=newer["sent_at"])
    # The old guards acknowledged this full snapshot but ignored both rows.
    frames.commit_base_snapshot(history, chats=[chat], messages=[newer])
    assert history.checkpoint(key) == 0
    with history.database.read() as db:
        assert not db.execute("SELECT 1 FROM account_messages").fetchone()

    def stage(stream):
        pending = StreamKey(account, frames.INSTALLATION_ID, stream)
        sid = uuid4()
        assert history.begin_snapshot(pending, frames.begin(sid, stream_id=stream)).status == "accepted"
        assert history.add_snapshot_chunk(pending, frames.chunk(sid, 0, "chat", [
            dict(tombstone=False, chat=chat)], stream_id=stream)).status == "accepted"
        return pending, sid

    stage(frames.STREAM_ID)
    first, first_id = stage(uuid4())
    lost, lost_id = stage(uuid4())
    assert history.add_snapshot_chunk(lost, frames.chunk(lost_id, 1, "message", [
        dict(tombstone=False, message=newer)], stream_id=lost.agent_stream_id)).status == "accepted"
    install(root)
    admit(root)
    assert version(root, CANONICAL) == 50
    assert history.checkpoint(key) is None and history.pending_snapshot(key) is None
    assert history.pending_snapshot(lost) is None
    assert history.pending_snapshot(first) == (first_id, 1)
    later = frames.raw_message("half-sent", sent_at="2026-08-03T00:00:00Z")
    assert history.add_snapshot_chunk(first, frames.chunk(first_id, 1, "message", [
        dict(tombstone=False, message=later)], stream_id=first.agent_stream_id)).status == "accepted"
    assert history.commit_snapshot(first, frames.commit(first_id, 2, stream_id=first.agent_stream_id)).status == "accepted"
    for stream in (frames.STREAM_ID, lost.agent_stream_id):
        frames.commit_base_snapshot(history, stream_id=stream, chats=[chat],
                                    messages=[frames.raw_message("message-1"), newer, later])
    with history.database.read() as db:
        assert sorted(row[0] for row in db.execute("SELECT message_id FROM account_messages")) == [
            "acknowledged", "half-sent"]


def test_delete_all_upgrade_honors_the_latest_managed_request_after_v40_clock_rollback(tmp_path):
    from datetime import datetime, timezone
    from uuid import uuid4

    from app.persistence.history import HistoryRepository
    from tests import test_history_v2 as frames

    root = tmp_path / "desktop"
    root.mkdir()
    seed(root, CANONICAL, 40, tmp_path)
    history = HistoryRepository(CanonicalSQLite(root / CANONICAL.filename))
    key, _ = frames.commit_base_snapshot(history)
    account = key.creator_account_id
    requests = [datetime(2026, 8, 1, hour, tzinfo=timezone.utc).isoformat() for hour in (12, 11)]
    # Execute the v40 overwrite verbatim. Today's retention code protects the cutoff
    # even if it is run against a store with the previous schema.
    for revision, requested in enumerate(requests, 1):
        with history.database.deletion_transaction(account) as db:
            db.execute("""INSERT INTO deletion_barriers(
                    creator_account_id,scope_kind,scope_key,deletion_revision,deleted_at,provenance)
                VALUES (?,'account','*',?,?,?)
                ON CONFLICT(creator_account_id,scope_kind,scope_key) DO UPDATE SET
                    deletion_revision=excluded.deletion_revision,deleted_at=excluded.deleted_at,
                    provenance=excluded.provenance""", (account, revision, requested, f"creator_delete:{uuid4()}"))
            db.execute("DELETE FROM account_messages WHERE creator_account_id=?", (account,))
            db.execute("DELETE FROM account_chats WHERE creator_account_id=?", (account,))
            db.execute("UPDATE managed_deletion_operations SET status='complete'")
    operations = "SELECT * FROM managed_deletion_operations ORDER BY deletion_revision"
    with history.database.read() as db:
        assert db.execute("SELECT deleted_at FROM deletion_barriers").fetchone()[0] == requests[1]
        before = [dict(r) for r in db.execute(operations)]
        assert [r["requested_at"] for r in before] == requests
    install(root)
    admit(root)
    assert history.checkpoint(key) is None
    with history.database.read() as db:
        assert [dict(r) for r in db.execute(operations)] == before
        assert db.execute("SELECT deleted_at FROM deletion_barriers").fetchone()[0] == requests[0]
        assert not db.execute("SELECT 1 FROM canonical_change_record WHERE pending_from IS NOT NULL").fetchone()
        assert db.execute("""SELECT 1 FROM projection_work w JOIN account_heads h
            USING(creator_account_id, canonical_revision) WHERE w.created_at=?""", (requests[0],)).fetchone()
        prior = (CANONICAL.catalog / "0008_managed_deletion_operations.sql").read_text(encoding="utf-8")
        trigger = db.execute("SELECT sql FROM sqlite_master WHERE name='managed_account_deletion_operation_update'").fetchone()
        assert trigger[0] in prior
    frames.commit_base_snapshot(history, messages=[
        frames.raw_message("old", sent_at="2026-08-01T11:30:00Z"),
        frames.raw_message("new", sent_at="2026-08-01T12:00:01Z")])
    with history.database.read() as db:
        assert [r[0] for r in db.execute("SELECT message_id FROM account_messages")] == ["new"]
