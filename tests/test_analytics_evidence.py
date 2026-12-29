"""Resolve synthetic source records through the encrypted canonical gateway."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

from app.analytics import evidence_context
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.evidence import EvidenceResolver, EvidenceUnavailable
from app.analytics.evidence_contracts import EvidenceLocation, EvidenceMessage
from app.analytics.query_contracts import SourceSpan
from app.analytics.query_execution import (
    QuestionBudget, QuestionCancelled, QuestionLimitExceeded, QuestionLimits,
)
from app.persistence.factory import create_canonical_repositories
from app.security.runtime_policy import (
    AuthContext, AuthorizationEpoch, RuntimeAuthorizationDenied, RuntimePolicy,
)

from tests.evidence_cards import read_card

pytestmark = [pytest.mark.ci_tier('integration')]

NOW = datetime(2026, 9, 18, 12, tzinfo=timezone.utc)
ACCOUNT = "synthetic-evidence-owner"
OTHER = "synthetic-evidence-other"
TEXT = "A\U0001f44b price \u20ac20"
LOCATION = EvidenceLocation(conversation_id="synthetic-chat-a", message_id="synthetic-m1")


def policy(account=ACCOUNT):
    return RuntimePolicy(AuthContext("synthetic-principal", account, "creator"),
                         AuthorizationEpoch(1))


@pytest.fixture(params=["memory", "sqlite"])
def stored(request, tmp_path):
    return _seed_repositories(request.param, tmp_path)


def _seed_repositories(backend, tmp_path):
    kwargs = {"canonical_path": tmp_path / "canonical.sqlite3"} if backend == "sqlite" else {}
    repositories = create_canonical_repositories(backend, **kwargs)
    with repositories.database.transaction() as db:
        for account in (ACCOUNT, OTHER):
            db.execute("INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES (?,?,?)",
                       (account, 7, NOW.isoformat()))
            for index in (1, 2):
                chat = "synthetic-chat-" + ("a" if index == 1 else "b")
                db.execute("""INSERT INTO account_chats(
                    creator_account_id,chat_id,record_kind,platform_user_id,content_hash,
                    winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
                    VALUES (?,?,'full','synthetic-participant','synthetic-chat-hash',1,1,0,?)""",
                           (account, chat, NOW.isoformat()))
                db.execute("""INSERT INTO account_messages(
                    creator_account_id,message_id,chat_id,sender_platform_user_id,text,sent_at,
                    direction,content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
                    VALUES (?,?,?,'synthetic-participant',?,?,'inbound','synthetic-hash',1,1,0,?)""",
                           (account, f"synthetic-m{index}", chat, TEXT,
                            (NOW - timedelta(hours=1)).isoformat(), NOW.isoformat()))
    return repositories


def _test_key_identity():
    assert os.environ.get("ENVIRONMENT") == "test"
    return hashlib.sha256(bytes.fromhex(os.environ["OFCA_TEST_DATABASE_MASTER_KEY_HEX"])).digest()


def _assert_no_journal(path):
    for suffix in ("-wal", "-shm", "-journal"):
        assert not path.with_name(path.name + suffix).exists()


@pytest.fixture(scope="session")
def evidence_schema_template(tmp_path_factory):
    """Create an empty, verified encrypted schema once in each requesting worker."""
    from app.persistence.sqlcipher_runtime import qualification_report

    qualification = qualification_report()
    assert all(qualification["encryption"][name] is True for name in (
        "encrypted_readback", "stdlib_sqlite_rejected", "wrong_key_rejected"
    ))
    assert qualification["encryption"]["cipher_integrity_check"] == "ok"
    if os.name == "nt":
        assert qualification["qualified"]
    key_identity = _test_key_identity()
    root = tmp_path_factory.mktemp("evidence-schema-template")
    repositories = create_canonical_repositories("sqlite", canonical_path=root / "canonical.sqlite3")
    for database in (repositories.database, repositories.projection_database):
        connection = database.connect()
        try:
            assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
            assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert not connection.execute("PRAGMA cipher_integrity_check").fetchall()
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert not connection.execute("PRAGMA foreign_key_check").fetchall()
            assert tuple(connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()) == (0, 0, 0)
        finally:
            connection.close()
        _assert_no_journal(database.path)
        with database.path.open("rb") as stream:
            assert stream.read(16) != b"SQLite format 3\x00"
    return root, key_identity


def _clone_evidence_schema(template, destination):
    root, key_identity = template
    assert _test_key_identity() == key_identity
    for name in ("canonical.sqlite3", "projections.sqlite3"):
        source, target = root / name, destination / name
        _assert_no_journal(source)
        _assert_no_journal(target)
        # Exclusive creation: never replace an existing database or copy sidecars.
        with source.open("rb") as original, target.open("xb") as copy:
            shutil.copyfileobj(original, copy)


@pytest.fixture(params=["memory", "sqlite"])
def stored_after_init(request, tmp_path):
    # Only opt-in behavior tests use clones. Linux and memory retain the original
    # initialization path; the Windows fixed runtime is independently qualified.
    if request.param == "sqlite" and os.name == "nt":
        _clone_evidence_schema(request.getfixturevalue("evidence_schema_template"), tmp_path)
    return _seed_repositories(request.param, tmp_path)


def test_evidence_schema_clones_are_independent(tmp_path, evidence_schema_template):
    root, _ = evidence_schema_template
    originals = {name: (root / name).read_bytes() for name in ("canonical.sqlite3", "projections.sqlite3")}
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    _clone_evidence_schema(evidence_schema_template, first)
    _clone_evidence_schema(evidence_schema_template, second)
    first_repo = _seed_repositories("sqlite", first)
    second_repo = _seed_repositories("sqlite", second)
    with first_repo.database.transaction() as connection:
        connection.execute("DELETE FROM account_messages WHERE creator_account_id=?", (ACCOUNT,))
    with second_repo.database.transaction() as connection:
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert connection.execute("SELECT count(*) FROM account_messages WHERE creator_account_id=?", (ACCOUNT,)).fetchone()[0] == 2
    for name, content in originals.items():
        assert (root / name).read_bytes() == content
        _assert_no_journal(root / name)
    with pytest.raises(FileExistsError):
        _clone_evidence_schema(evidence_schema_template, first)


def budget():
    return QuestionBudget(QuestionLimits(wall_clock_ms=30_000))


def registered_card(resolver, who, reference, **options):
    from app.analytics.query_runtime import QuestionResources

    resources = QuestionResources(resolver._source, None, clock=resolver._clock)
    resources.evidence = resolver
    return read_card(resources, who, reference, **options)


def prepared(stored, *, location=LOCATION, span=None, **kwargs):
    source = HistoryAnalyticsSource(stored.history)
    record = source.read_evidence_message(ACCOUNT, location, budget(), now=NOW)
    assert record is not None
    ref = record.reference(span)
    resolver = EvidenceResolver(source, clock=kwargs.pop("clock", lambda: NOW), **kwargs)
    resolver.bind(policy(), ref, location, valid_until=NOW + timedelta(days=1))
    return resolver, ref, source


def test_source_resolution_returns_exact_message_and_browser_span(stored):
    resolver, ref, _ = prepared(stored, span=SourceSpan(start=1, end=2))
    result = registered_card(resolver, policy(), ref)
    assert result.anchor.text == TEXT
    assert result.location == LOCATION
    assert result.reference == ref and result.checked_at == NOW
    assert result.anchor.browser_span == SourceSpan(start=1, end=3)
    assert TEXT not in repr(result)
    assert TEXT not in repr(resolver._entries)
    assert "synthetic-m1" not in repr(result)


def test_text_and_metadata_affect_version_but_account_revision_does_not(stored):
    _, ref, source = prepared(stored)
    record = source.read_evidence_message(ACCOUNT, LOCATION, budget(), now=NOW)
    changed = record.model_copy(update={"source_revision": 8}).reference()
    assert changed.source_version_digest == ref.source_version_digest
    private = record.model_copy(update={"source_state_token": "synthetic-private-token"}).reference()
    assert private == ref
    assert "source_state_token" not in private.model_dump()


@pytest.mark.parametrize("delivery", ["delta", "snapshot"])
def test_differing_text_preserves_saved_quote_and_marks_fresh_resolution(delivery):
    from uuid import uuid4
    from tests.test_history_v2 import ACCOUNT_ID, commit_base_snapshot, delta, raw_message

    repositories = create_canonical_repositories("memory")
    history = repositories.history
    first = raw_message("message-1", sent_at=(NOW - timedelta(hours=1)).isoformat())
    key, _ = commit_base_snapshot(history, messages=[first])
    source = HistoryAnalyticsSource(history)
    location = EvidenceLocation(conversation_id=first["chat_id"], message_id=first["message_id"])
    original = source.read_evidence_message(ACCOUNT_ID, location, budget(), now=NOW)
    assert not original.stored_version_kept
    saved = original.reference()
    changed = {**first, "text": "Other wording"}
    if delivery == "delta":
        assert history.commit_delta(key, delta(1, {"type": "message.upsert", "message": changed})).status == "accepted"
    else:
        commit_base_snapshot(history, stream_id=uuid4(), messages=[changed])
    current = source.read_evidence_message(ACCOUNT_ID, location, budget(), now=NOW)
    assert current.reference().source_version_digest == saved.source_version_digest
    resolver = EvidenceResolver(source, clock=lambda: NOW)
    resolver.bind(policy(ACCOUNT_ID), saved, location, valid_until=NOW + timedelta(days=1))
    quote = registered_card(resolver, policy(ACCOUNT_ID), saved)
    assert quote.reference == saved and quote.anchor.text == first["text"] and quote.anchor.stored_version_kept


@pytest.mark.parametrize("column,value", [
    ("text", "synthetic replacement"), ("direction", "outbound"),
    ("sender_platform_user_id", "synthetic-different-sender"),
    ("sent_at", "2026-09-18T10:00:00Z"),
    ("upstream_updated_at", "2026-09-18T11:30:00Z"),
    ("content_hash", "synthetic-changed-hash"),
    ("winning_source_seq", 2), ("winning_stream_epoch", 2),
])
def test_changed_source_never_displays_replacement_text(stored_after_init, column, value):
    stored = stored_after_init
    resolver, ref, _ = prepared(stored)
    with stored.database.transaction() as db:
        db.execute(f"UPDATE account_messages SET {column}=? WHERE creator_account_id=? AND message_id=?",
                   (value, ACCOUNT, LOCATION.message_id))
    with pytest.raises(EvidenceUnavailable):
        registered_card(resolver, policy(), ref)
    assert not resolver._entries


@pytest.mark.parametrize("scope,key", [
    ("account", "*"), ("conversation", "synthetic-chat-a"),
    ("message", "synthetic-m1"), ("participant", "synthetic-participant"),
])
def test_deletion_barrier_refuses_a_source_even_when_rows_remain(stored_after_init, scope, key):
    stored = stored_after_init
    resolver, ref, _ = prepared(stored)
    with stored.database.transaction() as db:
        db.execute("INSERT INTO deletion_barriers VALUES (?,?,?,?,?,?)",
                   (ACCOUNT, scope, key, 1, NOW.isoformat(), "synthetic-test"))
    with pytest.raises(EvidenceUnavailable):
        registered_card(resolver, policy(), ref)
    assert not resolver._entries


@pytest.mark.parametrize("kind", ["message", "chat", "hard_message", "hard_account", "revision", "participant_scope"])
def test_deleted_or_revised_canonical_state_invalidates_evidence(stored_after_init, kind):
    stored = stored_after_init
    resolver, ref, _ = prepared(stored)
    with stored.database.transaction() as db:
        if kind == "revision":
            db.execute("UPDATE account_heads SET canonical_revision=8 WHERE creator_account_id=?", (ACCOUNT,))
        elif kind == "hard_message":
            db.execute("DELETE FROM account_messages WHERE creator_account_id=?", (ACCOUNT,))
        elif kind == "hard_account":
            db.execute("DELETE FROM account_heads WHERE creator_account_id=?", (ACCOUNT,))
        elif kind == "participant_scope":
            db.execute("INSERT INTO participant_deletion_chat_scopes VALUES (?,?,?,?,?)",
                       (ACCOUNT, "synthetic-deleted-participant", LOCATION.conversation_id, 1, NOW.isoformat()))
        else:
            db.execute("INSERT INTO entity_tombstones VALUES (?,?,?,?,?,?,?,?)",
                       (ACCOUNT, kind, LOCATION.message_id if kind == "message" else LOCATION.conversation_id,
                        LOCATION.conversation_id, 1, 2, "synthetic-delete", NOW.isoformat()))
    with pytest.raises(EvidenceUnavailable):
        registered_card(resolver, policy(), ref)


@pytest.mark.parametrize("fault", ["account", "conversation", "message", "digest", "revision", "time", "span", "raw_text"])
def test_forged_reference_does_not_reach_storage(stored_after_init, fault, monkeypatch):
    stored = stored_after_init
    resolver, ref, source = prepared(stored)
    changes = {
        "account": {"account_ref": ref.account_ref.replace("a1:", "a1:0", 1)},
        "conversation": {"conversation_ref": "c1:" + "0" * 64},
        "message": {"message_ref": "m1:" + "0" * 64},
        "digest": {"source_version_digest": "sha256:" + "0" * 64},
        "revision": {"source_revision": 8},
        "time": {"sent_at": NOW.isoformat()},
        "span": {"span": {"start": 0, "end": 1}},
        "raw_text": {"text": "synthetic injected text"},
    }
    def forbidden(*args, **kwargs):
        pytest.fail("forged reference reached canonical storage")
    monkeypatch.setattr(evidence_context, "neighbors", forbidden)
    altered = ref.model_dump(mode="json") | changes[fault]
    with pytest.raises(EvidenceUnavailable):
        registered_card(resolver, policy(), altered)


def test_account_switch_and_unauthenticated_request_return_no_text(stored, monkeypatch):
    resolver, ref, source = prepared(stored)
    def forbidden(*args, **kwargs):
        pytest.fail("unauthorized reference reached storage")
    monkeypatch.setattr(evidence_context, "neighbors", forbidden)
    with pytest.raises(EvidenceUnavailable):
        registered_card(resolver, policy(OTHER), ref)
    with pytest.raises(RuntimeAuthorizationDenied):
        registered_card(resolver, RuntimePolicy(None, AuthorizationEpoch(1)), ref)


def test_same_native_ids_are_isolated_by_account(stored):
    resolver, ref, source = prepared(stored)
    other = source.read_evidence_message(OTHER, LOCATION, budget(), now=NOW).reference()
    assert other.message_ref != ref.message_ref
    assert other.source_version_digest != ref.source_version_digest
    resolver.bind(policy(OTHER), other, LOCATION, valid_until=NOW + timedelta(days=1))
    resolver.clear_account(policy())
    with pytest.raises(EvidenceUnavailable):
        registered_card(resolver, policy(), ref)
    assert registered_card(resolver, policy(OTHER), other).reference == other


@pytest.mark.parametrize("days", [90, 91])
def test_expired_source_cannot_be_bound_even_when_canonical_data_remains(stored_after_init, days):
    stored = stored_after_init
    source = HistoryAnalyticsSource(stored.history)
    with stored.database.transaction() as db:
        db.execute("UPDATE account_messages SET sent_at=? WHERE creator_account_id=?",
                   ((NOW - timedelta(days=days)).isoformat(), ACCOUNT))
    assert source.read_evidence_message(ACCOUNT, LOCATION, budget(), now=NOW) is None
    message = source.read_evidence_message(ACCOUNT, LOCATION, budget(), now=NOW - timedelta(days=days))
    resolver = EvidenceResolver(source, clock=lambda: NOW)
    with pytest.raises(EvidenceUnavailable):
        resolver.bind(policy(), message.reference(), LOCATION, valid_until=NOW + timedelta(days=1))
    assert not resolver._entries


def test_input_expiry_and_locator_lifetime_are_not_renewed_by_reads(stored):
    clock = [NOW]
    resolver, ref, _ = prepared(stored, clock=lambda: clock[0])
    clock[0] += timedelta(minutes=14)
    assert registered_card(resolver, policy(), ref).anchor.text == TEXT
    clock[0] += timedelta(minutes=1)
    with pytest.raises(EvidenceUnavailable):
        registered_card(resolver, policy(), ref)
    assert not resolver._entries
    resolver.bind(policy(), ref, LOCATION, valid_until=clock[0] + timedelta(seconds=1))
    clock[0] += timedelta(seconds=1)
    with pytest.raises(EvidenceUnavailable):
        registered_card(resolver, policy(), ref)


def test_expiry_without_reads_has_an_explicit_maintenance_hook(stored):
    clock = [NOW]
    resolver, _, _ = prepared(stored, clock=lambda: clock[0])
    clock[0] += timedelta(minutes=15)
    assert resolver.expire() == 1
    assert resolver.expire() == 0


def test_monotonic_deadline_and_clock_rollback_fail_closed(stored):
    clock, tick = [NOW], [100.0]
    resolver, ref, _ = prepared(stored, clock=lambda: clock[0], monotonic=lambda: tick[0])
    tick[0] += 900
    with pytest.raises(EvidenceUnavailable):
        registered_card(resolver, policy(), ref)
    resolver.bind(policy(), ref, LOCATION, valid_until=NOW + timedelta(days=1))
    clock[0] -= timedelta(seconds=1)
    with pytest.raises(EvidenceUnavailable):
        registered_card(resolver, policy(), ref)


def test_eviction_and_restart_require_reissuing_query_references(stored):
    resolver, first, source = prepared(stored, max_entries=1)
    second_location = EvidenceLocation(conversation_id="synthetic-chat-b", message_id="synthetic-m2")
    second = source.read_evidence_message(ACCOUNT, second_location, budget(), now=NOW).reference()
    resolver.bind(policy(), second, second_location, valid_until=NOW + timedelta(days=1))
    assert len(resolver._entries) == 1
    with pytest.raises(EvidenceUnavailable):
        registered_card(resolver, policy(), first)
    assert registered_card(resolver, policy(), second).location == second_location
    with pytest.raises(EvidenceUnavailable):
        registered_card(EvidenceResolver(source, clock=lambda: NOW), policy(), second)


@pytest.mark.parametrize("fault", ["edit", "delete", "revision", "clear", "expiry"])
def test_changes_during_resolution_suppress_the_response(stored_after_init, fault, monkeypatch):
    stored = stored_after_init
    clock = [NOW]
    resolver, ref, source = prepared(stored, clock=lambda: clock[0], monotonic=lambda: 0.0)
    read = evidence_context.neighbors
    calls = []
    def changes(*args, **kwargs):
        calls.append(1)
        result = read(*args, **kwargs)
        if len(calls) == 1:
            if fault == "clear":
                resolver.clear_account(policy())
            elif fault == "expiry":
                clock[0] += timedelta(days=90)
            else:
                with stored.database.transaction() as db:
                    if fault == "edit":
                        db.execute("UPDATE account_messages SET text='synthetic changed' WHERE creator_account_id=?", (ACCOUNT,))
                    elif fault == "delete":
                        db.execute("DELETE FROM account_messages WHERE creator_account_id=?", (ACCOUNT,))
                    else:
                        db.execute("UPDATE account_heads SET canonical_revision=8 WHERE creator_account_id=?", (ACCOUNT,))
        return result
    monkeypatch.setattr(evidence_context, "neighbors", changes)
    with pytest.raises(EvidenceUnavailable):
        registered_card(resolver, policy(), ref)


def test_cancelled_resolution_does_not_read_storage(stored, monkeypatch):
    resolver, ref, source = prepared(stored)
    def forbidden(*args, **kwargs):
        pytest.fail("cancelled resolution reached storage")
    monkeypatch.setattr(evidence_context, "neighbors", forbidden)
    with pytest.raises(QuestionCancelled):
        registered_card(resolver, policy(), ref, cancellation_check=lambda: True)


def test_adapter_exception_does_not_disclose_content(stored, monkeypatch):
    def fails(*args, **kwargs):
        raise RuntimeError("synthetic-secret-error-payload")
    resolver, ref, source = prepared(stored)
    monkeypatch.setattr(evidence_context, "neighbors", fails)
    with pytest.raises(EvidenceUnavailable) as error:
        registered_card(resolver, policy(), ref)
    assert "synthetic-secret-error-payload" not in str(error.value)
    assert error.value.__suppress_context__
    assert not resolver._entries


@pytest.mark.parametrize("fault", ["location", "old_version", "span"])
def test_invalid_binding_cannot_replace_a_source_version(stored_after_init, fault):
    stored = stored_after_init
    resolver, ref, _ = prepared(stored)
    location = LOCATION
    if fault == "location":
        location = location.model_copy(update={"conversation_id": "synthetic-other-chat"})
    elif fault == "old_version":
        ref = ref.model_copy(update={"source_version_digest": "sha256:" + "0" * 64})
    else:
        ref = ref.model_copy(update={"span": SourceSpan(start=0, end=1000)})
    with pytest.raises(EvidenceUnavailable):
        resolver.bind(policy(), ref, location, valid_until=NOW + timedelta(days=1))


def test_snapshot_bound_gateway_is_not_accepted_as_live_evidence(stored):
    with stored.database.read() as connection:
        source = HistoryAnalyticsSource(stored.history, connection=connection)
        with pytest.raises(ValueError, match="evidence_live_read_required"):
            source.read_evidence_message(ACCOUNT, LOCATION, budget(), now=NOW)


def test_large_message_returns_unavailable_without_changing_canonical_text(stored):
    resolver, ref, _ = prepared(stored)
    with stored.database.transaction() as db:
        db.execute("UPDATE account_messages SET text=? WHERE creator_account_id=?", ("x" * 65_537, ACCOUNT))
    with pytest.raises(EvidenceUnavailable):
        registered_card(resolver, policy(), ref)
    with stored.database.read() as db:
        assert db.execute("SELECT length(text) FROM account_messages WHERE creator_account_id=? LIMIT 1", (ACCOUNT,)).fetchone()[0] == 65_537


@pytest.mark.parametrize("capacity", [0, -1, True, 32769])
def test_cache_capacity_is_bounded(capacity):
    with pytest.raises(ValueError, match="evidence_capacity_invalid"):
        EvidenceResolver(None, max_entries=capacity)


@pytest.mark.parametrize("check_store", [False, True])
def test_resolver_uses_two_indexed_live_reads_not_account_materialization(stored, monkeypatch, check_store):
    tick = 0.0
    resolver, ref, source = prepared(stored, monotonic=lambda: tick)
    if check_store:
        from app.analytics.source_tokens import publication_cut

        with stored.database.read_snapshot() as db:
            cut = publication_cut(db, ACCOUNT)
        assert cut is not None
        resolver.bind_report(policy(), [(ref, LOCATION, NOW + timedelta(days=1))], NOW, budget(),
                             resolver.binding_epoch(), source_cut=cut)
    original_read = stored.database.read_snapshot
    timeouts, observations, plans, progress_handlers = [], [], [], []

    class CheckedConnection:
        @property
        def in_transaction(self):
            return self.connection.in_transaction

        def __init__(self, connection):
            self.connection = connection

        def execute(self, sql, parameters=()):
            if sql.lstrip().startswith("SELECT h.canonical_revision,m.text"):
                observations.append("message")
                assert self.connection.in_transaction
                assert "LIMIT 1" in sql
                plans.append([str(row[3]) for row in self.connection.execute("EXPLAIN QUERY PLAN " + sql, parameters)])
            elif "FROM canonical_change_epochs" in sql:
                assert self.connection.in_transaction
                observations.append("store")
            return self.connection.execute(sql, parameters)

        def set_progress_handler(self, callback, frequency):
            progress_handlers.append((callback is not None, frequency))
            return self.connection.set_progress_handler(callback, frequency)

    @contextmanager
    def checked_read(**options):
        nonlocal tick
        timeouts.append(options["busy_timeout_ms"])
        with original_read(**options) as connection:
            yield CheckedConnection(connection)
        tick += 0.25

    def forbidden(*args, **kwargs):
        pytest.fail("evidence lookup materialized canonical account")

    owns = stored.database.owns_connection
    monkeypatch.setattr(stored.database, "owns_connection", lambda db: owns(db.connection))
    monkeypatch.setattr(stored.database, "read_snapshot", checked_read)
    monkeypatch.setattr(source, "account_read_model", forbidden)
    assert registered_card(resolver, policy(), ref).anchor.text == TEXT
    if check_store:
        assert observations == ["store", "message", "store", "message"]
    else:
        assert observations == ["message", "message"]
    assert timeouts == [5000, 4750]
    assert len(plans) == 2
    for steps in plans:
        assert any("SEARCH m USING INDEX" in step for step in steps)
        assert not any("SCAN m" in step for step in steps)
    assert progress_handlers == [(True, 100), (False, 0)] * len(timeouts)


@pytest.mark.parametrize("fault", ["limit", "cancel"])
@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
@pytest.mark.windows_compat
def test_transaction_evidence_sql_interrupt_preserves_request_failure(stored, monkeypatch, fault):
    from app.analytics.canonical_source import read_transaction_evidence
    from app.analytics.query_sql import source_snapshot

    original_read = stored.database.read_snapshot
    connections, callbacks, refusals = [], [], []
    evidence_reads = [0]
    tick, cancelled = [0.0], [False]

    class ObservedBudget(QuestionBudget):
        def check(self):
            try:
                return super().check()
            except (QuestionLimitExceeded, QuestionCancelled) as error:
                refusals.append(error)
                raise

    class InterruptedConnection:
        def __init__(self, connection):
            self.connection, self.progress = connection, None

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def execute(self, sql, parameters=()):
            if sql.lstrip().startswith("SELECT h.canonical_revision,m.text"):
                evidence_reads[0] += 1
                if evidence_reads[0] == 2:
                    # The first lookup succeeds. Interrupt the next evidence read
                    # inside SQLite, after its ordinary pre-read budget check.
                    if fault == "limit":
                        tick[0] = 1.0
                    else:
                        cancelled[0] = True
                    assert self.progress is not None
                    self.connection.set_progress_handler(self.progress, 1)
            return self.connection.execute(sql, parameters)

        def set_progress_handler(self, callback, frequency):
            callbacks.append(callback is not None)
            self.progress = callback
            self.connection.set_progress_handler(callback, frequency)

    @contextmanager
    def observed_read(**options):
        with original_read(**options) as connection:
            connections.append(connection)
            yield InterruptedConnection(connection)

    monkeypatch.setattr(stored.database, "read_snapshot", observed_read)
    request_budget = ObservedBudget(QuestionLimits(), monotonic=lambda: tick[0],
                                    cancellation_check=lambda: cancelled[0])
    expected = QuestionLimitExceeded if fault == "limit" else QuestionCancelled
    with pytest.raises(expected) as caught:
        with source_snapshot(stored.database, request_budget) as connection:
            assert read_transaction_evidence(connection, ACCOUNT, LOCATION, request_budget, now=NOW) is not None
            read_transaction_evidence(connection, ACCOUNT, LOCATION, request_budget, now=NOW)
    assert caught.value is refusals[0]
    assert evidence_reads[0] == 2 and len(connections) == 1
    assert callbacks == [True, False]
    assert request_budget.limits == QuestionLimits()
    with source_snapshot(stored.database, budget()) as connection:
        assert read_transaction_evidence(connection, ACCOUNT, LOCATION, budget(), now=NOW).text == TEXT
    assert len(connections) == 2 and callbacks == [True, False, True, False]


def test_gateway_cancellation_restores_the_progress_handler(stored, monkeypatch):
    source = HistoryAnalyticsSource(stored.history)
    original_read = stored.database.read_snapshot
    callbacks = []
    cancelled = False

    class CancelledConnection:
        def __init__(self, connection):
            self.connection = connection
            self.progress = None

        def cancel_on_step(self):
            nonlocal cancelled
            cancelled = True
            return self.progress()

        def execute(self, sql, parameters=()):
            if sql.lstrip().startswith("SELECT h.canonical_revision,m.text"):
                # Interrupt the indexed statement itself, even if it runs in fewer than 100 VM steps.
                assert self.progress is not None and self.connection.in_transaction
                self.connection.set_progress_handler(self.cancel_on_step, 1)
            return self.connection.execute(sql, parameters)

        def set_progress_handler(self, callback, frequency):
            self.progress = callback
            callbacks.append((callback is not None, frequency))
            self.connection.set_progress_handler(callback, frequency)

    @contextmanager
    def cancelled_read(**options):
        with original_read(**options) as connection:
            yield CancelledConnection(connection)

    limit = QuestionBudget(QuestionLimits(), cancellation_check=lambda: cancelled)
    with monkeypatch.context() as patch:
        patch.setattr(stored.database, "read_snapshot", cancelled_read)
        with pytest.raises(QuestionCancelled):
            source.read_evidence_message(ACCOUNT, LOCATION, limit, now=NOW)
    assert callbacks == [(True, 100), (False, 0)]
    assert source.read_evidence_message(ACCOUNT, LOCATION, budget(), now=NOW).text == TEXT


def test_sparse_attachment_text_can_be_resolved_without_a_model(stored):
    with stored.database.transaction() as db:
        db.execute("UPDATE account_messages SET text='' WHERE creator_account_id=?", (ACCOUNT,))
    resolver, ref, _ = prepared(stored)
    result = registered_card(resolver, policy(), ref)
    assert result.anchor.text == "" and result.anchor.browser_span is None



def test_clearing_an_account_fences_inflight_binding(stored, monkeypatch):
    resolver, ref, source = prepared(stored)
    original = source.read_evidence_message
    def cleared(account, location, limit, **kwargs):
        record = original(account, location, limit, **kwargs)
        resolver.clear_account(policy())
        return record
    monkeypatch.setattr(source, "read_evidence_message", cleared)
    with pytest.raises(EvidenceUnavailable):
        resolver.bind(policy(), ref, LOCATION, valid_until=NOW + timedelta(days=1))
    assert not resolver._entries


def test_embedded_null_does_not_bypass_source_byte_limit(stored, monkeypatch):
    with stored.database.transaction() as db:
        db.execute("UPDATE account_messages SET text=? WHERE creator_account_id=?", ("prefix\0" + "x" * 300_000, ACCOUNT))
    def forbidden(*args, **kwargs):
        pytest.fail("oversized text reached source model construction")
    monkeypatch.setattr("app.analytics.canonical_source.EvidenceMessage", forbidden)
    assert HistoryAnalyticsSource(stored.history).read_evidence_message(ACCOUNT, LOCATION, budget(), now=NOW) is None


@pytest.mark.parametrize(("elapsed_seconds", "expires"), [
    pytest.param(4.9, False, id="under-five-seconds"),
    pytest.param(5.1, True, id="over-five-seconds"),
])
def test_resolution_time_budget(stored, monkeypatch, elapsed_seconds, expires):
    tick = [0.0]
    resolver, reference, source = prepared(stored, monotonic=lambda: tick[0])
    read = evidence_context.neighbors

    def delayed(*args, **kwargs):
        result = read(*args, **kwargs)
        tick[0] = elapsed_seconds
        return result

    monkeypatch.setattr(evidence_context, "neighbors", delayed)
    if expires:
        with pytest.raises(QuestionLimitExceeded):
            registered_card(resolver, policy(), reference)
    else:
        assert registered_card(resolver, policy(), reference).reference == reference
