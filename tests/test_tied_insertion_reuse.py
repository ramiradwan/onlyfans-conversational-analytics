"""The frozen idle mutation inserts before the preceding equal-time message."""
from datetime import timedelta
from time import perf_counter
import json
import pytest
from tests.continuous_analytics_fixture import ACCOUNT, NOW, make_fixture, insert_message, advance, cleanup, cold_equal

pytestmark = [pytest.mark.ci_tier("integration")]


def insertion_fixture(path):
    f=make_fixture(path, conversations=3, messages=0, initial_revision=0)

    with f.repositories.database.transaction() as db:
        for chat,count in ((0,1024),(1,500),(2,2)):
            for i in range(count):
                insert_message(db,f'chat-{chat}',f'input-{chat}-{i}',NOW-timedelta(hours=48)+timedelta(seconds=i),i)
    f.pipeline.project_account(ACCOUNT)
    with f.repositories.database.transaction() as db:
        insert_message(db,'chat-1','visibility-ordinary-small',NOW-timedelta(microseconds=1),2)
        advance(db)
    f.pipeline.project_account(ACCOUNT)
    f.pipeline.publish_candidate(f.pipeline.build_candidate(ACCOUNT,force=True))
    return f


def test_tied_insertion_does_not_rebuild_unchanged_conversations(tmp_path):
    fixture = insertion_fixture(tmp_path)
    try:
        fixture.source.loaded.clear()
        with fixture.repositories.database.transaction() as db:
            insert_message(db, 'chat-2', 'visibility-idle-small', NOW-timedelta(hours=48), 3)
            advance(db)
        artifact = fixture.pipeline.project_account(ACCOUNT).artifact
        assert fixture.source.loaded == ['chat-2']
        cold_equal(fixture, artifact)
    finally:
        cleanup(fixture)
