from __future__ import annotations

import ast
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import random
import re
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.analytics import canonical_source
from app.analytics import query_canonical, query_summary, source_tokens
from app.analytics.historical_derivation import historical_retention_cutoff
from app.analytics.opaque_refs import conversation_ref
from app.analytics.query_contracts import QuestionPlan
from app.analytics.identity import model_content_identity
from app.analytics.source_snapshot import scan_identity
from app.persistence import retention_restore, sqlite_api, upgrade_lifecycle
from app.persistence.backup import backup_canonical_database
from app.persistence.database import (
    CanonicalSQLite, finish_canonical_change_record, open_encrypted_sqlite, read_canonical_changes,
)
from app.persistence.history import HistoryRepository, _unread_reason_column
from app.persistence.migrations import MigrationChecksumError, MigrationRunner, load_migration_catalog
from app.persistence.retention import CreatorVaultRetention, analysis_allowed_sql
from app.persistence.retention_restore import restore_canonical_with_deletion_barriers
from tests.activity_question_fixture import seed_activity_inbox
from tests.analytics_coverage_fixture import seed_coverage
from tests.question_scope import FullScanQuestionScope
from tests.test_projection_v2 import chat, commit_message_delta, commit_seed, envelope, identity, raw_message, stage_snapshot


pytestmark = pytest.mark.ci_tier("integration")

ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = "change-record-account"
CLOCK = datetime(2026, 11, 20, tzinfo=timezone.utc)
NOW = CLOCK.isoformat()

# Render the SQL variants that expose the complete set of referenced columns.
SQL_PARTS = {
    "read_columns": source_tokens._READ_HEAD_COLUMNS,
    "read_join": source_tokens._READ_HEAD_JOIN,
    **{name: getattr(canonical_source, name) for name in (
        "_EVIDENCE_COLUMNS", "_EVIDENCE_TABLES", "_LIVE_EVIDENCE", "_EVIDENCE_TEXT_BOUNDS",
    )},
    "kind_column": "event_kind_json", "columns": canonical_source._EVIDENCE_COLUMNS,
    "placeholders": "?", "restriction": "", "participant": "m.sender_platform_user_id=c.platform_user_id",
    "relation": ">", "order": "ASC",
    "exclusions": query_canonical.EXCLUDED_MESSAGES_SQL,
    "LIVE_CHAT": query_canonical.LIVE_CHAT, "LIVE_MESSAGE": query_canonical.LIVE_MESSAGE,
    "slots": "?", "ids": "?", "work_keys": "message_ids",
}
INBOX_SOURCE_METHODS = {
    "_projection_authority", "_activate_committed_projection", "_project_conversation_entities",
    "_write_conversation_summaries", "_process_conversation_ids", "catch_up",
}
WORKFLOW_TABLES = {"projection_work", "projection_activation_intents", "analytics_source_tokens",
                   "canonical_change_epochs", "canonical_change_record", "canonical_revision_marks", "knowledge_store_identity",
                   "authoritative_pair", "analytics_change_heads"}


def _render_query(argument, parts):
    if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
        return argument.value
    if isinstance(argument, ast.Name):
        return parts[argument.id]
    if isinstance(argument, ast.Call):
        return parts[ast.unparse(argument)]
    if isinstance(argument, ast.JoinedStr):
        return "".join(part.value if isinstance(part, ast.Constant) else parts[ast.unparse(part.value)]
                       for part in argument.values)
    if isinstance(argument, ast.BinOp) and isinstance(argument.op, ast.Add):
        return _render_query(argument.left, parts) + _render_query(argument.right, parts)
    raise AssertionError(f"Unsupported query expression {ast.unparse(argument)}")


def _queries(source, connection, *, inbox=False, progress=False):
    tree = ast.parse(source)
    if progress:
        # The independently read confirmation can change without a message revision.
        tree.body = [node for node in tree.body if not (isinstance(node, ast.FunctionDef) and node.name == "reading")]
    scopes = [tree] if not inbox else [
        node for cls in tree.body if isinstance(cls, ast.ClassDef)
        for node in cls.body if isinstance(node, ast.FunctionDef) and node.name in INBOX_SOURCE_METHODS
    ]
    for scope in scopes:
        for call in ast.walk(scope):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "execute" and call.args):
                continue
            if inbox and ast.unparse(call.func.value) == "projection_connection":
                continue
            argument = call.args[0]
            if re.search(r"\bFROM (selected_analysis_metrics|selected_analysis_messages|analysis_messages|"
                         r"analysis_publications|nlp_report_sources)\b", ast.unparse(argument)):
                continue
            lead = argument
            while isinstance(lead, ast.BinOp):
                lead = lead.left
            if isinstance(lead, ast.JoinedStr):
                lead = lead.values[0]
            if not (isinstance(lead, ast.Constant) and isinstance(lead.value, str)
                    and lead.value.lstrip().upper().startswith(("SELECT", "WITH"))):
                continue
            parts = SQL_PARTS | ({"placeholders": "(?,?)"} if "WITH requested" in lead.value else {})
            for db in ("connection", "scope.connection", "db"):
                parts[f"analysis_allowed_sql({db})"] = analysis_allowed_sql(connection)
            if inbox:
                parts["_unread_reason_column(canonical_connection)"] = _unread_reason_column(connection)
            if isinstance(scope, ast.Module) and "{columns}{kind_column}" in ast.unparse(argument):
                parts |= {"kind_column": ",m.event_kind_json"}
            sql = _render_query(argument, parts).strip()
            if inbox and "FROM projection_" in sql and not re.search(
                r"\bprojection_(work|activation_intents)\b", sql
            ):
                continue
            yield sql


def _inputs(connection, *, scratch_source=None):
    paths = (
        "app/analytics/source_snapshot.py", "app/analytics/source_coverage.py",
        "app/analytics/query_facts.py",
        "app/analytics/canonical_source.py", "app/analytics/source_tokens.py", "app/analytics/query_canonical.py",
        "app/analytics/query_reader.py", "app/analytics/query_summary.py",
        "app/persistence/history.py",
    )
    # SQLite also reports reads from CTEs and table-valued functions over bound inputs.
    # Only stored relations can have change triggers.
    stored = {name for (name,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
    )} - WORKFLOW_TABLES
    reads = {}

    def authorize(action, table, column, _db, _source):
        if action == sqlite_api.SQLITE_READ and table in stored:
            reads.setdefault(table, set()).add(column)
        return 0

    query_summary.register_functions(connection)
    connection.create_function("question_coverage", 3, lambda *args: "unknown")
    connection.set_authorizer(authorize)
    try:
        for path in paths:
            source = (ROOT / path).read_text(encoding="utf-8")
            if scratch_source is not None and path.endswith("/source_snapshot.py"):
                source = scratch_source.read_text(encoding="utf-8")
            statements = list(_queries(source, connection, inbox=path.endswith("/history.py"),
                                       progress=path == "app/analytics/query_canonical.py"))
            if path.endswith("/query_canonical.py"):
                statements.extend(query_summary.statement(connection, activity) for activity in (True, False))
            for sql in statements:
                named = re.findall(r"[:@$]([A-Za-z_]\w*)", sql)
                # Numbered SQLite arguments can refer to an earlier binding.
                count = 0
                for index in re.findall(r"\?(\d*)", sql):
                    count = max(count, int(index)) if index else count + 1
                bindings = dict.fromkeys(named) if named else (None,) * count
                connection.execute("EXPLAIN " + sql, bindings).fetchall()
    finally:
        connection.set_authorizer(None)
    return reads


@pytest.fixture
def database(tmp_path):
    database = CanonicalSQLite(tmp_path / "canonical.sqlite3")
    MigrationRunner(database).run()
    return database


