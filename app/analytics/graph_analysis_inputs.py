"""Read the changed canonical locations in the same snapshot as the catalog."""

from collections import defaultdict
from dataclasses import replace
from hashlib import sha256
import json

from app.analytics.graph_analysis_facts import (
    AnalysisConversation, FactEnrichment, _same_context, binary, timestamp,
)
from app.analytics.graph_constructors import _OrderedAnalysisInput
from app.analytics.graph_export import canonical_utc
from app.analytics.enrichment_inputs import analyze_messages
from app.analytics.metrics import build_conversation_metrics
from app.analytics.opaque_refs import message_ref, participant_ref
from app.analytics.query_facts import MESSAGE_INPUT, imported_history_kind, input_header, source_binding
from app.analytics.source_snapshot import _message_value
from app.models.analytics import CanonicalConversation, CanonicalMessage


def point_changes(snapshot, account, publication, check):
    from app.analytics.canonical_source import _EVIDENCE_COLUMNS, _EVIDENCE_TABLES

    db = snapshot.question_db
    watermark = json.loads(publication["canonical_high_water_json"])
    if (watermark.get("source_rows") != 1 or watermark.get("source_schema") != snapshot.identity_proof.token.schema
            or db.execute("PRAGMA user_version").fetchone()[0] < 45):
        return None
    # Outside the retained history only whole conversations can be verified.
    if not db.execute("""SELECT 1 FROM analytics_projection_witness_sequences
            JOIN canonical_revision_marks USING (creator_account_id)
            WHERE creator_account_id=? AND last_witness_sequence=? AND revision=?""",
            (account, publication["witness_sequence"], publication["canonical_revision"])).fetchone():
        return None
    revision = publication["canonical_revision"]
    changes = defaultdict(dict)
    current = defaultdict(list)
    for chat, locator, inserted in db.execute("""SELECT scope_key,locator,inserted
            FROM canonical_change_record INDEXED BY canonical_change_revision
            WHERE creator_account_id=? AND pending_from IS NULL AND revision>? AND locator!=''""", (account, revision)):
        check()
        changes[chat][locator] = not inserted
        row = db.execute(f"""SELECT {_EVIDENCE_COLUMNS},m.message_id,m.rowid,
            m.event_kind_json,c.platform_user_id,m.chat_id,{MESSAGE_INPUT} FROM {_EVIDENCE_TABLES}
            WHERE m.rowid=? AND m.creator_account_id=? AND m.is_deleted=0 AND c.is_deleted=0""",
            (locator, account)).fetchone()
        if row and row["chat_id"] == chat:
            current[chat].append(row)
    # A deleted conversation or participant leaves no location for the messages that went with it.
    deleted = {chat for chat, in db.execute("""SELECT scope_key FROM deletion_barriers
            WHERE creator_account_id=? AND deletion_revision>? AND scope_kind='conversation'
        UNION ALL SELECT s.chat_id FROM deletion_barriers AS b
            JOIN participant_deletion_chat_scopes AS s
              ON s.creator_account_id=b.creator_account_id AND s.participant_scope_key=b.scope_key
            WHERE b.creator_account_id=? AND b.deletion_revision>? AND b.scope_kind='participant'""",
        (account, watermark["cut"][9]) * 2)}
    return changes, current, deleted


def update_conversation(pipeline, account, snapshot, previous, points, cutoff, cancellation, check):
    db, chat = snapshot.question_db, previous.chat
    locations, current, deleted = points
    if chat in deleted:
        return NotImplemented
    changes = locations[chat]
    who = db.execute("""SELECT platform_user_id FROM account_chats
        WHERE creator_account_id=? AND chat_id=? AND is_deleted=0""", (account, chat)).fetchone()
    if not who or participant_ref(account, who[0] or "placeholder:" + chat) != previous.metrics.participant_ref:
        return NotImplemented
    if not previous.questions or any(not s[3] for s in previous.sources):
        return NotImplemented
    raw = snapshot.load_header(chat)
    conversation = CanonicalConversation.model_validate(raw)
    coverage = raw["acquisition_coverage"]
    header = input_header(raw)
    if header != previous.input_digest and conversation.platform_user_id == "placeholder:" + chat:
        return NotImplemented
    if coverage:
        coverage.pop("generation_id")
    prior = {item.enrichment.message_ref: i for i, (item, _) in enumerate(previous.rows)}
    inputs = []
    for (item, digest), source in zip(previous.rows, previous.sources, strict=True):
        check()
        m = item.enrichment
        locator = source[3][2]
        if locator not in changes and m.sent_at > cutoff:
            inputs.append((m.sent_at, source[:3], source, item.position, digest, None))
    inputs.extend(_changed(account, chat, current[chat], cutoff, check, prior, previous))
    if not inputs:
        return None
    inputs.sort(key=lambda item: item[:2])
    rows = list(_analyze(pipeline.enrichment, account, conversation, inputs, previous, cancellation, db, check))
    metrics = build_conversation_metrics(account, conversation, [item.enrichment for item, _ in rows])
    sources = tuple(entry[2] for entry in inputs)
    return AnalysisConversation(metrics, header, timestamp(cutoff),
                                tuple(rows), (coverage, sources), chat, sources)


