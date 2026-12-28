"""Read only rows for the current canonical head and recheck the account before release."""

import pytest

from app.analytics.message_analysis.read import MessageAnalysisUnavailable
from tests.continuous_analytics_fixture import ACCOUNT, NOW, cleanup, insert_message, make_fixture

pytestmark = [pytest.mark.ci_tier("integration")]


@pytest.fixture
def ready(tmp_path):
    fixture = make_fixture(tmp_path)
    try:
        fixture.follow()
        yield fixture
    finally:
        cleanup(fixture)


@pytest.mark.parametrize("change,reason", [
    ("edit", "behind"), ("same_revision_restore", "behind"),
    ("missing_account", "absent"), ("wrong_account", "absent"),
])
def test_unrelated_or_obsolete_rows_are_refused_before_reading_messages(ready, change, reason, monkeypatch):
    def unexpected(*args):
        pytest.fail("an obsolete read reached the analysis rows")

    from app.analytics.message_analysis import read

    monkeypatch.setattr(read, "MessageAnalysis", unexpected)
    before = ready.source.account_revision(ACCOUNT)
    with ready.repositories.database.transaction() as db:
        if change == "edit":
            db.execute("UPDATE account_messages SET text='changed' WHERE message_id='m-1-1'")
        elif change == "same_revision_restore":
            db.execute("UPDATE canonical_change_epochs SET epoch=randomblob(16)")
        elif change == "missing_account":
            db.execute("DELETE FROM account_heads WHERE creator_account_id=?", (ACCOUNT,))
    if change == "same_revision_restore":
        assert ready.source.account_revision(ACCOUNT) == before
    account = "another-account" if change == "wrong_account" else ACCOUNT
    with pytest.raises(MessageAnalysisUnavailable, match=reason), ready.rows.snapshot(account):
        pytest.fail("obsolete result admitted")


@pytest.mark.parametrize("change", ["edit", "append"])
def test_a_source_change_during_a_read_fails_the_final_check(ready, change):
    observed = []

    def still_current(db):
        observed.append(ready.source.observed_token_in(db, ACCOUNT))
        return observed[-1] == observed[0]

    with pytest.raises(MessageAnalysisUnavailable, match="behind"):
        with ready.rows.snapshot(ACCOUNT, verify=still_current) as (state, _):
            assert still_current(state.messages)
            with ready.repositories.database.transaction() as db:
                if change == "append":
                    insert_message(db, "chat-1", "extra", NOW, sequence=99)
                else:
                    db.execute("UPDATE account_messages SET text='changed' WHERE message_id='m-1-1'")
    if change == "edit":
        # Replacing a message trips the removal fence before verification.
        assert len(observed) == 1
    else:
        assert len(observed) == 2 and observed[0] != observed[1]


def test_new_accounts_are_discovered_without_disturbing_earlier_results(ready):
    accounts = {f"other-{index:03}": index + 1 for index in reversed(range(70))}
    with ready.repositories.database.transaction() as db:
        db.executemany("INSERT INTO account_heads(creator_account_id, canonical_revision, updated_at) VALUES (?,?,?)",
                       [(name, revision, NOW.isoformat()) for name, revision in accounts.items()])
    ready.follow()
    for name in sorted(accounts):
        with ready.rows.snapshot(name) as (state, _):
            assert state.source_revision == accounts[name]
            assert state.creator_metrics.message_count == 0
    with ready.rows.snapshot(ACCOUNT) as (state, _):
        assert state.creator_metrics.message_count == 9