def test_reading_progress_has_only_direct_evidence_inputs(database):
    # The view expands g.*. Keep this query separate from the message replay inputs.
    reads = {}

    def authorize(action, table, column, _db, _source):
        if action == sqlite_api.SQLITE_READ:
            reads.setdefault(table, set()).add(column)
        return 0

    with database.read() as connection:
        connection.set_authorizer(authorize)
        try:
            query_canonical.reading(connection, ACCOUNT)
        finally:
            connection.set_authorizer(None)
    assert set(reads) == {"account_coverage_heads", "reading_progress", "coverage_generations",
                          "coverage_members", "inbox_coverage_counts", "message_catchup"}
    assert reads["message_catchup"] == {"creator_account_id", "confirmed_through"}
    assert reads["reading_progress"] == {"creator_account_id", "generation_id", "closed_at",
                                         "inventory_ended_at", "total", "complete"}


def test_source_queries_have_change_triggers(database):
    with database.read() as connection:
        scratch = os.getenv("FLAT1_SOURCE_PROBE")
        inputs = _inputs(connection, scratch_source=Path(scratch) if scratch else None)
        definitions = {row[0]: row[1] for row in connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name GLOB 'canonical_change_*'"
        )}
    for table, columns in sorted(inputs.items()):
        for event in ("insert", "update", "delete"):
            name = f"canonical_change_{table}_{event}"
            assert name in definitions, f"missing {name}"
            assert re.search(rf"\b{event}\b[^\n]*\bON {table}\b", definitions[name], re.I)
        update = definitions[f"canonical_change_{table}_update"]
        declared = re.search(r"UPDATE OF\s+(.*?)\s+ON\s+", update, re.S | re.I)
        assert declared is not None, table
        # A physical locator is checked against the saved logical message reference.
        locators = {"ROWID"} if table == "account_messages" else set()
        assert columns - {""} - locators <= set(re.findall(r"\w+", declared[1])), (table, sorted(columns))


def _chat(connection, chat, fan="fan"):
    connection.execute(
        """INSERT INTO account_chats(creator_account_id,chat_id,record_kind,platform_user_id,
            display_name,upstream_updated_at,content_hash,winning_stream_epoch,winning_source_seq,updated_at)
           VALUES (?,?,'full',?,'display',?,'hash',1,1,?)""", (ACCOUNT, chat, fan, NOW, NOW),
    )


def _message(connection, chat, message, *, at=NOW):
    connection.execute(
        """INSERT INTO account_messages(creator_account_id,message_id,chat_id,sender_platform_user_id,
           text,sent_at,direction,content_hash,winning_stream_epoch,winning_source_seq,updated_at)
           VALUES (?,?,?,'fan','body',?,'inbound','hash',1,1,?)""", (ACCOUNT, message, chat, at, NOW),
    )


def _setup(database):
    with database.transaction() as connection:
        connection.execute("INSERT INTO account_heads(creator_account_id,updated_at) VALUES (?,?)", (ACCOUNT, NOW))
        _chat(connection, "first")
        _chat(connection, "second")
        _chat(connection, "other", "other-fan")
        _message(connection, "first", "early")
        _message(connection, "second", "old", at=(CLOCK - timedelta(days=91)).isoformat())


def _conversation_digests(connection):
    """Compare the streamed recovery digest with the complete export, then detect changed chats."""
    source = canonical_source.HistoryAnalyticsSource(connection=connection)
    account = source.account_read_model(ACCOUNT)
    assert scan_identity(connection, ACCOUNT, account.view_revision) == model_content_identity(account)
    return {
        chat: hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                        separators=(",", ":")).encode()).hexdigest()
        for chat, value in account.conversations.items()
    }


def _hashes(database, *, evidence=False):
    with database.read_snapshot() as connection:
        position = _position(connection)
        revision = position[1]
        if revision is None:
            return position, {}
        digests = _conversation_digests(connection)
        if not evidence:
            return position, digests
        eligible = {chat: [] for chat in digests}
        for chat, message in connection.execute(
            f"""SELECT m.chat_id,m.message_id FROM {canonical_source._EVIDENCE_TABLES}
                WHERE m.creator_account_id=? {canonical_source._LIVE_EVIDENCE} ORDER BY m.message_id""", (ACCOUNT,),
        ):
            eligible[chat].append(message)
        return position, {chat: (digest, eligible[chat]) for chat, digest in digests.items()}


def _record(database, start):
    with database.read_snapshot() as connection:
        return _stamps(connection, start)


def _assert_interval(database, before, after):
    start, prior = before
    end, current = after
    assert start[0] == end[0] and start[1] < end[1]
    actual = {key for key in prior.keys() | current.keys() if prior.get(key) != current.get(key)}
    named = {key for scope, key in _record(database, start) if scope == "conversation"}
    assert not actual - named, ("missed conversations", len(actual - named))
    return len(named - actual)


def _question_snapshot(database):
    with closing(database.connect()) as connection:
        connection.execute("BEGIN")
        position = _position(connection)
        revision = position[1]
        if revision is None:
            return position, {}, {}

        def read_facts():
            digests = _conversation_digests(connection)
            activity = _activity(connection, digests)
            replies = _activity(connection, digests, kind="no_later_creator_reply.v1")
            return {key: (digest, activity.get(key), replies.get(key)) for key, digest in digests.items()}

        actual = read_facts()
        members = {}
        for chat_id, *coverage in connection.execute("""SELECT conversation_id,generation_id,history_started_at,
                earliest_observed_at,head_reconciled_through,unread_reason FROM coverage_members WHERE creator_account_id=?
                ORDER BY generation_id,conversation_id""", (ACCOUNT,)):
            members.setdefault(chat_id, []).append(tuple(coverage))

        # Run the same readers with global gaps, wide barriers, and active-generation
        # selection masked. Keep member rows as a separate conversation-owned fact.
        connection.execute("""CREATE TEMP VIEW account_coverage_heads AS
                              SELECT * FROM main.account_coverage_heads WHERE 0""")
        connection.execute("""CREATE TEMP VIEW entity_tombstones AS
            SELECT t.* FROM main.entity_tombstones AS t
            WHERE t.entity_kind='chat' OR t.chat_id IS NOT NULL OR EXISTS (
                SELECT 1 FROM main.account_messages AS m
                WHERE m.creator_account_id=t.creator_account_id AND m.message_id=t.entity_id
            )""")
        connection.execute("""CREATE TEMP VIEW deletion_barriers AS
            SELECT b.* FROM main.deletion_barriers AS b WHERE b.scope_kind='conversation' OR (
                b.scope_kind='message' AND (
                    EXISTS (SELECT 1 FROM main.account_messages AS m
                            WHERE m.creator_account_id=b.creator_account_id AND m.message_id=b.scope_key)
                 OR EXISTS (SELECT 1 FROM main.entity_tombstones AS t WHERE t.creator_account_id=b.creator_account_id
                            AND t.entity_kind='message' AND t.entity_id=b.scope_key AND t.chat_id IS NOT NULL)
                )
            )""")
        local = read_facts()
    return position, actual, {key: (local.get(key), members.get(key)) for key in local.keys() | members.keys()}


def _assert_question_interval(database, before, after):
    start, prior, prior_local = before
    end, current, current_local = after
    with database.read_snapshot() as connection:
        position, recorded = read_canonical_changes(connection, ACCOUNT, start)
    assert position == end
    if recorded is None:
        assert start[0] != end[0]
        assert _question_snapshot(database) == after
        return 0
    assert start[0] == end[0] and start[1] < end[1]
    changed = {key for key in prior.keys() | current.keys() if prior.get(key) != current.get(key)}
    local_changes = {key for key in prior_local.keys() | current_local.keys()
                     if prior_local.get(key) != current_local.get(key)}
    named_chats = {key for scope, key in recorded if scope == "conversation"}
    assert not local_changes - named_chats, ("missed conversation-owned facts", len(local_changes - named_chats))
    if ("account", "") not in recorded:
        assert not changed - named_chats, ("missed account-dependent facts", len(changed - named_chats))
    return len(named_chats - (changed | local_changes))


