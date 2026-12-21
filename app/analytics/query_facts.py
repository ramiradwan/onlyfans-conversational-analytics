"""Source facts consumed by bounded conversation question handlers."""

from __future__ import annotations

import json
from hashlib import sha256
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Literal, Protocol

from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.query_contracts import QuestionEvidence, ResolvedQuestion
from app.analytics.query_execution import QuestionBudget, QuestionReadSession


@dataclass(frozen=True, slots=True)
class QuestionMessage:
    message_ref: str
    sent_at: datetime
    role: Literal["participant", "creator", "system", "unknown"]
    kind: Literal["message", "attachment", "system", "unknown"]
    order: int | None = None
    ordering: Literal["source", "inferred"] = "inferred"
    pricing: Literal["positive", "negative", "uncertain", "unsupported", "missing", "error"] = "missing"
    classification_current: bool = False
    language: str | None = None


@dataclass(frozen=True, slots=True)
class QuestionConversation:
    conversation_ref: str
    messages: tuple[QuestionMessage, ...]
    coverage: Literal["complete", "partial", "unknown"] = "unknown"
    has_removed_activity: bool = False


class QuestionFactsSession(QuestionReadSession, Protocol):
    def conversations(self, question: ResolvedQuestion, budget: QuestionBudget
                      ) -> Iterable[QuestionConversation]: ...

    def evidence(self, message: QuestionMessage, budget: QuestionBudget
                 ) -> tuple[QuestionEvidence, EvidenceLocation]: ...



# Use the same typed bytes for the version writer and independent source scan.
MESSAGE_INPUT = """CAST(json_array(m.chat_id,m.message_id,m.rowid,m.sent_at,m.winning_stream_epoch,
    m.winning_source_seq,m.direction,m.text,m.event_kind_json,m.sender_platform_user_id,
    m.upstream_updated_at,m.content_hash) AS BLOB) AS source_bytes"""


def input_header(raw):
    participant = None if raw.get("participant_missing") else raw["platform_user_id"]
    return header_digest(raw["conversation_id"], participant, raw.get("display_name"), raw.get("acquisition_coverage"))


def header_digest(chat, participant, display, coverage):
    return sha256(json.dumps([chat, participant is None, participant, display, coverage],
                             sort_keys=True, separators=(",", ":")).encode()).digest()


def capture_questions(db, account, chat, check):
    from app.analytics.canonical_source import _EVIDENCE_COLUMNS, _EVIDENCE_TABLES

    result = {}
    for row in db.execute(f"""SELECT {_EVIDENCE_COLUMNS},m.message_id,m.rowid,
            m.event_kind_json,c.platform_user_id,{MESSAGE_INPUT} FROM {_EVIDENCE_TABLES}
            WHERE m.creator_account_id=? AND m.chat_id=? AND m.is_deleted=0""", (account, chat)):
        check()
        result[row[9]] = source_binding(account, chat, row), sha256(row["source_bytes"]).digest()
    return result


def selection_matches(db, analytics, account, generation):
    """Compare the complete current selection with the exact publication window."""
    from app.analytics.query_canonical import removals_match
    from app.analytics.source_coverage import AcquisitionCoverage

    if not removals_match(db, account, json.loads(generation["canonical_high_water_json"])):
        return False
    owner = generation["generation_id"]
    published = analytics.execute("""SELECT retention_cutoff,published,creator_account_id,basis
        FROM analysis_publications WHERE generation_id=?""", (owner,)).fetchone()
    if not published:
        return False
    cutoff = datetime.fromisoformat(published[0])
    headers, messages = {}, {}
    for chat, ref, digest in analytics.execute("""SELECT chat_key,conversation_ref,input_digest
            FROM selected_analysis_metrics WHERE generation_id=?""", (owner,)):
        if chat in headers:
            return False
        headers[chat] = ref, digest
    if published[1]:
        # A published selection has no staged rows or pending closures.
        rows = analytics.execute("""SELECT message_id,conversation_ref,input_digest FROM analysis_messages
            WHERE creator_account_id=? AND valid_from<=? AND (valid_to IS NULL OR valid_to>?)""",
            (published[2], published[3], published[3]))
    else:
        rows = analytics.execute("""SELECT message_id,conversation_ref,input_digest
            FROM selected_analysis_messages WHERE generation_id=?""", (owner,))
    for key, ref, digest in rows:
        if key in messages:
            return False
        messages[key] = ref, digest

    coverage = AcquisitionCoverage(db, account)
    visible = {chat: (participant, display) for chat, participant, display in db.execute(
        "SELECT chat_id,platform_user_id,display_name FROM account_chats WHERE creator_account_id=? AND is_deleted=0",
        (account,))}
    selected = {}
    for chat, key, sent_at, kind, payload in db.execute(f"""SELECT m.chat_id,m.message_id,m.sent_at,
            m.event_kind_json,{MESSAGE_INPUT} FROM account_messages m
            WHERE m.creator_account_id=? AND m.is_deleted=0""", (account,)):
        if chat not in visible or datetime.fromisoformat(sent_at) <= cutoff:
            continue
        if kind is not None and imported_history_kind(kind, chat) == "system":
            continue
        if chat not in selected:
            header = headers.pop(chat, None)
            if not header or header[1] != header_digest(chat, *visible[chat], coverage.conversation(chat)):
                return False
            selected[chat] = header[0]
        if messages.pop(key, None) != (selected[chat], sha256(payload).digest()):
            return False
    return not headers and not messages


def source_binding(account, chat, row):
    from app.analytics.canonical_source import _transaction_message
    from pydantic import ValidationError

    kind = imported_history_kind(row[11], chat)
    role = "creator" if row[3] == "outbound" else "participant" if row[4] == row[12] else "unknown"
    version = None
    try:
        location = EvidenceLocation(conversation_id=chat, message_id=row[9])
        version = _transaction_message(account, location, row).reference().source_version_digest
    except ValidationError:
        pass
    return (
        row[7], row[8], row[9], (kind, role, row[10], version))


def imported_history_kind(document, conversation):
    if isinstance(document, str):
        try:
            document = json.loads(document)
        except (ValueError, TypeError):
            return 'unknown'
    if not isinstance(document, dict):
        return 'unknown'
    context = document.get('context')
    source = document.get('source_kind_evidence')
    kind = document.get('kind')
    pin = document.get('client_pin_set_version')
    if not isinstance(kind, str) or not isinstance(pin, str):
        return 'unknown'
    if (document.get('schema') != 'connector-history-kind/v1'
            or document.get('mapping_version') != 'onlyfans-event-kind/0.2.0'
            or document.get('evidence_standard') != 'client-parity'
            or document.get('evidence_state') != 'supported'
            or pin not in {
                'onlyfans-client-parity-pins/2026-10-03.1', 'onlyfans-client-parity-pins/2026-10-04.1'}
            or not isinstance(source, dict) or source.get('availability') != 'available'
            or not isinstance(context, dict)
            or not isinstance(context.get('account_id'), str) or not context['account_id']
            or not isinstance(context.get('generation_id'), str)
            or not 0 < len(context['generation_id']) <= 256
            or context.get('method') != 'GET'
            or context.get('endpoint') != '/api2/v2/chats/{id}/messages'
            or context.get('surface') != 'native-rest-message-page'
            or context.get('conversation_id') != conversation):
        return 'unknown'
    if document.get('rule_id') != {'human_message': 'CP-H1', 'non_message_event': 'CP-S1'}.get(kind):
        return 'unknown'
    return {'human_message': 'message', 'non_message_event': 'system'}.get(kind, 'unknown')
