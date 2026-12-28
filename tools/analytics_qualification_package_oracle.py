"""Compare packaged persisted analytics with a read-only canonical replay."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from dotenv import dotenv_values

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.database import checked_store_id
from app.analytics.message_analysis.position import RESULT_RETENTION, at_head, continues, read_heads, read_position
from app.analytics.message_analysis.read import MessageAnalysisUnavailable, read_message_analysis
from app.analytics.message_analysis.rows import MessageAnalyzer
from app.analytics.query_contracts import QuestionSnapshot, utc_instant
from app.analytics.query_reader import question_snapshot
from app.analytics.rebuild import ReadOnlyCanonicalDatabase, _file_identity, _safe_absolute_path
from app.analytics.source_tokens import SourceTokens, publication_cut
from app.persistence.database import ProjectionsSQLite
from app.persistence.migrations import load_migration_catalog, resolve_migration_catalog
from app.security.local_data_key import MASTER_KEY_FILENAME
from tools import analytics_qualification as q
from tools.analytics_qualification_fixture import check_row_integrity, expected_digests, stored_digests


_DIGESTS = ("rows_digest", "summary_digest", "canonical_content_digest")
_ACCOUNT = "synthetic-continuous-owner"


def _paths(inputs):
    if inputs.get("synthetic_account_id") != _ACCOUNT:
        raise ValueError("dedicated_synthetic_account_required")
    directory = _safe_absolute_path(inputs["data_directory"])
    runtime = _safe_absolute_path(inputs["runtime_directory"])
    if not directory.is_dir() or directory == runtime or runtime in directory.parents:
        raise ValueError("oracle_data_directory_invalid")
    configuration = _safe_absolute_path(directory / "runtime.env")
    if not configuration.is_file():
        raise ValueError("oracle_configuration_missing")
    values = {key.lower(): value for key, value in
              dotenv_values(configuration, interpolate=False).items()}
    paths = []
    for field in ("canonical_database_path", "analytics_projection_database_path"):
        value = values.get(field)
        if not value or not Path(value).is_absolute():
            raise ValueError("oracle_database_configuration_missing")
        path = _safe_absolute_path(value)
        if not path.is_relative_to(directory) or not path.is_file():
            raise ValueError("oracle_database_path_invalid")
        key = _safe_absolute_path(path.parent / MASTER_KEY_FILENAME)
        if not key.is_file():
            raise ValueError("oracle_existing_key_required")
        paths.append(path)
    if paths[0] == paths[1]:
        raise ValueError("oracle_database_paths_shared")
    return paths


@contextmanager
def _projection_snapshot(path):
    identity = _file_identity(path)
    database = ProjectionsSQLite(path, key_scope="analytics-projection")
    connection = database.open_detached(path, read_only=True, query_only=True)
    try:
        if identity != _file_identity(path):
            raise ValueError("oracle_projection_identity_changed")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN")
        yield connection
        if identity != _file_identity(_safe_absolute_path(path)):
            raise ValueError("oracle_projection_identity_changed")
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.close()


def _validate_projection_schema(connection):
    catalog = load_migration_catalog(Path(__file__).resolve().parents[1]
                                     / "app" / "analytics" / "sql")
    rows = connection.execute(
        "SELECT version,name,checksum FROM schema_migrations ORDER BY version"
    ).fetchall()
    if ([tuple(row) for row in rows] != [(m.version, m.name, m.checksum) for m in catalog]
            or connection.execute("PRAGMA user_version").fetchone()[0] != len(catalog)):
        raise ValueError("oracle_projection_schema_invalid")
    checked_store_id(connection)
    if connection.execute("PRAGMA quick_check").fetchall()[0][0] != "ok":
        raise ValueError("oracle_projection_integrity_invalid")


def message_digest(rows):
    """Hash sorted canonical message fields without retaining their content."""
    digest = hashlib.sha256(b"analytics-package-input.v1\0")
    count, previous = 0, None
    for row in rows:
        if (len(row) != 6 or any(not isinstance(row[index], str) for index in (0, 1, 3, 4, 5))
                or (row[2] is not None and not isinstance(row[2], str))
                or (previous is not None and row[0] <= previous)):
            raise ValueError("oracle_fixture_record_invalid")
        value = list(row)
        value[4] = utc_instant(value[4]).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        digest.update(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        digest.update(b"\n")
        previous = row[0]
        count += 1
    return count, digest.hexdigest()


def _fixture_content(connection, expected_messages):
    if expected_messages is None:
        return {"fixture_content_equal": None, "expected_message_count": None,
                "expected_messages_sha256": None, "actual_messages_sha256": None}
    expected_count, expected_digest = message_digest(expected_messages)
    rows = connection.execute(
        "SELECT message_id,chat_id,sender_platform_user_id,text,sent_at,direction "
        "FROM account_messages WHERE creator_account_id=? AND is_deleted=0 ORDER BY message_id",
        (_ACCOUNT,),
    )
    try:
        actual_count, actual_digest = message_digest(rows)
    finally:
        rows.close()
    if (expected_count, expected_digest) != (actual_count, actual_digest):
        raise ValueError("oracle_fixture_content_mismatch")
    return {"fixture_content_equal": True, "expected_message_count": expected_count,
            "expected_messages_sha256": expected_digest, "actual_messages_sha256": actual_digest}


@contextmanager
def _stores(inputs):
    canonical_path, projection_path = _paths(inputs)
    with ReadOnlyCanonicalDatabase(canonical_path) as canonical, _projection_snapshot(projection_path) as db:
        versions = (canonical.connection.execute("PRAGMA data_version").fetchone()[0],
                    db.execute("PRAGMA data_version").fetchone()[0])
        canonical.validate_schema()
        if (canonical.connection.execute("PRAGMA user_version").fetchone()[0]
                != len(resolve_migration_catalog(canonical.connection))):
            raise ValueError("oracle_canonical_schema_incomplete")
        if canonical.connection.execute(
            "SELECT 1 FROM account_heads WHERE creator_account_id<>? LIMIT 1", (_ACCOUNT,)
        ).fetchone() is not None:
            raise ValueError("oracle_dedicated_account_required")
        _validate_projection_schema(db)
        if db.execute("SELECT count(*) FROM message_analysis_accounts").fetchone()[0] != 1:
            raise ValueError("oracle_dedicated_account_required")
        yield canonical.connection, db
        canonical.verify_identity()
        canonical.connection.rollback()
        db.rollback()
        if (canonical.connection.total_changes != 0 or db.total_changes != 0
                or versions != (canonical.connection.execute("PRAGMA data_version").fetchone()[0],
                                db.execute("PRAGMA data_version").fetchone()[0])):
            raise ValueError("oracle_source_changed_during_verification")


def _ready_position(messages, db, snapshot):
    """Check all rows and deletion work, including work outside the question's date range."""
    head = read_heads(messages, _ACCOUNT).get(_ACCOUNT)
    position = read_position(db, _ACCOUNT)
    if head is None or head.revision != snapshot.source_revision:
        raise ValueError("oracle_snapshot_mismatch")
    if position is None or not at_head(position, head) or position["filling"] is not None:
        return None
    if (messages.execute("SELECT 1 FROM canonical_change_record WHERE creator_account_id=? "
                         "AND pending_from IS NOT NULL LIMIT 1", (_ACCOUNT,)).fetchone()
            or db.execute("SELECT 1 FROM message_analysis_missing LIMIT 1").fetchone()
            or db.execute("SELECT 1 FROM nlp_erasure_state WHERE phase!='complete' LIMIT 1").fetchone()):
        return None
    work = messages.execute("SELECT target_revision,completed_revision FROM derived_deletion_work "
                            "WHERE creator_account_id=?", (_ACCOUNT,)).fetchone()
    target, completed = work or (0, 0)
    cut = publication_cut(messages, _ACCOUNT)
    if cut is None or target != completed or completed != cut[-1]:
        return None
    return {"applied_revision": position["applied"], "completed_deletion_revision": completed}