def test_change_record_differential(database, tmp_path):
    _setup(database)
    with database.transaction() as connection:
        seed_coverage(connection, ACCOUNT, ("first", "second", "other"), CLOCK)
        connection.execute("UPDATE account_messages SET sent_at=? WHERE message_id='early'",
                           ((CLOCK - timedelta(hours=1)).isoformat(),))
    rng = random.Random(3017)
    count = over = intervals = rebuilds = 0
    boundaries = ["rewind", "reset", "recreate", "restore"] * 3
    rng.shuffle(boundaries)
    for sequence in range(12):
        snapshots = [_question_snapshot(database)]
        operations = ["append", "edit", "move", "display", "delete", "coverage", "unknown_removal"] * 3
        rng.shuffle(operations)
        boundary = boundaries[sequence]
        operations.insert(rng.randrange(1, len(operations)), boundary)
        transient = f"temporary-{sequence}"
        with database.transaction() as connection:
            _chat(connection, transient)
            _message(connection, transient, f"message-{sequence}")
        after = _question_snapshot(database)
        over += _assert_question_interval(database, snapshots[-1], after)
        snapshots.append(after)
        intervals += 1
        for tick, operation in enumerate(operations):
            message = f"new-{sequence}-{tick}"
            if operation == boundary:
                start = snapshots[-1][0]
                if operation == "reset":
                    HistoryRepository(database).reset()
                    _setup(database)
                    with database.transaction() as connection:
                        _chat(connection, transient)
                        _message(connection, transient, f"message-{sequence}")
                elif operation == "recreate":
                    with database.transaction() as connection:
                        connection.execute("DELETE FROM account_heads")
                        connection.execute("UPDATE account_chats SET display_name=?", (message,))
                        _head(connection, start[1])
                elif operation == "rewind":
                    with database.transaction() as connection:
                        connection.execute("UPDATE account_heads SET canonical_revision=?", (rng.randrange(start[1]),))
                else:
                    backup = tmp_path / f"snapshot-{sequence}.backup"
                    backup_canonical_database(database, backup)
                    restore_canonical_with_deletion_barriers(backup, database.path, now=CLOCK)
                after = _question_snapshot(database)
                assert after[0][0] != start[0]
                over += _assert_question_interval(database, snapshots[-1], after)
                snapshots = [after]
                rebuilds += 1
                count += 1
                intervals += 1
                continue
            with database.transaction() as connection:
                if operation == "append":
                    _message(connection, rng.choice(("first", "second", transient)), message)
                elif operation == "edit":
                    connection.execute("UPDATE account_messages SET text=? WHERE creator_account_id=? AND message_id=?",
                                       (message, ACCOUNT, f"message-{sequence}"))
                elif operation == "move":
                    connection.execute("UPDATE account_messages SET chat_id=? WHERE creator_account_id=? AND message_id=?",
                                       (rng.choice(("first", "second", transient)), ACCOUNT, f"message-{sequence}"))
                elif operation == "display":
                    connection.execute("UPDATE account_chats SET display_name=? WHERE creator_account_id=? AND chat_id=?",
                                       (message, ACCOUNT, rng.choice(("first", "second", transient))))
                elif operation == "delete":
                    connection.execute("""DELETE FROM account_messages WHERE creator_account_id=? AND message_id=
                        (SELECT message_id FROM account_messages WHERE creator_account_id=? AND message_id LIKE 'new-%'
                         ORDER BY message_id LIMIT 1)""", (ACCOUNT, ACCOUNT))
                elif operation == "coverage":
                    connection.execute("""INSERT INTO account_coverage_heads(creator_account_id,active_generation_id,updated_at)
                        VALUES (?,?,?) ON CONFLICT(creator_account_id) DO UPDATE SET active_generation_id=excluded.active_generation_id""",
                        (ACCOUNT, message, NOW))
                    connection.execute("""INSERT INTO coverage_generations(creator_account_id,generation_id,authorization_revision,as_of,state)
                        VALUES (?,?,'auth',?,'partial')""", (ACCOUNT, message, NOW))
                else:
                    CreatorVaultRetention._record_barrier(connection, ACCOUNT, "message", message, "probe", CLOCK)
            after = _question_snapshot(database)
            if snapshots[-1][0] != after[0]:
                over += _assert_question_interval(database, snapshots[-1], after)
                over += _assert_question_interval(database, rng.choice(snapshots), after)
                snapshots.append(after)
                intervals += 2
            else:
                assert snapshots[-1] == after
            count += 1
        before = snapshots[-1]
        CreatorVaultRetention(database, clock=lambda: CLOCK).delete_conversation(ACCOUNT, transient)
        after = _question_snapshot(database)
        over += _assert_question_interval(database, before, after)
        over += _assert_question_interval(database, rng.choice(snapshots), after)
        intervals += 2
    print(f"sequences=12 mutations={count + 24} intervals={intervals} rebuilds={rebuilds} misses=0 over_reports={over}")


def _head(connection, revision=10):
    connection.execute("INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES (?,?,?)",
                       (ACCOUNT, revision, NOW))


def _position(connection, account=ACCOUNT):
    position, scopes = read_canonical_changes(connection, account, None)
    assert scopes is None
    return position


def _restart(connection, previous, account=ACCOUNT):
    current, scopes = read_canonical_changes(connection, account, previous)
    assert current[0] and current[0] != previous[0] and scopes is None
    assert current == _position(connection, account)
    return current


def test_location_cleanup_is_bounded_and_preserves_chat_changes(database):
    _setup(database)
    with database.transaction() as db:
        start = _position(db)
        for i in range(135):
            _message(db, "first", f"batch-{i}")
        db.execute("DELETE FROM account_messages WHERE message_id='old'")
    with database.transaction() as db:
        db.execute("UPDATE account_chats SET display_name='renamed' WHERE chat_id='first'")
    with database.read() as db:
        before, changes = read_canonical_changes(db, ACCOUNT, start)
        assert changes == {("conversation", "first"), ("conversation", "second")}
        newest = db.execute("SELECT max(revision) FROM canonical_change_record WHERE scope_key='first'").fetchone()[0]

    def locations(db):
        return db.execute("SELECT count(*) FROM canonical_change_record WHERE locator!=''").fetchone()[0]

    advance = "UPDATE account_heads SET canonical_revision=canonical_revision+20000 WHERE creator_account_id=?"
    with pytest.raises(RuntimeError, match="rollback"):
        with database.transaction() as db:
            total = locations(db)
            db.execute("INSERT INTO canonical_change_requests VALUES (?,'conversation','second')", (ACCOUNT,))
            db.execute(advance, (ACCOUNT,))
            finish_canonical_change_record(db)
            assert locations(db) == total - 64
            raise RuntimeError("rollback")
    with database.transaction() as db:
        assert _position(db) == before and locations(db) == total
        # A writer can touch a chat and a location before advancing the head.
        _message(db, "other", "new")
        db.execute("UPDATE account_chats SET display_name='later' WHERE chat_id='second'")
        db.execute(advance, (ACCOUNT,))
        db.execute("UPDATE account_heads SET canonical_revision=canonical_revision+1")
    with database.read() as db:
        assert locations(db) == total + 1 - 64
    for _ in range(2):
        with database.transaction() as db:
            db.execute("INSERT INTO canonical_change_requests VALUES (?,'conversation','other')", (ACCOUNT,))
            db.execute("UPDATE account_heads SET canonical_revision=canonical_revision+1")
    with database.read() as db:
        assert locations(db) == 1
        assert db.execute("SELECT revision FROM canonical_change_record WHERE scope_key='first'").fetchone()[0] == newest
        assert read_canonical_changes(db, ACCOUNT, start)[1] == changes | {("conversation", "other")}
        assert read_canonical_changes(db, ACCOUNT, before)[1] == {("conversation", "second"), ("conversation", "other")}