def _analyze(stage, account, conversation, inputs, previous, cancellation, db, check):
    """Supply text only for a changed analyzer input and its declared context."""
    matched = [entry[3] for entry in inputs]
    policies = stage._input_policies
    before = max(p.preceding_messages for p in policies)
    after = max(p.following_messages for p in policies)
    chat = conversation.conversation_id
    bound = previous.metrics

    def load(index):
        _, _, source, _, _, message = inputs[index]
        if message is not None:
            return message
        row = db.execute("""SELECT message_id,text,sent_at,direction,event_kind_json,sender_platform_user_id FROM account_messages
            WHERE rowid=? AND creator_account_id=? AND chat_id=? AND is_deleted=0""",
            (source[3][2], account, chat)).fetchone()
        return CanonicalMessage.model_validate(_message_value(row, 0))

    for i, (when, _, source, match, digest, message) in enumerate(inputs):
        check()
        reused = (None,) * 3
        if match is not None:
            old = previous.rows[match][0]
            m = old.enrichment
            if all(_same_context(matched, i, match, len(previous.rows), p) for p in policies):
                if i != match:
                    old = replace(old, position=i)
                yield old, digest
                continue
            reused = tuple(value if _same_context(matched, i, match, len(previous.rows), p) else None
                           for value, p in zip((m.sentiment, m.topic_entities, m.engagement), policies, strict=True))
        start = max(0, i - before)
        context = [load(j) for j in range(start, min(len(inputs), i + after + 1))]
        results = analyze_messages(account, conversation, context,
            (stage.sentiment, stage.topics_entities, stage.engagement), stage._descriptors, cancellation,
            reuse=lambda index: reused if index == i - start else (True,) * 3)
        message, outputs = next(result for j, result in enumerate(results, start) if j == i)
        value = FactEnrichment(account_ref=bound.account_ref, conversation_ref=bound.conversation_ref,
            participant_ref=bound.participant_ref, message_ref=message_ref(account, chat, source[2]),
            sent_at=when, direction=message.direction,
            sentiment=outputs[0], topic_entities=outputs[1], engagement=outputs[2])
        yield _OrderedAnalysisInput(value, len(message.text), i), digest


def _changed(account, chat, current, cutoff, check, prior=None, previous=None):
    for row in current:
        check()
        message = CanonicalMessage.model_validate(_message_value(row, 0))
        message = message.model_copy(update={"sent_at": canonical_utc(message.sent_at)})
        if message.sent_at <= cutoff or imported_history_kind(message.event_kind, chat) == "system":
            continue
        digest = sha256(row["source_bytes"]).digest()
        i = prior.get(message_ref(account, chat, message.message_id)) if prior else None
        match = i if i is not None and digest == previous.rows[i][1] else None
        binding = source_binding(account, chat, row)
        yield (message.sent_at, binding[:3], binding,
                       match, digest, message)


def point_edit(pipeline, account, snapshot, chat, old, points, cutoff, cancellation, check, parent):
    """Locate old inputs by their canonical evidence locator, new ones by source order."""
    from bisect import bisect_left, bisect_right
    from app.analytics.graph_analysis_order import key, splice
    from app.analytics.graph_analysis_versions import detached_metrics, message_keys

    locations, current, deleted = points
    if chat in deleted:
        return None
    ref = binary(old.conversation_ref)
    order = parent.order.get(ref)
    if not order or any(p.preceding_messages or p.following_messages for p in pipeline.enrichment._input_policies):
        return None
    raw = snapshot.load_header(chat)
    if not raw:
        return None
    conversation = CanonicalConversation.model_validate(raw)
    if participant_ref(account, conversation.platform_user_id) != old.participant_ref:
        return None
    coverage = raw["acquisition_coverage"]
    header = input_header(raw)
    # A missing participant and a literal placeholder share the graph reference.
    # A changed header must reclassify the retained senders in that case.
    if header != parent.headers[ref][1] and conversation.platform_user_id == "placeholder:" + chat:
        return None
    if coverage:
        coverage.pop("generation_id")
    rows = parent.rows[ref]
    expired = bisect_right(rows, cutoff, key=lambda row: row[0].enrichment.sent_at)
    removed = set(range(expired))
    for locator in locations[chat]:
        check()
        if locator in order.locations:
            removed.add(bisect_left(rows, order.locations[locator], key=key))
    inputs = list(_changed(account, chat, current[chat], cutoff, check))
    if len(removed) == len(rows) and not inputs:
        return None
    sources = tuple(entry[2] for entry in inputs)
    fact = AnalysisConversation(detached_metrics(old, unread_count=conversation.unread_count),
        header, timestamp(cutoff), (), (coverage, sources), chat, sources)
    additions = tuple(_analyze(pipeline.enrichment, account, conversation, inputs, fact,
                               cancellation, snapshot.question_db, check))
    fact = replace(fact, rows=additions)
    edit = splice(rows, removed, ((item, binding) for _, binding, item in message_keys(fact)))
    return fact, edit