def ready_position(inputs, snapshot):
    """Time an independent read of the progress markers before the full content replay."""
    observed = QuestionSnapshot.model_validate(snapshot)
    canonical, projection = _paths(inputs)
    with ReadOnlyCanonicalDatabase(canonical) as source, _projection_snapshot(projection) as db:
        position = _ready_position(source.connection, db, observed)
        source.verify_identity()
        return position


def closed_progress(inputs):
    """Observe the durable applied watermark after the process has joined."""
    with _stores(inputs) as (messages, db):
        head = read_heads(messages, _ACCOUNT).get(_ACCOUNT)
        position = read_position(db, _ACCOUNT)
        if (head is None or position is None or position["compared"] is not None
                or not continues(messages, position, head) or position["applied"] >= head.revision):
            raise ValueError("oracle_interrupted_catch_up_not_observed")
        # A watermark can lag even after all rows are written. Count both stores before a restart.
        check_row_integrity(db)
        stored = db.execute("SELECT count(*) FROM message_analysis WHERE account_no=?",
                            (position["account_no"],)).fetchone()[0]
        count = messages.execute("SELECT count(*) FROM account_messages "
                                 "WHERE creator_account_id=? AND is_deleted=0", (_ACCOUNT,)).fetchone()[0]
        return {"source_revision": head.revision, "applied_revision": position["applied"],
                "message_count": count, "stored_message_count": stored}