def test_location_history_keeps_up_with_repeated_large_commits(database):
    _setup(database)
    for batch in range(5):
        with database.transaction() as db:
            for index in range(127):
                _message(db, "first", f"batch-{batch}-{index}")
                if index == 1:  # More messages can arrive after the writer advances its head.
                    db.execute("UPDATE account_heads SET canonical_revision=canonical_revision+20000 WHERE creator_account_id=?",
                               (ACCOUNT,))
        with database.read() as db:
            assert db.execute("SELECT count(*) FROM canonical_change_record WHERE locator!=''").fetchone()[0] == 127


def test_rewind_then_reuse_of_revision_preserves_only_the_new_epoch(database):
    _setup(database)
    with database.transaction() as db:
        db.execute("UPDATE account_heads SET canonical_revision=20001")
        old = _position(db)
        mark = db.execute("SELECT mark FROM canonical_revision_marks WHERE revision=20001").fetchone()[0]
        db.execute("UPDATE account_heads SET canonical_revision=1")
        rewind = _restart(db, old)
        assert [row[0] for row in db.execute("SELECT revision FROM canonical_revision_marks")] == [1]
        _message(db, "other", "new")
        db.execute("UPDATE account_heads SET canonical_revision=20001")
    with database.read() as db:
        assert read_canonical_changes(db, ACCOUNT, rewind)[1] == {("conversation", "other")}
        assert db.execute("SELECT mark FROM canonical_revision_marks WHERE revision=20001").fetchone()[0] != mark
        assert read_canonical_changes(db, ACCOUNT, old)[1] is None


def test_restored_epoch_keeps_only_its_current_mark(database):
    _setup(database)
    with database.transaction() as db:
        db.execute("UPDATE account_heads SET canonical_revision=3")
        previous = _position(db)
        mark = db.execute("SELECT mark FROM canonical_revision_marks WHERE revision=3").fetchone()[0]
        finish_canonical_change_record(db, restored=True)
    with database.read() as db:
        assert _restart(db, previous)[1] == 3
        assert dict(db.execute("SELECT revision,mark FROM canonical_revision_marks")) == {3: mark}
        assert not db.execute("SELECT 1 FROM canonical_change_record").fetchone()
    with database.transaction() as db:
        db.execute("DELETE FROM account_heads")
        assert not db.execute("SELECT 1 FROM canonical_revision_marks").fetchone()


def test_head_gap_requires_full_verification(database):
    with database.transaction() as connection:
        _head(connection)
        _chat(connection, "first")
        _message(connection, "first", "one")
    with database.read_snapshot() as connection:
        before = _position(connection)
        prior = _conversation_digests(connection)
    with database.transaction() as connection:
        connection.execute("DELETE FROM account_heads")
        connection.execute("UPDATE account_chats SET display_name='edited'")
        _head(connection, 11)
    with database.read_snapshot() as connection:
        assert prior != _conversation_digests(connection)
        assert _restart(connection, before)[1] == 11
        assert not connection.execute("SELECT 1 FROM canonical_change_record").fetchone()


def test_reset_reingestion_requires_full_verification(database):
    repo = SimpleNamespace(history=HistoryRepository(database))

    def seed():
        return commit_seed(repo, chats=[chat("first"), chat("second")], account_id=ACCOUNT)

    def delta(key, seq, where):
        commit_message_delta(repo, key, sequence=seq, origin="passive",
                             message=raw_message(f"d{seq}", where) | {"sent_at": NOW})

    delta(seed(), 1, "first")
    with database.read_snapshot() as connection:
        before = _position(connection)
        prior = _conversation_digests(connection)
    repo.history.reset()
    with database.read_snapshot() as connection:
        erased = _restart(connection, before)
        assert erased[1] is None
        assert not connection.execute("SELECT 1 FROM canonical_change_record").fetchone()
    key = seed()
    with database.read_snapshot() as connection:
        reseed = _restart(connection, erased)
        assert reseed[1] == 1
    for seq in (1, 2):
        delta(key, seq, "second")
        with database.read_snapshot() as connection:
            assert _stamps(connection, (reseed[0], seq)) == {("conversation", "second")}
    with database.read_snapshot() as connection:
        assert prior["first"] != _conversation_digests(connection)["first"]
        assert _restart(connection, before) == (reseed[0], 3)


def test_reset_account_stamp_in_new_range(database):
    with database.transaction() as connection:
        _head(connection)
    with database.read_snapshot() as connection:
        before = _position(connection)
    HistoryRepository(database).reset()
    with database.transaction() as connection:
        seed_activity_inbox(connection, ACCOUNT, CLOCK)
    chats = ("orchard", "harbor", "meadow", "uncovered")
    with database.read_snapshot() as connection:
        reseed = _position(connection)
        assert _activity(connection, chats)["harbor"].coverage == "complete"
    CreatorVaultRetention(database, clock=lambda: CLOCK).delete_message(ACCOUNT, "absent")
    with database.read_snapshot() as connection:
        assert _activity(connection, chats)["harbor"].coverage == "partial"
        assert read_canonical_changes(connection, ACCOUNT, reseed) == ((reseed[0], 2), {("account", "")})
        assert _restart(connection, before) == (reseed[0], 2)


@pytest.mark.parametrize("legacy", [False, True])
def test_pre_upgrade_removal_requires_full_verification(legacy):
    from app.persistence.migrations import CANONICAL_MIGRATIONS_DIR, _read_migrations, resolve_migration_catalog

    with closing(open_encrypted_sqlite(":memory:", bytes(32), canonical=True)) as connection:
        database = _MeasuredStore(connection, 8)
        ninth = (_read_migrations(CANONICAL_MIGRATIONS_DIR / "legacy_analytics_v9")[0]
                 if legacy else load_migration_catalog()[8])
        MigrationRunner._apply(connection, ninth)
        catalog = resolve_migration_catalog(connection)
        for migration in catalog[9:29]:
            MigrationRunner._apply(connection, migration)
        with database.transaction():
            _head(connection)
            for key in ("first", "second"):
                _chat(connection, key, key)
                _message(connection, key, key)
        CreatorVaultRetention(database, clock=lambda: CLOCK).delete_conversation(ACCOUNT, "first")
        tables = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name<>'schema_migrations'")]

        def contents():
            return {table: list(map(tuple, connection.execute(f'SELECT * FROM "{table}"'))) for table in tables}

        prior = contents()
        connection.execute("PRAGMA recursive_triggers=ON")
        MigrationRunner._apply(connection, catalog[29])
        database.version = 30
        assert contents() == prior
        assert set(_conversation_digests(connection)) == {"second"}
        position = _restart(connection, (None, 10))
        assert position[1] == 11
        assert not connection.execute("SELECT 1 FROM canonical_change_record").fetchone()
        with database.transaction():
            connection.execute("UPDATE account_chats SET display_name='edited'")
        assert _stamps(connection, position) == {("conversation", "second")}


