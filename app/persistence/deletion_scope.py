"""Indexed deletion checks for creator scopes and upstream notices."""

from datetime import datetime, timedelta, timezone

_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
DAY_US = 86_400_000_000


def microseconds(value: datetime) -> int:
    """Use the same exact UTC instant for an indexed source and a query boundary."""
    delta = value - _UTC_EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def moment(value: int | None) -> datetime | None:
    return None if value is None else _UTC_EPOCH + timedelta(microseconds=value)


def retention_utc_us(timestamp: str) -> int:
    """Preserve the exact instant, including offsets and fractional seconds."""
    return microseconds(datetime.fromisoformat(timestamp))


def retention_utc_us_or_null(timestamp: str | None) -> int | None:
    """A raw event can lack a usable instant."""
    if timestamp is None:
        return None
    try:
        return retention_utc_us(timestamp)
    except (ValueError, TypeError, OverflowError):
        return None


def sent_before_deletion(sent: str | None, deleted: str) -> bool:
    instant = retention_utc_us_or_null(sent)
    return instant is None or instant <= retention_utc_us(deleted)


def _scope_queries(row: str | None, *, message: bool, staged=False, chat_scrub=False) -> list[str]:
    """Seek each scope by account and key, even with many expiry marks.

    In a chat scrub the change record already covers the whole conversation.
    Only a conversation mark or a saved participant mapping can do that.
    """
    if row is None:
        # A single incoming record has the same clock as its staged counterpart.
        account, chat, identity, person, moment = ":account", ":chat", ":message", ":participant", ":at"
        staged = True
    else:
        account, chat, identity = f"{row}.creator_account_id", f"{row}.chat_id", f"{row}.message_id"
        person = f"{row}.sender_platform_user_id" if message else f"{row}.platform_user_id"
        moment = f"{row}.sent_at" if message else f"{row}.upstream_updated_at"
    if not staged and (not message or chat_scrub):
        moment = (f"CASE WHEN {row}.lifecycle_origin='creator_import' THEN {row}.lifecycle_started_at "
                  f"ELSE {moment} END")

    def before(cutoff):
        test = f"sent_before_deletion({moment},{cutoff})"
        if staged or not message or chat_scrub:
            return test
        # A later import cannot give a deleted source a new send date.
        return (f"({test} OR ({row}.lifecycle_origin='creator_import' "
                f"AND sent_before_deletion({row}.lifecycle_started_at,{cutoff})))")

    clauses = []
    if message and not chat_scrub:
        clauses.append(f"""SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id={account}
        AND b.scope_kind='message' AND b.scope_key={identity}""")
    scopes = [("conversation", chat)]
    if not chat_scrub:
        scopes.extend([("account", "'*'"), ("participant", person)])
    for kind, key in scopes:
        clauses.append(f"""SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id={account}
        AND b.scope_kind='{kind}' AND b.scope_key={key} AND {before('b.deleted_at')}""")
    clauses.append(f"""SELECT 1 FROM participant_deletion_chat_scopes p
        WHERE p.creator_account_id={account} AND p.chat_id={chat} AND {before('p.deleted_at')}""")
    return clauses


def covered(row: str, *, message: bool, staged=False, chat_scrub=False) -> str:
    queries = _scope_queries(row, message=message, staged=staged, chat_scrub=chat_scrub)
    return "(" + "\n    OR ".join(f"EXISTS ({query})" for query in queries) + ")"


def insert_guard(*, message: bool, staged: bool) -> str:
    terms = ["NEW.is_tombstone IS NOT 1"] if staged else ["NEW.lifecycle_origin='ordinary'"]
    if not message:
        # A chat list can add a name to a placeholder created by a newer message.
        terms.append("""NOT EXISTS (SELECT 1 FROM account_chats c
    WHERE c.creator_account_id=NEW.creator_account_id AND c.chat_id=NEW.chat_id)""")
    terms.append(covered("NEW", message=message, staged=True))
    return " AND ".join(terms)


# Bind incoming values directly and stop at the first matching scope.
_MESSAGE = " UNION ALL ".join([
    *_scope_queries(None, message=True),
    """SELECT 1 FROM entity_tombstones
       WHERE creator_account_id=:account AND entity_kind='message' AND entity_id=:message""",
    """SELECT 1 FROM entity_tombstones
       WHERE creator_account_id=:account AND entity_kind='chat' AND entity_id=:chat
         AND (:ordinary OR sent_before_deletion(:at,deleted_at))""",
]) + " LIMIT 1"
_CHAT = " UNION ALL ".join(_scope_queries(None, message=False)) + " LIMIT 1"


def was_deleted(db, account, chat, *, participant=None, at=None, message=None, imported_at=None):
    """Check original send time. Only an explicit later import can use a retired chat."""
    if imported_at is not None and retention_utc_us(imported_at) < retention_utc_us(at):
        at = imported_at
    query = _MESSAGE if message is not None else _CHAT
    return db.execute(query, dict(account=account, chat=chat, participant=participant, at=at,
                                  message=message, ordinary=imported_at is None)).fetchone() is not None
