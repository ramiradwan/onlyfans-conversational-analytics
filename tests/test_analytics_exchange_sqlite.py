"""Exercise independent SQLite exchange with transported synthetic question facts."""

from datetime import timedelta
import sqlite3

import pytest

from app.analytics.exchange_codec import ExchangeInvalid, decode_exchange
from app.analytics.query_execution import QuestionResultInvalid
from tools.analytics_exchange_fixtures import SyntheticSource, load_cases
from tools.analytics_exchange_local import SQLiteExchangeTarget, execute_question

pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]


@pytest.mark.parametrize("case", load_cases("no-later-reply") + load_cases("pricing-discussions"),
                         ids=lambda case: case["id"])
def test_fresh_sqlite_roundtrip_matches_literal_answers(tmp_path, case):
    first = SQLiteExchangeTarget(tmp_path / "first", SyntheticSource(case))
    second = SQLiteExchangeTarget(tmp_path / "second", SyntheticSource(case))
    try:
        original = first.build()
        raw = first.export(original)
        before = execute_question(first, first.source)
        first.source.assert_expected(before.page)
        assert before.page.coverage.history != "complete"
        assert all(row.coverage == case["coverage"] for row in before.page.rows)
        imported = second.import_bytes(raw)
        assert second.import_bytes(raw) == imported
        assert second.export(imported) == raw
        after = execute_question(second, second.source)
        second.source.assert_expected(after.page)
        assert after.page == before.page
        assert imported.generation_id != original.generation_id
        first.database.execute("DELETE FROM exchanges")
        first.database.commit()
        assert execute_question(second, second.source).page == after.page
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize("reopen", [False, True])
def test_interrupted_import_rolls_back_the_entire_document(tmp_path, reopen):
    case = load_cases("no-later-reply")[0]
    first = SQLiteExchangeTarget(tmp_path / "first", SyntheticSource(case))
    second = SQLiteExchangeTarget(tmp_path / "second", SyntheticSource(case))
    try:
        raw = first.export(first.build())
        def fault(stage):
            if stage == "stored":
                raise RuntimeError("synthetic interruption")
        with pytest.raises(RuntimeError, match="synthetic interruption"):
            second.import_bytes(raw, fault=fault)
        assert second.database.execute("SELECT count(*) FROM exchanges").fetchone()[0] == 0
        if reopen:
            second.close()
            second = SQLiteExchangeTarget(tmp_path / "second", SyntheticSource(case))
        receipt = second.import_bytes(raw)
        assert second.export(receipt) == raw
    finally:
        first.close()
        second.close()


def test_cold_reopen_uses_persisted_facts_and_canonical_witness(tmp_path):
    case = load_cases("no-later-reply")[0]
    target = SQLiteExchangeTarget(tmp_path, SyntheticSource(case))
    receipt = target.build()
    raw = target.export(receipt)
    target.close()
    reopened = SQLiteExchangeTarget(tmp_path, SyntheticSource(case))
    try:
        assert reopened.export(receipt) == raw
        reopened.source.assert_expected(execute_question(reopened, reopened.source).page)
    finally:
        reopened.close()


def test_import_cannot_resurrect_deleted_or_expired_source(tmp_path):
    case = load_cases("no-later-reply")[0]
    target = SQLiteExchangeTarget(tmp_path, SyntheticSource(case))
    try:
        receipt = target.build()
        raw = target.export(receipt)
        target.source.case["messages"][0]["deleted"] = True
        with pytest.raises(ExchangeInvalid, match="source_changed"):
            target.export(receipt)
        with pytest.raises(ExchangeInvalid, match="source_changed"):
            target.import_bytes(raw)
        target.source.case["messages"][0]["deleted"] = False
        target.source.now = decode_exchange(raw).snapshot.retention_due_at
        with pytest.raises(ExchangeInvalid):
            target.import_bytes(raw)
    finally:
        target.close()


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("change", ["document", "reinsert"])
def test_prepared_facts_reject_storage_mutations(tmp_path, external, change):
    target = SQLiteExchangeTarget(tmp_path, SyntheticSource(load_cases("no-later-reply")[0]))
    try:
        receipt = target.build()
        connection = sqlite3.connect(target.path) if external else target.database
        try:
            with connection:
                if change == "document":
                    connection.execute("UPDATE exchanges SET document=? WHERE digest=?", (b"{}", receipt.content_digest))
                else:
                    row = connection.execute("SELECT * FROM exchanges WHERE digest=?", (receipt.content_digest,)).fetchone()
                    connection.execute("DELETE FROM exchanges WHERE digest=?", (receipt.content_digest,))
                    connection.execute("INSERT INTO exchanges VALUES (?,?,?,?)", row)
        finally:
            if external:
                connection.close()
        with pytest.raises(QuestionResultInvalid):
            execute_question(target, target.source)
    finally:
        target.close()


def test_question_rechecks_the_source_before_returning(tmp_path, monkeypatch):
    case = next(item for item in load_cases("pricing-discussions") if item["id"] == "pricing-system-event")
    target = SQLiteExchangeTarget(tmp_path, SyntheticSource(case))
    try:
        target.build()
        original = target.source.binding
        checks = []

        def observe():
            checks.append(True)
            if len(checks) == 2:
                with target.repositories.database.transaction() as db:
                    db.execute("UPDATE account_messages SET text='Changed during a read'")
            return original()

        monkeypatch.setattr(target.source, "binding", observe)
        with pytest.raises(QuestionResultInvalid):
            execute_question(target, target.source)
        assert len(checks) == 2
    finally:
        target.close()