def test_pending_direct_commit_refused(database):
    with database.transaction() as connection:
        _head(connection)
        _chat(connection, "first")
        _chat(connection, "second")
    with closing(database.connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("UPDATE account_chats SET display_name='edited' WHERE chat_id='first'")
        assert HistoryRepository._canonical_revision(connection, ACCOUNT, NOW) == 11
        with pytest.raises(sqlite_api.IntegrityError, match="FOREIGN KEY"):
            connection.commit()
        connection.rollback()
    with database.read_snapshot() as connection:
        assert _revision(connection) == 10
        assert not connection.execute("SELECT 1 FROM account_chats WHERE display_name='edited'").fetchone()
        previous = _position(connection)
    for chat_id in ("second", "first"):
        with database.transaction() as connection:
            connection.execute("UPDATE account_chats SET display_name='later' WHERE chat_id=?", (chat_id,))
    with database.read_snapshot() as connection:
        assert _stamps(connection, previous) == {("conversation", "second"), ("conversation", "first")}


@pytest.mark.parametrize("barrier,expected", [("nonwild", (1, 1)), ("*", (0, 0))])
def test_restore_account_barrier_requires_wildcard(database, tmp_path, barrier, expected):
    with database.transaction() as connection:
        _head(connection)
        _chat(connection, "first")
        _message(connection, "first", "one")
    backup = tmp_path / "synthetic.backup"
    backup_canonical_database(database, backup)
    with database.transaction() as connection:
        connection.execute("""INSERT INTO deletion_barriers(creator_account_id,scope_kind,scope_key,
            deletion_revision,deleted_at,provenance) VALUES (?,'account',?,1,?,'fixture')""", (ACCOUNT, barrier, NOW))
    restore_canonical_with_deletion_barriers(backup, database.path, now=CLOCK)
    with database.read_snapshot() as connection:
        assert tuple(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                     for table in ("account_chats", "account_messages")) == expected


def test_epochs_never_reused_and_rewind_clears_stamps(database):
    seen = set()
    for _ in range(5):
        with database.transaction() as connection:
            _head(connection)
            _chat(connection, "first")
        with database.read_snapshot() as connection:
            before = _position(connection)
            assert before[0] and before[0] not in seen
            seen.add(before[0])
        with database.transaction() as connection:
            connection.execute("UPDATE account_heads SET canonical_revision=1")
        with database.read_snapshot() as connection:
            rewind = _restart(connection, before)
            assert not connection.execute("SELECT 1 FROM canonical_change_record").fetchone()
            assert rewind[0] not in seen
            seen.add(rewind[0])
            assert read_canonical_changes(connection, ACCOUNT, (rewind[0], 10)) == (rewind, None)
        with database.transaction() as connection:
            _message(connection, "first", "one")
        with database.read_snapshot() as connection:
            assert _stamps(connection, rewind) == {("conversation", "first")}
        HistoryRepository(database).reset()
        with database.transaction() as connection:
            erased = _restart(connection, rewind)
            assert erased[0] not in seen
            seen.add(erased[0])
            assert not connection.execute("SELECT 1 FROM canonical_change_record").fetchone()
            connection.execute("DELETE FROM canonical_change_epochs")
    assert len(seen) == 15


def test_head_move_restarts_both_accounts(database):
    with database.transaction() as connection:
        _head(connection)
        _chat(connection, "first")
        other_id = ACCOUNT + "-other"
        connection.execute("INSERT INTO account_heads(creator_account_id,updated_at) VALUES (?,?)", (other_id, NOW))
        connection.execute("DELETE FROM account_heads WHERE creator_account_id=?", (other_id,))
    with database.read_snapshot() as connection:
        before, other = _position(connection), _position(connection, other_id)
    with database.transaction() as connection:
        connection.execute("UPDATE account_heads SET creator_account_id=?", (other_id,))
    with database.read_snapshot() as connection:
        assert _restart(connection, before)[1] is None
        assert _restart(connection, other, other_id)[1] == 10
        assert not connection.execute("SELECT 1 FROM canonical_change_record").fetchone()


def test_change_record_product_writers(database, tmp_path):
    _setup(database)
    history = HistoryRepository(database)
    retention = CreatorVaultRetention(database, clock=lambda: CLOCK)
    repositories = SimpleNamespace(history=history)
    seeded = raw_message("ingest-message", "ingest-chat") | {"sent_at": NOW}
    key, commit = stage_snapshot(repositories, chats=[chat("ingest-chat")], messages=[seeded], account_id=ACCOUNT)
    before = _hashes(database)
    assert history.commit_snapshot(key, commit).status == "accepted"
    _assert_interval(database, before, _hashes(database))

    sequence = 0

    def delta(change):
        nonlocal sequence
        sequence += 1
        payload = envelope("ingest.delta", {
            **identity(key.agent_stream_id, account_id=ACCOUNT), "event_id": str(uuid4()),
            "source_seq": sequence, "acquisition_origin": "passive", "change": change,
        })
        assert history.commit_delta(key, payload).status == "accepted"

    with database.transaction() as connection:
        _chat(connection, "remove-fan-chat", "remove-fan")
        connection.execute("""INSERT INTO account_messages(creator_account_id,message_id,chat_id,sender_platform_user_id,
            text,sent_at,direction,content_hash,winning_stream_epoch,winning_source_seq,updated_at)
            VALUES (?,'remove-fan-message','remove-fan-chat','remove-fan','body',?,'inbound','hash',1,1,?)""",
            (ACCOUNT, NOW, NOW))
    operations = [
        lambda: delta({"type": "chat.upsert", "chat": chat("ingest-chat") | {"display_name": "changed", "updated_at": NOW}}),
        lambda: delta({"type": "message.upsert", "message": raw_message("added", "ingest-chat") | {"sent_at": NOW}}),
        lambda: delta({"type": "message.delete", "chat_id": "ingest-chat", "message_id": "ingest-message"}),
        lambda: retention.delete_participant(ACCOUNT, "remove-fan"),
        lambda: retention.enforce(ACCOUNT),
    ]
    random.Random(30).shuffle(operations)
    for action in operations:
        before = _hashes(database)
        action()
        _assert_interval(database, before, _hashes(database))

    retention.set_policy(ACCOUNT, "finite", finite_horizon_days=90, creator_action_ref="enable")
    before = _hashes(database)
    retention.import_message(ACCOUNT, action_ref="import", conversation=chat("import-chat"),
                             message=raw_message("imported", "import-chat") | {"sent_at": NOW})
    _assert_interval(database, before, _hashes(database))

    backup = tmp_path / "restore-probe.backup"
    backup_canonical_database(database, backup)
    with database.read() as connection:
        incarnation = connection.execute("SELECT restore_incarnation FROM knowledge_store_identity").fetchone()[0]
    before_restore = _hashes(database)
    retention.delete_message(ACCOUNT, "imported")
    before = _hashes(database)
    restore_canonical_with_deletion_barriers(backup, database.path, now=CLOCK)
    after = _hashes(database)
    assert after[1] == before[1] != before_restore[1]
    assert after[0][1] == before[0][1]
    with database.read() as connection:
        assert connection.execute("SELECT restore_incarnation FROM knowledge_store_identity").fetchone()[0] != incarnation
        assert _restart(connection, before[0]) == after[0]
        assert not connection.execute("SELECT 1 FROM canonical_change_record").fetchone()


def _named_actions(table, event, connection):
    def sql(statement):
        connection.execute(statement, {"account": ACCOUNT, "at": NOW})

    generation = """INSERT INTO coverage_generations(creator_account_id,generation_id,authorization_revision,as_of,state)
                    VALUES (:account,'active','auth',:at,'partial')"""
    head = """INSERT INTO account_coverage_heads(creator_account_id,active_generation_id,updated_at)
              VALUES (:account,'active',:at)"""
    member = """INSERT INTO coverage_members(creator_account_id,generation_id,conversation_id,history_started_at)
                VALUES (:account,'active','first',:at)"""
    scopes = {
        "entity_tombstones": (
            """INSERT INTO entity_tombstones(creator_account_id,entity_kind,entity_id,chat_id,stream_epoch,source_seq,deleted_at)
               VALUES (:account,'message','early','first',1,1,:at)""",
            "UPDATE entity_tombstones SET entity_id='old',chat_id='second' WHERE creator_account_id=:account",
        ),
        "deletion_barriers": (
            """INSERT INTO deletion_barriers(creator_account_id,scope_kind,scope_key,deletion_revision,deleted_at,provenance)
               VALUES (:account,'message','early',1,:at,'probe')""",
            "UPDATE deletion_barriers SET scope_key='old',deletion_revision=2 WHERE creator_account_id=:account",
        ),
        "participant_deletion_chat_scopes": (
            """INSERT INTO participant_deletion_chat_scopes(creator_account_id,participant_scope_key,chat_id,deletion_revision,deleted_at)
               VALUES (:account,'fan',:chat,1,:at)""",
            "UPDATE participant_deletion_chat_scopes SET chat_id='second' WHERE creator_account_id=:account",
        ),
        "coverage_members": (member, "UPDATE coverage_members SET conversation_id='second' WHERE creator_account_id=:account"),
        "coverage_generations": (generation, "UPDATE coverage_generations SET state='complete' WHERE creator_account_id=:account"),
        "account_coverage_heads": (head, "UPDATE account_coverage_heads SET active_generation_id=NULL WHERE creator_account_id=:account"),
    }
    if table in scopes:
        if table in {"coverage_members", "coverage_generations"}:
            sql(head)
        if table in {"coverage_members", "account_coverage_heads"}:
            sql(generation)
        insert, update = scopes[table]
        if event != "insert":
            connection.execute(insert, {"account": ACCOUNT, "at": NOW, "chat": "first"})
        if (table, event) == ("participant_deletion_chat_scopes", "delete"):
            sql("""INSERT INTO account_chats(creator_account_id,chat_id,record_kind,platform_user_id,
                   content_hash,winning_stream_epoch,winning_source_seq,updated_at,lifecycle_origin,lifecycle_started_at)
                   VALUES (:account,'first','full','fan','hash',1,1,:at,'creator_import',:at)""")
            sql("""INSERT INTO account_messages(creator_account_id,message_id,chat_id,sender_platform_user_id,
                   text,sent_at,direction,content_hash,winning_stream_epoch,winning_source_seq,updated_at,
                   lifecycle_origin,lifecycle_started_at)
                   VALUES (:account,'early','first','fan','body',:at,'inbound','hash',1,1,:at,'creator_import',:at)""")
        actions = {"insert": insert, "update": update, "delete": f"DELETE FROM {table} WHERE creator_account_id=:account"}
        return lambda db: db.execute(actions[event], {"account": ACCOUNT, "at": NOW, "chat": "absent"})

    actions = {
        "account_heads": {
            "insert": "INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES (:account,1,:at)",
            "update": "UPDATE account_heads SET creator_account_id='moved-account' WHERE creator_account_id=:account",
            "delete": "DELETE FROM account_heads WHERE creator_account_id=:account",
        },
        "account_chats": {
            "insert": lambda db: _chat(db, "new-chat"),
            "update": "UPDATE account_chats SET display_name='changed' WHERE creator_account_id=:account AND chat_id='first'",
            "delete": "DELETE FROM account_chats WHERE creator_account_id=:account AND chat_id='other'",
        },
        "account_messages": {
            "insert": lambda db: _message(db, "first", "new-message"),
            "update": "UPDATE account_messages SET chat_id='second' WHERE creator_account_id=:account AND message_id='early'",
            "delete": "DELETE FROM account_messages WHERE creator_account_id=:account AND message_id='early'",
        },
    }[table][event]
    if callable(actions):
        return actions
    return lambda db: db.execute(actions, {"account": ACCOUNT, "at": NOW})


@pytest.mark.parametrize("table,event", [
    (table, event)
    for table in (
        "account_heads", "account_chats", "account_messages", "entity_tombstones", "deletion_barriers",
        "participant_deletion_chat_scopes", "account_coverage_heads", "coverage_generations", "coverage_members",
    )
    for event in ("insert", "update", "delete")
] + [("requests", "insert")])
def test_each_change_trigger_differential(database, table, event):
    if (table, event) == ("account_heads", "insert"):
        with database.transaction() as connection:
            _chat(connection, "first")
    else:
        _setup(database)
    with database.transaction() as connection:
        mutate = _named_actions("account_messages" if table == "requests" else table, event, connection)
    before = _hashes(database, evidence=True)
    name = "canonical_change_queue" if table == "requests" else f"canonical_change_{table}_{event}"
    original = None
    if os.getenv("FLAT1_DROP_CHANGE_TRIGGER") == "1":
        with database.transaction() as connection:
            original = connection.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]
            connection.execute(f"DROP TRIGGER {name}")
            if table == "requests":
                connection.execute(f"CREATE TRIGGER {name} INSTEAD OF INSERT ON canonical_change_requests BEGIN SELECT 1; END")
    try:
        with database.transaction() as connection:
            mutate(connection)
        after = _hashes(database, evidence=True)
        if (table, event) == ("participant_deletion_chat_scopes", "insert"):
            # Existing insert logic scrubs a live conversation. Its deletion has its own stamp.
            assert _record(database, before[0]) == {("conversation", "absent")}
        elif table == "account_heads":
            with database.read_snapshot() as connection:
                assert _restart(connection, before[0]) == after[0]
        elif table in {"account_coverage_heads", "coverage_generations"}:
            assert before[1] != after[1]
            assert ("account", "") in _record(database, before[0])
        else:
            assert before[1] != after[1], "control must change source content or eligibility"
            _assert_interval(database, before, after)
    finally:
        if original is not None:
            with database.transaction() as connection:
                connection.execute(f"DROP TRIGGER IF EXISTS {name}")
                connection.execute(original)
                restored = connection.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]
                assert hashlib.sha256(restored.encode()).digest() == hashlib.sha256(original.encode()).digest()


