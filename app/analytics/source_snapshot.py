"""Stream canonical content digests for verification and recovery."""

from __future__ import annotations

import hashlib
import json
from json.encoder import encode_basestring
from datetime import datetime

from app.analytics.identity import CanonicalIdentity
from app.analytics.source_coverage import AcquisitionCoverage


def encoded(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def instant(value: str) -> str:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("canonical_time_invalid")
    return result.isoformat()


def message_kind_column(connection):
    columns = connection.execute('PRAGMA table_info(account_messages)')
    return 'event_kind_json' if any(row[1] == 'event_kind_json' for row in columns) else 'NULL AS event_kind_json'


def _encoded_message(message, source_ordinal: int, *, legacy=False) -> str:
    """Emit the established sorted canonical JSON without a per-message mapping."""

    return (
        '{"direction":' + encode_basestring(str(message["direction"]))
        + (',"event_kind":' + encoded(json.loads(message["event_kind_json"]))
           if message["event_kind_json"] is not None else '')
        + ',"message_id":' + encode_basestring(str(message["message_id"]))
        + ('' if legacy else ',"sender_platform_user_id":' + encoded(message["sender_platform_user_id"]))
        + ',"sent_at":' + encode_basestring(instant(str(message["sent_at"])))
        + ',"sentiment":null,"source_ordinal":' + str(source_ordinal)
        + ',"text":' + encode_basestring(str(message["text"])) + '}'
    )


def _encoded_conversation_start(chat_id, display_name, coverage, last_message_at):
    return ('{"acquisition_coverage":' + encoded(coverage)
            + ',"conversation_id":' + encoded(chat_id)
            + ',"display_name":' + encoded(display_name)
            + ',"last_message_at":' + encoded(last_message_at) + ',"messages":[')


def _encoded_conversation_end(participant, missing):
    marker = ',"participant_missing":true' if missing else ''
    return ']' + marker + ',"platform_user_id":' + encoded(participant) + ',"unread_count":0}'


def stored_content_digests(db, account_id, revision, **kwargs):
    """Check unversioned documents against both encodings in one bounded read."""
    legacy = hashlib.sha256()
    current = scan_identity(db, account_id, revision, legacy_hash=legacy, **kwargs)
    return current.content_digest, "sha256:" + legacy.hexdigest()


def scan_identity(db, account_id: str, revision: int, *, check=lambda: None,
                  consume=lambda: None, legacy_hash=None) -> CanonicalIdentity:
    """Match canonical JSON byte for byte without holding message bodies."""

    domain = b"ofca:canonical-account:v1\0"
    account_hash = hashlib.sha256(domain)
    if legacy_hash is not None:
        legacy_hash.update(domain)
    coverage = AcquisitionCoverage(db, account_id, consume=consume)
    kind_column = message_kind_column(db)

    def emit(text: str, legacy_text=None) -> None:
        check()
        data = text.encode("utf-8")
        account_hash.update(data)
        if legacy_hash is not None:
            legacy_hash.update(data if legacy_text is None else legacy_text.encode("utf-8"))

    emit('{"conversations":{')
    chats = db.execute("""SELECT chat_id,platform_user_id,display_name FROM account_chats
        WHERE creator_account_id=? AND is_deleted=0 ORDER BY chat_id""", (account_id,))
    for ordinal, chat in enumerate(chats):
        consume()
        if ordinal:
            emit(',')
        chat_id = str(chat["chat_id"])
        emit(encoded(chat_id) + ':')
        latest = db.execute("""SELECT sent_at FROM account_messages
            WHERE creator_account_id=? AND chat_id=? AND is_deleted=0
            ORDER BY sent_at DESC,winning_stream_epoch DESC,winning_source_seq DESC,message_id DESC
            LIMIT 1""", (account_id, chat_id)).fetchone()
        emit(_encoded_conversation_start(chat_id, chat["display_name"], coverage.conversation(chat_id),
                                         instant(latest[0]) if latest else None))
        messages = db.execute(f"""SELECT message_id,text,sent_at,direction,sender_platform_user_id,{kind_column}
            FROM account_messages WHERE creator_account_id=? AND chat_id=? AND is_deleted=0
            ORDER BY sent_at,winning_stream_epoch,winning_source_seq,message_id""", (account_id, chat_id))
        for index, message in enumerate(messages):
            consume()
            if index:
                emit(',')
            emit(_encoded_message(message, index),
                 _encoded_message(message, index, legacy=True) if legacy_hash is not None else None)
        participant = chat["platform_user_id"] or 'placeholder:' + chat_id
        emit(_encoded_conversation_end(participant, chat["platform_user_id"] is None),
             _encoded_conversation_end(participant, False) if legacy_hash is not None else None)
    emit('},"view_revision":' + str(revision) + '}')
    return CanonicalIdentity(revision, 'sha256:' + account_hash.hexdigest())
