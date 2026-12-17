"""Regression controls for the final visibility candidate's dominant append path."""
import pytest
from tests.continuous_analytics_fixture import ACCOUNT, NOW, insert_message, advance, cleanup, cold_equal
from tests.test_dominant_append_reuse import dominant_fixture

pytestmark = [pytest.mark.ci_tier("integration")]




def test_new_response_sample_matches_independent_metrics(tmp_path):
    f=dominant_fixture(tmp_path)
    try:
        f.pipeline.project_account(ACCOUNT)
        # First add an inbound tail so the next outbound tail creates a response-time sample.
        with f.repositories.database.transaction() as db:
            insert_message(db,'chat-0','inbound-boundary',NOW,2)
            advance(db)
        f.pipeline.project_account(ACCOUNT)
        with f.repositories.database.transaction() as db:
            insert_message(db,'chat-0','outbound-response',NOW.replace(microsecond=1),3)
            advance(db)
        result=f.pipeline.project_account(ACCOUNT)
        cold_equal(f,result.artifact)
    finally: cleanup(f)










def test_retained_rollback_cleanup_skips_write_transaction(tmp_path, monkeypatch):
    from app.analytics.opaque_refs import account_ref
    f=dominant_fixture(tmp_path)
    try:
        f.pipeline.project_account(ACCOUNT)
        with f.repositories.database.transaction() as db:
            insert_message(db,'chat-0','cleanup-preflight-tail',NOW,2)
            advance(db)
        f.pipeline.project_account(ACCOUNT)
        store=getattr(f.stores.projections,'_store',None) or f.stores.projections
        with store.database.read() as db:
            assert db.execute("SELECT COUNT(*) FROM projection_generations WHERE status='retired'").fetchone()[0]==1
        def forbidden(*args,**kwargs):
            raise AssertionError('zero-work cleanup opened a write transaction')
        monkeypatch.setattr(store.database,'transaction',forbidden)
        assert store.collect_garbage(account_ref(ACCOUNT))==0
    finally: cleanup(f)




def test_noop_generation_gc_does_not_open_write_transaction(tmp_path, monkeypatch):
    from app.analytics.opaque_refs import account_ref
    f=dominant_fixture(tmp_path)
    try:
        f.pipeline.project_account(ACCOUNT)
        with f.repositories.database.transaction() as db:
            insert_message(db,'chat-0','gc-preflight-tail',NOW,2)
            advance(db)
        f.pipeline.project_account(ACCOUNT)
        store=getattr(f.stores.projections,'_store',None) or f.stores.projections
        original=store.database.transaction
        def forbidden(*args,**kwargs):
            raise AssertionError('no-op garbage collection opened a write transaction')
        monkeypatch.setattr(store.database,'transaction',forbidden)
        assert store.collect_garbage(account_ref(ACCOUNT))==0
        monkeypatch.setattr(store.database,'transaction',original)
    finally: cleanup(f)