def test_change_record_rollback(database):
    _setup(database)
    before = _hashes(database)
    with database.transaction() as connection:
        HistoryRepository._ensure_account(connection, ACCOUNT, NOW)
    assert _hashes(database) == before
    with pytest.raises(RuntimeError, match="rollback probe"):
        with database.transaction() as connection:
            _chat(connection, "rolled-back")
            _message(connection, "first", "rolled-back")
            raise RuntimeError("rollback probe")
    assert _hashes(database) == before
    assert _record(database, before[0]) == set()


def test_displacing_message_insert_rolls_back_without_stamp(database):
    _setup(database)
    before = _hashes(database)
    with pytest.raises(sqlite_api.IntegrityError, match="source_displacing_insert"), database.transaction() as connection:
        connection.execute("""INSERT OR REPLACE INTO account_messages(
            creator_account_id,message_id,chat_id,sender_platform_user_id,text,sent_at,direction,
            content_hash,winning_stream_epoch,winning_source_seq,updated_at)
            VALUES (?,'early','second','fan','replacement',?,'inbound','hash',1,2,?)""", (ACCOUNT, NOW, NOW))
    assert _hashes(database) == before
    assert _record(database, before[0]) == set()


def test_change_record_trigger_definition_is_pinned(database):
    name = "canonical_change_account_messages_insert"
    with database.transaction() as connection:
        connection.execute(f"DROP TRIGGER IF EXISTS {name}")
        connection.execute(f"CREATE TRIGGER {name} AFTER INSERT ON account_messages BEGIN SELECT 1; END")
    with closing(database.connect()) as connection:
        with pytest.raises(MigrationChecksumError, match="change record"):
            MigrationRunner.inspect_lineage(connection)


def test_change_record_connection_options(database, tmp_path):
    with database.read() as connection, closing(database.open_detached(tmp_path / "copy.sqlite3")) as detached:
        for db in (connection, detached):
            assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert db.execute("PRAGMA recursive_triggers").fetchone()[0] == 1


def _activity(connection, chats, *, kind="participant_activity_decline.v1"):
    budget = SimpleNamespace(check=lambda: None, consume=lambda *_: None,
                             limits=SimpleNamespace(max_records=10000), records_examined=0)
    plan = QuestionPlan(question=kind, timezone="UTC",
                        start=CLOCK - timedelta(days=14), end=CLOCK, cutoff=CLOCK, filters={})
    question = SimpleNamespace(plan=plan, cutoff=CLOCK, selection_clipped_by_retention=False,
                               retention_cutoff_exclusive=historical_retention_cutoff(CLOCK))
    ids_by_ref = {conversation_ref(ACCOUNT, chat_id): chat_id for chat_id in chats}
    scope = FullScanQuestionScope(connection, ACCOUNT, budget)
    return {ids_by_ref[row.conversation_ref]: row for row in scope.conversations(question, budget)}


