"""Check streaming JSON syntax validation and the persisted projection header."""

import json
from pathlib import Path
import tracemalloc

import pytest
from hypothesis import given, settings, strategies as st

from app.persistence.migrations import load_migration_catalog
from app.persistence.json_header import json_object_header, json_validation_scope
from app.persistence import sqlite_api
from app.analytics.database import ProjectionsDatabase
from tests.continuous_analytics_fixture import ACCOUNT, NOW, make_fixture, cleanup
from tests.retired_graph_fixture import seed_retired_graph

CURRENT_SCHEMA_VERSION = load_migration_catalog(
    Path(__file__).resolve().parents[1] / 'app/analytics/sql'
)[-1].version

pytestmark = [pytest.mark.ci_tier('integration')]

FIELDS = '["message_enrichments","conversation_metrics"]'


@pytest.mark.parametrize("document", [None, 3, "", "[]", "null", "1", "true",
    '{"x":1,}', '{"x":}', '{x:1}', '{"x" 1}', '{} {}', '{"x":NaN}',
    '{"x":Infinity}', '{"x":-Infinity}', '{"x":1,"x":2}',
    '{"message_enrichments":[1,]}', '{"message_enrichments":[,1]}',
    '{"message_enrichments":[1 2]}', '{"message_enrichments":[NaN]}',
    '{"message_enrichments":[{"x":1,"x":2}]}', '{"message_enrichments":null}',
    '{"conversation_metrics":{}}', '{"x":"\\q"}', '{"x":"unterminated}',
    '{"message_enrichments":[{"x":1}]', '{"x":1}garbage'])
def test_invalid_documents_never_produce_a_header(document):
    assert json_object_header(document, FIELDS) is None


_JSON = st.recursive(st.none() | st.booleans() | st.integers(-1000000, 1000000)
    | st.floats(allow_nan=False, allow_infinity=False) | st.text(max_size=24),
    lambda values: st.lists(values, max_size=4) | st.dictionaries(st.text(max_size=12), values, max_size=4),
    max_leaves=16)


@given(st.lists(_JSON, max_size=8), st.lists(_JSON, max_size=5), _JSON)
@settings(max_examples=60, deadline=None)
def test_header_matches_independent_json_decoding(messages, conversations, metadata):
    document = {"message_enrichments": messages, "conversation_metrics": conversations,
                "metadata": metadata, "account_ref": "synthetic", "source_revision": 7}
    text = " \n" + json.dumps(document, ensure_ascii=True, indent=2) + "\t"
    expected = json.loads(text)
    expected.update(message_enrichments=[], conversation_metrics=[])
    assert json.loads(json_object_header(text, FIELDS)) == expected


@pytest.mark.parametrize("text", ['{}', ' { "x": "a\\\\b\\\"[}]" } ',
    '{"message_enrichments":[],"conversation_metrics":[{}]}',
    '{"x":{"n":-1.25e-10},"message_enrichments":["é",true,null]}'])
def test_valid_whitespace_escapes_and_unicode(text):
    expected = json.loads(text)
    for field in json.loads(FIELDS):
        if field in expected:
            expected[field] = []
    assert json.loads(json_object_header(text, FIELDS)) == expected


def test_array_validation_does_not_retain_all_decoded_rows():
    row = json.dumps({"text": "synthetic" * 40, "value": [1, 2, 3]})
    text = '{"message_enrichments":[' + ','.join([row] * 12000) + ']}'
    tracemalloc.start()
    try:
        header = json_object_header(text, FIELDS)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert json.loads(header) == {"message_enrichments": []}
    assert peak < 512 * 1024


def test_cancellation_inside_sql_function_propagates_without_input_text(tmp_path):
    f = make_fixture(tmp_path)
    class Cancelled(RuntimeError):
        pass
    calls = 0
    def check():
        nonlocal calls
        calls += 1
        if calls == 5:
            raise Cancelled("synthetic_cancelled")
    try:
        with f.stores.projections.database.read() as db, pytest.raises(Cancelled, match="synthetic_cancelled"):
            with json_validation_scope(check):
                db.execute('SELECT ofca_json_header_v1(?,?)', ('{"message_enrichments":[1,2,3,4,5]}', FIELDS)).fetchone()
        assert calls == 5
    finally:
        cleanup(f)


def test_missing_json_function_cannot_validate_a_document(tmp_path):
    f = make_fixture(tmp_path)
    try:
        with f.stores.projections.database.read() as db:
            db.create_function('ofca_json_header_v1', 2, None)
            with pytest.raises(sqlite_api.DatabaseError):
                db.execute('SELECT ofca_json_header_v1(?,?)', ('{}', FIELDS)).fetchone()
    finally:
        cleanup(f)


@pytest.mark.parametrize("version", [6, 7, 8, 9])
def test_populated_projection_upgrade_preserves_backup_and_retires_table(tmp_path, version):
    """Exercise the historical metadata and header migrations with a real export."""
    from datetime import timedelta
    from app.analytics.graph_export import export_account
    from app.analytics.projection_encoding import projection_document

    f = make_fixture(tmp_path / 'canonical')
    try:
        model = f.source.account_read_model(ACCOUNT)
        artifact = export_account(ACCOUNT, model, cutoff=NOW - timedelta(days=90))
        projection = artifact.projection
        identity = f.source.read_identity(ACCOUNT)
    finally:
        cleanup(f)
    path = tmp_path / 'legacy.sqlite3'
    source = seed_retired_graph(path, version=version, account=ACCOUNT, identity=identity, now=NOW, artifact=artifact)
    document = projection_document(projection)
    with source.transaction() as db:
        assert db.execute('SELECT document_json FROM analytics_projections').fetchone()[0] == document
        if version >= 7:
            metadata = tuple(db.execute('SELECT * FROM projection_query_metadata').fetchone())
            assert metadata[3] == projection.creator_metrics.message_count == 9
            assert metadata[-1] == projection.projection_digest
        if version >= 9:
            header = json.loads(db.execute('SELECT validation_header FROM analytics_projections').fetchone()[0])
            assert header['message_enrichments'] == header['conversation_metrics'] == []
            assert header['creator_metrics'] == json.loads(document)['creator_metrics']
            assert header['projection_digest'] == projection.projection_digest
            with pytest.raises(sqlite_api.DatabaseError):
                db.execute("UPDATE analytics_projections SET validation_header='{}'")
    updated = ProjectionsDatabase(path)
    with updated.open_detached(updated.migration_runner.last_backup_path, read_only=True) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == version
        assert db.execute('SELECT document_json FROM analytics_projections').fetchone()[0] == document
        if version >= 7:
            assert tuple(db.execute('SELECT * FROM projection_query_metadata').fetchone()) == metadata
    with updated.read() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name IN "
                              "('analytics_projections','projection_query_metadata','projection_generations')").fetchone()
