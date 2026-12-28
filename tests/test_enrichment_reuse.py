"""Only new analysis should call the analyzers again."""

from datetime import timedelta

import pytest

from app.analytics.analyzers import AnalyzerCachePolicy
from app.analytics.enrichment import EnrichmentStage
from app.analytics.message_analysis.rows import MessageAnalyzer
from tests.message_analysis_fixture import World, check_equal, stored_rows

pytestmark = [pytest.mark.ci_tier("integration")]


@pytest.fixture
def calls(monkeypatch):
    attempted = []
    original = MessageAnalyzer.__call__

    def observe(self, account, message):
        attempted.append((account, message["message_id"]))
        return original(self, account, message)

    monkeypatch.setattr(MessageAnalyzer, "__call__", observe)
    return attempted


def test_a_new_message_leaves_a_hundred_rows_in_place_after_restart(tmp_path, calls):
    world = World(tmp_path)
    [account] = world.accounts
    world.fill(account, 100, 1)
    world.follow()
    assert len(calls) == 100
    before = stored_rows(world)
    world.open(tmp_path)
    world.follow()
    assert len(calls) == 100
    chat = world.pick(account)["chat_id"]
    message = world.add_message(account, chat, world.now - timedelta(days=7))
    world.follow()
    assert len(calls) == 101 and calls[-1] == (account.name, message)
    after = stored_rows(world)
    assert all(after[place] == row for place, row in before.items())
    check_equal(world)


def test_new_messages_need_admission_even_after_the_account_has_rows(tmp_path, calls):
    world = World(tmp_path)
    [account] = world.accounts
    world.fill(account, 3, 1)
    world.follow()
    world.admitted = False
    message = world.add_message(account, world.pick(account)["chat_id"], world.now)
    world.follow()
    assert len(calls) == len(stored_rows(world)) == 3
    world.admitted = True
    world.follow()
    assert len(calls) == 4 and calls[-1] == (account.name, message)
    check_equal(world)


def test_no_cross_account_reuse(tmp_path, calls):
    world = World(tmp_path, accounts=("one", "two"))
    for account in world.accounts:
        world.add_message(account, world.add_chat(account), world.now, text="Thanks", message_id="shared")
    world.follow()
    assert sorted(calls) == [("one", "shared"), ("two", "shared")]
    check_equal(world)


@pytest.mark.parametrize("change", ["revision", "config", "taxonomy", "model"])
def test_a_changed_analyzer_invalidates_previous_results(tmp_path, calls, change):
    world = World(tmp_path)
    world.fill(world.accounts[0], 3, 1)
    world.follow()
    analyzer = world.analyzer.stage.sentiment
    if change == "revision":
        analyzer.revision += ".changed"
    elif change == "config":
        analyzer.config_digest = "sha256:" + "1" * 64
    elif change == "taxonomy":
        analyzer.cache_policy = AnalyzerCachePolicy(taxonomy_revision="labels.v2")
    else:
        analyzer.cache_policy = AnalyzerCachePolicy(
            taxonomy_revision="sentiment.labels.v1", model_digest="sha256:" + "2" * 64,
        )
    calls.clear()
    world.analyzer = MessageAnalyzer(EnrichmentStage(sentiment=analyzer))
    world.worker = world.new_worker()
    world.follow()
    assert len(calls) == len(set(calls)) == 3
    assert len(stored_rows(world)) == 3


def test_failed_analyzer_leaves_no_partial_row(tmp_path, calls, monkeypatch):
    world = World(tmp_path)
    world.fill(world.accounts[0], 1, 1)

    def failed(message):
        raise RuntimeError("synthetic analyzer failure")

    with monkeypatch.context() as patch:
        patch.setattr(world.analyzer.stage.topics_entities, "analyze", failed)
        world.follow()
        assert calls and not stored_rows(world)
    world.now += timedelta(days=1)
    world.follow()
    assert len(stored_rows(world)) == 1
    check_equal(world)