def _revision(connection):
    return connection.execute("SELECT canonical_revision FROM account_heads WHERE creator_account_id=?",
                              (ACCOUNT,)).fetchone()[0]


def _stamps(connection, previous):
    current, scopes = read_canonical_changes(connection, ACCOUNT, previous)
    assert current == (previous[0], _revision(connection)) and scopes is not None
    return scopes


@pytest.mark.parametrize("case", [
    "delete", "retention", "unknown", "unlocated_time", "known_time", "locate",
    "known_fallback", "remove_fallback", "add_fallback",
])
def test_removal_gap_scope(database, case):
    retention = CreatorVaultRetention(database, clock=lambda: CLOCK)
    with database.transaction() as connection:
        seed_activity_inbox(connection, ACCOUNT, CLOCK)
        if case == "retention":
            _message(connection, "meadow", "expired", at=(CLOCK - timedelta(days=100)).isoformat())
        if case in {"unlocated_time", "known_time", "locate", "known_fallback", "remove_fallback"}:
            at = CLOCK if case in {"locate", "remove_fallback"} else CLOCK - timedelta(days=15)
            located = case in {"known_time", "known_fallback", "remove_fallback"}
            connection.execute("""INSERT INTO entity_tombstones(creator_account_id,entity_kind,entity_id,chat_id,
                stream_epoch,source_seq,deleted_at) VALUES (?,'message','gone',?,1,1,?)""",
                (ACCOUNT, "harbor" if located else None, at.isoformat()))
    if case in {"remove_fallback", "add_fallback"}:
        retention.delete_message(ACCOUNT, "gone")
    chats = ("orchard", "harbor", "meadow", "uncovered")
    with database.read_snapshot() as connection:
        previous = _position(connection)
        before = _activity(connection, chats)
    if case in {"delete", "unknown", "known_fallback"}:
        retention.delete_message(ACCOUNT, {"delete": "meadow-0", "unknown": "unknown-id", "known_fallback": "gone"}[case])
    elif case == "retention":
        assert retention.enforce(ACCOUNT) == ["expired"]
    else:
        with database.transaction() as connection:
            if case == "locate":
                _message(connection, "orchard", "gone")
            elif case == "remove_fallback":
                connection.execute("DELETE FROM entity_tombstones WHERE creator_account_id=? AND entity_id='gone'", (ACCOUNT,))
            elif case == "add_fallback":
                connection.execute("""INSERT INTO entity_tombstones(creator_account_id,entity_kind,entity_id,chat_id,
                    stream_epoch,source_seq,deleted_at) VALUES (?,'message','gone','harbor',1,1,?)""", (ACCOUNT, NOW))
            else:
                connection.execute("UPDATE entity_tombstones SET deleted_at=? WHERE creator_account_id=?", (NOW, ACCOUNT))
            HistoryRepository._canonical_revision(connection, ACCOUNT, NOW)
    with database.read_snapshot() as connection:
        after = _activity(connection, chats)
        recorded = _stamps(connection, previous)
    observer = "orchard" if case in {"remove_fallback", "add_fallback"} else "harbor"
    assert before[observer].messages == after[observer].messages
    assert (before[observer].coverage, after[observer].coverage) == (
        ("partial", "complete") if case in {"locate", "add_fallback"} else ("complete", "partial")
    )
    expected = {
        "delete": {("conversation", "meadow"), ("account", "")},
        "retention": {("conversation", "meadow"), ("account", "")},
        "unknown": {("account", "")}, "unlocated_time": {("account", "")},
        "known_time": {("conversation", "harbor")},
        "locate": {("conversation", "orchard"), ("account", "")},
        "known_fallback": {("conversation", "harbor")},
        "remove_fallback": {("conversation", "harbor"), ("account", "")},
        "add_fallback": {("conversation", "harbor"), ("account", "")},
    }
    assert recorded == expected[case]


@pytest.mark.parametrize("operation, expected", [
    ("insert", {("conversation", "first")}),
    ("edit", {("conversation", "first")}),
    ("rename", {("conversation", "first")}),
    ("coverage", {("conversation", "first")}),
    ("unread_reason", {("conversation", "first")}),
    ("delete_message", {("conversation", "first"), ("account", "")}),
    ("retention", {("conversation", "second"), ("account", "")}),
    ("participant", {("conversation", "first"), ("conversation", "second"), ("conversation", "fan"), ("account", "")}),
    ("coverage_head", {("account", "")}),
])
def test_ordinary_write_exact_scopes(database, operation, expected):
    _setup(database)
    with database.transaction() as connection:
        seed_coverage(connection, ACCOUNT, ("first", "second"), CLOCK, generation="original")
        seed_coverage(connection, ACCOUNT, ("first", "second"), CLOCK, generation="next")
        if operation == "unread_reason":
            connection.execute("""UPDATE coverage_members SET head_reconciled_through=NULL
                                  WHERE generation_id='next' AND conversation_id='first'""")
        if operation == "rename":
            _message(connection, "second", "recent", at=(CLOCK - timedelta(days=1)).isoformat())
    with database.read_snapshot() as connection:
        previous = _position(connection)
        before = _activity(connection, ("first", "second", "other"))
        second_digest = _conversation_digests(connection)["second"]
    retention = CreatorVaultRetention(database, clock=lambda: CLOCK)
    if operation == "retention":
        assert retention.enforce(ACCOUNT) == ["old"]
    elif operation == "participant":
        retention.delete_participant(ACCOUNT, "fan")
    elif operation == "delete_message":
        retention.delete_message(ACCOUNT, "early")
    else:
        with database.transaction() as connection:
            if operation == "insert":
                _message(connection, "first", "new")
            elif operation == "edit":
                connection.execute("UPDATE account_messages SET text='revised' WHERE message_id='early'")
            elif operation == "rename":
                connection.execute("UPDATE account_chats SET display_name='revised' WHERE chat_id='first'")
            elif operation == "coverage":
                connection.execute("UPDATE coverage_members SET history_started_at=NULL WHERE generation_id='next' AND conversation_id='first'")
            elif operation == "unread_reason":
                connection.execute("""UPDATE coverage_members SET unread_reason='refused'
                                      WHERE generation_id='next' AND conversation_id='first'""")
            else:
                connection.execute("UPDATE account_coverage_heads SET active_generation_id='original'")
    with database.read_snapshot() as connection:
        assert _stamps(connection, previous) == expected
        if operation == "rename":
            assert _activity(connection, ("first", "second", "other"))["second"] == before["second"]
            assert _conversation_digests(connection)["second"] == second_digest


def test_repeated_ingest_delete_leaves_no_stamp(database):
    _setup(database)
    history = HistoryRepository(database)
    with database.transaction() as connection:
        assert history._delete_entity(connection, ACCOUNT, "message", "early", "first", 1, 2, None, NOW)
        history._canonical_revision(connection, ACCOUNT, NOW)
    with database.read_snapshot() as connection:
        previous = _position(connection)
    with database.transaction() as connection:
        assert not history._delete_entity(connection, ACCOUNT, "message", "early", "first", 1, 3, None,
                                          (CLOCK + timedelta(seconds=1)).isoformat())
    with database.read_snapshot() as connection:
        assert _revision(connection) == previous[1] and not _stamps(connection, previous)


class _MeasuredStore:
    def __init__(self, connection, version):
        self.connection = connection
        self.version = version
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(f"PRAGMA recursive_triggers={int(version >= 30)}")
        MigrationRunner._ensure_ledger(connection)
        for migration in load_migration_catalog()[:version]:
            MigrationRunner._apply(connection, migration)

    @contextmanager
    def transaction(self):
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield self.connection
            if self.version >= 30:
                finish_canonical_change_record(self.connection)
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise

    def deletion_transaction(self, _account):
        return self.transaction()


