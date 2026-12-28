"""Pair analysis backup headers with their source. Never restore calculated rows."""

from app.analytics.database import checked_store_id
from app.analytics.message_analysis.position import at_head, read_heads
from app.analytics.message_analysis.rows import digest
from app.analytics.opaque_refs import account_ref


def analysis_high_water(connection):
    return {
        account.hex(): [epoch.hex(), revision, mark.hex(), applied, compared]
        for account, epoch, revision, mark, applied, compared in connection.execute(
            "SELECT account_ref,epoch,revision,mark,applied,compared FROM message_analysis_accounts"
        )
    }


def analysis_pair_matches(source, positions):
    heads = {digest(account_ref(account)).hex(): head for account, head in read_heads(source).items()}
    for account, (epoch, revision, mark, applied, compared) in positions.items():
        head = heads.get(account)
        position = dict(epoch=bytes.fromhex(epoch), revision=revision, mark=bytes.fromhex(mark),
                        applied=applied, compared=compared)
        if head is None or not at_head(position, head):
            return False
    return True


def retire_restored_rows(connection):
    """The staged copy has no live readers. Its old places have no authority over a new history."""
    if not connection.in_transaction:
        raise ValueError("analysis_retirement_requires_transaction")
    # These two triggers update the totals and the next message after each
    # deletion. The whole table and its totals leave together. Only reuse
    # their definitions after checking the exact trigger catalog.
    owner = checked_store_id(connection)
    guards = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name='message_analysis' "
        "AND name IN ('message_analysis_leaving','message_analysis_removed')"
    ).fetchall()
    connection.execute("DROP TRIGGER message_analysis_leaving")
    connection.execute("DROP TRIGGER message_analysis_removed")
    for table in (
        "message_analysis", "message_analysis_missing", "message_analysis_mentions",
        "message_analysis_subjects", "message_analysis_sums", "message_analysis_label_sums",
        "message_analysis_chats", "message_analysis_analyzers", "message_analysis_accounts",
    ):
        connection.execute(f"DELETE FROM {table}")
    for (definition,) in guards:
        connection.execute(definition)
    if checked_store_id(connection) != owner:
        raise ValueError("analysis_retirement_owner_changed")