def _pinned(connection):
    # Reuse the read-only transaction whose identity and data version we check on exit.
    return SimpleNamespace(read_snapshot=lambda: nullcontext(connection))


def verify_package(inputs: dict, snapshot: dict, output_path: Path, previous_snapshot=None, *,
                   expected_messages=None, expected_conflicts=()) -> dict:
    """Compare the displayed snapshot and every persisted row against pinned source facts."""
    output = _safe_absolute_path(output_path)
    if output.is_relative_to(_safe_absolute_path(inputs["data_directory"])):
        raise ValueError("oracle_output_inside_data_directory")
    if output.is_relative_to(_safe_absolute_path(inputs["runtime_directory"])):
        raise ValueError("oracle_output_inside_runtime_directory")
    observed = QuestionSnapshot.model_validate(snapshot)
    previous = QuestionSnapshot.model_validate(previous_snapshot) if previous_snapshot else None
    now = datetime.now(timezone.utc)
    with _stores(inputs) as (messages, db):
        fixture_content = _fixture_content(messages, expected_messages)
        conflicts = [row[0] for row in messages.execute(
            "SELECT entity_id FROM entity_conflicts WHERE creator_account_id=? AND entity_kind='message' "
            "AND reason='stored_version_kept' ORDER BY entity_id", (_ACCOUNT,))]
        if conflicts != sorted(expected_conflicts):
            raise ValueError("oracle_conflicting_observations_mismatch")
        source = HistoryAnalyticsSource(connection=messages)
        token = SourceTokens().token(messages, _ACCOUNT)
        cut = publication_cut(messages, _ACCOUNT)
        try:
            with read_message_analysis(_pinned(db), _pinned(messages), _ACCOUNT, MessageAnalyzer(),
                                       expired_at=now - RESULT_RETENTION, admitted=lambda _: False) as state:
                if (token is None or token.revision != state.source_revision or cut is None
                        or state.heads["counting"] is not None):
                    raise ValueError("oracle_source_not_current")
                current, _ = question_snapshot(state, token, cut, None)
                if observed != current:
                    raise ValueError("oracle_snapshot_mismatch")
                position = _ready_position(messages, db, current)
                if position is None:
                    raise ValueError("oracle_source_not_current")
                actual = stored_digests(source, _ACCOUNT, state)
        except MessageAnalysisUnavailable as error:
            raise ValueError("oracle_source_not_current") from error
        expected = expected_digests(source, _ACCOUNT, now)
        if expected != actual or set(actual) != set(_DIGESTS):
            raise ValueError("oracle_independent_rebuild_mismatch")
        stale = None
        if previous is not None and previous != current:
            if (previous.account_ref != current.account_ref or previous.source_revision >= current.source_revision
                    or previous.source_snapshot_digest == current.source_snapshot_digest):
                raise ValueError("oracle_invalid_predecessor")
            stale = True
    result = {
        "schema": "analytics-package-oracle.v2", "checked_at": now.isoformat(),
        "source_snapshot_digest": current.source_snapshot_digest, "source_revision": current.source_revision,
        "previous_source_snapshot_digest": previous.source_snapshot_digest if previous else None,
        "expected": expected, "actual": actual,
        "canonical_unchanged": True, "independent_rebuild_equal": True,
        "persisted_content_revalidated": True, "no_unpermitted_orphans": True,
        "stale_reference_rejected": stale,
        "confirmed_conflicts": len(conflicts), "position": position, **fixture_content,
        "persisted_verifier_binding": {"snapshot": current.model_dump(mode="json"), **actual},
    }
    q.write_once(output, result)
    return result