def _measure(connection, action):
    steps = 0

    def count():
        nonlocal steps
        steps += 1
        return 0

    changes = connection.total_changes
    connection.set_progress_handler(count, 1)
    try:
        action()
    finally:
        connection.set_progress_handler(None, 0)
    return steps, connection.total_changes - changes


def _writer_cost(size, operation, *, version=30):
    with closing(open_encrypted_sqlite(":memory:", bytes(32))) as connection:
        database = _MeasuredStore(connection, version)
        repo = SimpleNamespace(history=HistoryRepository(database))
        if operation in {"insert", "delete"}:
            key = commit_seed(repo, chats=[chat("first")], account_id=ACCOUNT)
            with database.transaction():
                if operation == "delete":
                    _message(connection, "first", "target")
                for index in range(size - 1):
                    _chat(connection, str(index), str(index))
            if operation == "insert":
                action = lambda: commit_message_delta(repo, key, sequence=1, origin="passive",
                                                      message=raw_message("added", "first") | {"sent_at": NOW})
            else:
                retention = CreatorVaultRetention(database, clock=lambda: CLOCK)
                action = lambda: retention.delete_message(ACCOUNT, "target")
        else:
            chats = [chat(str(index)) | {"platform_user_id": "same-fan"} for index in range(size)]
            commit_seed(repo, chats=chats, account_id=ACCOUNT)
            renamed = [row | {"display_name": "edited", "updated_at": NOW} for row in chats]
            key, frame = stage_snapshot(repo, chats=renamed, messages=[], account_id=ACCOUNT)

            def action():
                assert repo.history.commit_snapshot(key, frame).status == "accepted"

        previous = _position(connection) if version >= 30 else (None, _revision(connection))
        cost = _measure(connection, action)
        assert _revision(connection) == previous[1] + 1
        stamps = _stamps(connection, previous) if version >= 30 else set()
        return cost, stamps


@pytest.mark.parametrize("operation", ["insert", "delete"])
def test_pending_commit_cost_is_flat(operation):
    costs = [_writer_cost(size, operation)[0] for size in (1, 101, 1001)]
    assert len(set(costs)) == 1, costs


def test_shared_fan_snapshot_rename_is_linear():
    small, small_stamps = _writer_cost(100, "rename")
    large, large_stamps = _writer_cost(200, "rename")
    assert small_stamps == {("conversation", str(index)) for index in range(100)}
    assert large_stamps == {("conversation", str(index)) for index in range(200)}
    assert all(large_value < small_value * 2.2 for small_value, large_value in zip(small, large)), (small, large)


def _participant_replay_cost(size):
    with closing(open_encrypted_sqlite(":memory:", bytes(32))) as connection:
        database = _MeasuredStore(connection, len(load_migration_catalog()))
        retention = CreatorVaultRetention(database, clock=lambda: CLOCK)
        retention.set_policy(ACCOUNT, "finite", finite_horizon_days=90, creator_action_ref="enable")
        retention.delete_participant(ACCOUNT, "fan")
        at = (CLOCK + timedelta(days=1)).isoformat()
        with database.transaction():
            connection.execute("""INSERT INTO account_chats(creator_account_id,chat_id,record_kind,platform_user_id,
                 content_hash,winning_stream_epoch,winning_source_seq,updated_at,lifecycle_origin,lifecycle_started_at)
                 VALUES (?,'one','full','fan','hash',0,0,?,'creator_import',?)""", (ACCOUNT, at, at))
            connection.executemany("""INSERT INTO account_messages(creator_account_id,message_id,chat_id,
                 sender_platform_user_id,text,sent_at,direction,content_hash,winning_stream_epoch,winning_source_seq,
                 updated_at,lifecycle_origin,lifecycle_started_at)
                 VALUES (?,?,'one','fan','',?,'inbound','hash',0,0,?,'creator_import',?)""",
                 ((ACCOUNT, str(index), at, at, at) for index in range(size)))
            HistoryRepository._canonical_revision(connection, ACCOUNT, at)
        authority = retention_restore._read_authority(connection)
        # A first restore also clears one change stamp per inserted message
        # on current schemas. Measure the unchanged replay separately.
        stamps = connection.execute("SELECT count(*) FROM canonical_change_record").fetchone()[0]
        with database.transaction():
            _, changes = _measure(connection, lambda: retention_restore._merge_authority(connection, authority))
        assert changes <= stamps + 5
        assert connection.execute("SELECT count(*) FROM account_messages").fetchone()[0] == size
        with database.transaction():
            cost = _measure(connection, lambda: retention_restore._merge_authority(connection, authority))
        assert connection.execute("SELECT count(*) FROM account_messages").fetchone()[0] == size
        return cost


def test_unchanged_participant_barrier_replay_has_fixed_row_changes():
    small, large = [_participant_replay_cost(size) for size in (1, 1001)]
    assert small == large and large[1] <= 5, (small, large)


def test_canonical_maintenance_connection_options(database, tmp_path, monkeypatch):
    store = upgrade_lifecycle.UpgradeStore(database.path.name, "canonical", ROOT / "app/persistence/sql")
    with database.read() as connection:
        inspection = MigrationRunner.inspect_lineage(connection)
    snapshots = []
    original = upgrade_lifecycle.open_encrypted_sqlite

    def options(connection):
        return tuple(connection.execute(f"PRAGMA {pragma}").fetchone()[0]
                     for pragma in ("foreign_keys", "recursive_triggers"))

    def observe_snapshot(*args, **kwargs):
        opened = original(*args, **kwargs)
        snapshots.append(options(opened))
        return opened

    monkeypatch.setattr(upgrade_lifecycle, "open_encrypted_sqlite", observe_snapshot)
    upgrade_lifecycle._snapshot_database(tmp_path, store, tmp_path / "snapshot.sqlite3", inspection, lambda: False)
    observed = []

    def observe_migration(runner):
        with closing(runner.database.connect()) as connection:
            observed.append(options(connection))
        with closing(runner.database.open_detached(tmp_path / "migration-backup.sqlite3")) as connection:
            observed.append(options(connection))

    monkeypatch.setattr(MigrationRunner, "run", observe_migration)
    pending = SimpleNamespace(pending_versions=(30,))
    upgrade_lifecycle._run_pending(tmp_path, (store,), {store.filename: pending}, lambda: False, lambda *_: None)
    assert snapshots == [(1, 1)] * 3 and observed == [(1, 1)] * 2, (snapshots, observed)


def test_message_locations_follow_commit_revision_and_reset(database):
    _setup(database)
    with database.transaction() as db:
        from app.persistence.deletion_scope import retention_utc_us

        sql = query_canonical.removed_chats(db)
        args = dict(account=ACCOUNT, low=retention_utc_us(NOW), high=retention_utc_us(NOW))
        plans = [row[-1] for row in db.execute("EXPLAIN QUERY PLAN " + sql, args)]
        assert not list(db.execute(sql, args))
        assert any("account_messages_removed" in line for line in plans)
        original = dict(db.execute("SELECT message_id,rowid FROM account_messages"))
        revision = db.execute("SELECT canonical_revision FROM account_heads").fetchone()[0]
        db.execute("DELETE FROM account_messages WHERE message_id='early'")
        db.execute("UPDATE account_messages SET rowid=rowid+5 WHERE message_id='old'")
        _message(db, "first", "extra")
        inserted = db.execute("SELECT rowid FROM account_messages WHERE message_id='extra'").fetchone()[0]
    with database.read() as db:
        current = db.execute("SELECT canonical_revision FROM account_heads").fetchone()[0]
        assert current > revision
        assert dict(db.execute("SELECT locator,revision FROM canonical_change_record WHERE revision>? AND locator!='' ", (revision,))) == {
            original["early"]: current, original["old"]: current, original["old"] + 5: current, inserted: current,
        }
    with database.transaction() as db:
        db.execute("UPDATE account_heads SET canonical_revision=0")
        assert not db.execute("SELECT 1 FROM canonical_change_record").fetchone()
