"""An independent recurring-mentions report over canonical rows, for tests.

It uses the standard library only and imports no product code. The caller passes an open connection
because the stores are encrypted.
"""
from __future__ import annotations

import hashlib
import json
import unicodedata
from datetime import datetime, timezone

WINDOW_SECONDS = 90 * 86400
COVERAGE = ('complete', 'partial', 'pending', 'failed', 'unsupported', 'uncertain')
_PREFIXES = {'account': 'a1', 'conversation': 'c1', 'participant': 'p1', 'message': 'm1'}
_PINS = ('onlyfans-client-parity-pins/2026-10-03.1', 'onlyfans-client-parity-pins/2026-10-04.1')


def ref(domain, *parts):
    h = hashlib.sha256(b'ofca:analytics-ref:v1\0')
    name = domain.encode('ascii')
    h.update(len(name).to_bytes(2, 'big') + name)
    for part in parts:
        data = part.encode('utf-8')
        h.update(len(data).to_bytes(8, 'big') + data)
    return f'{_PREFIXES[domain]}:{h.hexdigest()}'


def instant(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)


def _instant_text(value):
    moment = instant(value)
    text = moment.strftime('%Y-%m-%dT%H:%M:%S')
    if moment.microsecond:
        text += f'.{moment.microsecond:06d}'
    return text + 'Z'


def binding(account_id, row):
    """The source binding of a live message row."""
    chat, message, text, sent_at, direction, sender, updated, content_hash, epoch, sequence = row[:10]
    payload = {'account_id': account_id, 'location': {'conversation_id': chat, 'message_id': message},
               'text': text, 'sent_at': _instant_text(sent_at), 'direction': direction, 'sender_id': sender,
               'upstream_updated_at': None if updated is None else _instant_text(updated),
               'content_hash': content_hash, 'stream_epoch': epoch, 'source_sequence': sequence}
    body = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return {'account_scope': ref('account', account_id), 'source_ref': ref('message', account_id, chat, message),
            'source_version': hashlib.sha256(b'ofca:evidence-message:v1\0' + body).hexdigest(),
            'speaker_ref': ref('participant', account_id, sender)}


def _system(document, chat):
    if not isinstance(document, str):
        return False
    try:
        value = json.loads(document)
    except ValueError:
        return False
    if not isinstance(value, dict):
        return False
    context, source = value.get('context'), value.get('source_kind_evidence')
    return (value.get('kind') == 'non_message_event' and value.get('rule_id') == 'CP-S1'
            and value.get('schema') == 'connector-history-kind/v1'
            and value.get('mapping_version') == 'onlyfans-event-kind/0.2.0'
            and value.get('evidence_standard') == 'client-parity' and value.get('evidence_state') == 'supported'
            and value.get('client_pin_set_version') in _PINS
            and isinstance(source, dict) and source.get('availability') == 'available'
            and isinstance(context, dict) and isinstance(context.get('account_id'), str)
            and bool(context['account_id']) and isinstance(context.get('generation_id'), str)
            and 0 < len(context['generation_id']) <= 256 and context.get('method') == 'GET'
            and context.get('endpoint') == '/api2/v2/chats/{id}/messages'
            and context.get('surface') == 'native-rest-message-page' and context.get('conversation_id') == chat)


# Check historical deletions separately from the current rows and tombstones.
_POPULATION = """
SELECT m.chat_id,m.message_id,m.text,m.sent_at,m.direction,m.sender_platform_user_id,m.upstream_updated_at,
       m.content_hash,m.winning_stream_epoch,m.winning_source_seq,m.event_kind_json,
       m.lifecycle_origin,m.lifecycle_started_at
  FROM account_messages AS m
  JOIN account_chats AS c ON c.creator_account_id=m.creator_account_id AND c.chat_id=m.chat_id
 WHERE m.creator_account_id=:account AND m.direction='inbound' AND m.is_deleted=0 AND c.is_deleted=0
   AND m.sender_platform_user_id=c.platform_user_id
   AND EXISTS (SELECT 1 FROM account_heads AS h WHERE h.creator_account_id=:account)
   AND length(m.text)<=65536 AND length(CAST(m.text AS BLOB))<=262144
   AND NOT EXISTS (SELECT 1 FROM entity_tombstones AS t WHERE t.creator_account_id=:account
        AND ((t.entity_kind='message' AND t.entity_id=m.message_id) OR (t.entity_kind='chat' AND t.entity_id=m.chat_id)))
"""

_SELECTION = """
SELECT s.enrollment_id,p.profile,s.state,e.state FROM findings_selections AS s
  LEFT JOIN text_analysis_enrollments AS e ON e.enrollment_id=s.enrollment_id
  LEFT JOIN text_analysis_enrollment_capsules AS p ON p.enrollment_id=s.enrollment_id
  CROSS JOIN (SELECT (SELECT installation_id FROM authoritative_pair WHERE singleton=1) AS installation_id) AS a
 WHERE s.creator_account_id=? AND (a.installation_id IS NULL OR a.installation_id=s.installation_id)
 ORDER BY s.selection_version DESC,s.installation_id LIMIT 1
"""

_CHILDREN = """
SELECT s.message_id,s.document,j.state,t.terminal_reason,m.document,j.committed_at,j.job_id,NULL
  FROM knowledge_sources AS s
  JOIN knowledge_jobs AS j ON j.job_id=s.job_id
  JOIN text_analysis_intents AS t ON t.job_id=j.job_id
  LEFT JOIN knowledge_members AS m ON m.job_id=s.job_id AND m.ordinal=s.ordinal
 WHERE s.creator_account_id=? AND t.enrollment_id=? AND t.authority_kind='license'
   AND (j.state='failed' OR (j.state='committed' AND EXISTS (SELECT 1 FROM knowledge_contributions AS k
        WHERE k.job_id=j.job_id)))
UNION ALL
SELECT r.message_id,json_object('source',json_extract(r.payload,'$.source')),t.state,t.terminal_reason,
       r.payload,k.sealed_at,k.job_id,p.document
  FROM knowledge_results AS r
  JOIN knowledge_seals AS k USING(job_id)
  JOIN text_analysis_intents AS t USING(job_id)
  JOIN knowledge_result_profiles AS p ON p.digest=k.profile_sha256
 WHERE r.creator_account_id=? AND t.enrollment_id=? AND t.authority_kind='license' AND t.state='committed'
"""


def _mentions(record):
    for task in record['tasks']:
        payload = task['result']['payload']
        if payload['task'] == 'concept_mentions':
            return payload
    raise ValueError('record without mentions')


def _later_than(value, cutoff):
    try:
        start = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return False
    return start.tzinfo is not None and start > cutoff


def incoming_inventory(connection, account_id, cut):
    cutoffs = {(kind, key): instant(at) for kind, key, at in connection.execute(
        'SELECT scope_kind,scope_key,deleted_at FROM deletion_barriers WHERE creator_account_id=?', (account_id,))}
    for chat, at in connection.execute(
            'SELECT chat_id,deleted_at FROM participant_deletion_chat_scopes WHERE creator_account_id=?', (account_id,)):
        scope = ('conversation', chat)
        when = instant(at)
        cutoffs[scope] = max(when, cutoffs.get(scope, when))
    for row in connection.execute(_POPULATION, {'account': account_id}):
        chat, message, sender = row[0], row[1], row[5]
        imported = row[11] == 'creator_import'
        if not imported and ('message', message) in cutoffs:
            continue
        scopes = ('account', '*'), ('conversation', chat), ('participant', sender), ('message', message)
        latest = max((cutoffs[scope] for scope in scopes if scope in cutoffs), default=None)
        start = row[12] if imported else row[3]
        if latest is not None and not _later_than(start, latest):
            continue
        sent = instant(row[3]).timestamp()
        if row[5].strip() and not _system(row[10], row[0]) and cut-WINDOW_SECONDS < sent:
            yield row, sent, binding(account_id, row)


def report(connection, account_id, cut, *, scan_complete=True):
    """The report at a cut in epoch seconds, in the shape the report tables are read in."""
    selection = connection.execute(_SELECTION, (account_id,)).fetchone()
    if selection is None or selection[2] != 'selected' or selection[3] not in ('enabled', 'paused', 'retired') or selection[1] is None:
        return {'availability': 'unavailable', 'reason': 'not_prepared'}
    enrollment_id, profile = selection[0], json.loads(bytes(selection[1]))
    if not any(item['task'] == 'concept_mentions' for item in profile['bindings']):
        return {'availability': 'unavailable', 'reason': 'task_not_declared'}
    children = {}
    for row in connection.execute(_CHILDREN, (account_id, enrollment_id, account_id, enrollment_id)):
        children.setdefault(row[0], []).append(tuple(row))
    counts, low, high, unrepresentable = dict.fromkeys(COVERAGE, 0), None, None, 0
    events = {}
    for row, sent, bound in incoming_inventory(connection, account_id, cut):
        current = sorted((child for child in children.get(row[1], ()) if json.loads(child[1])['source'] == bound),
                         key=lambda child: (child[5] is None, child[5] or 0, child[6]))
        committed = [child for child in current if child[2] == 'committed']
        failed = [child for child in current if child[2] == 'failed']
        if committed:
            record = json.loads(bytes(committed[0][4]))
            profile_bytes = committed[0][7]
            saved_profile = json.loads(profile_bytes) if profile_bytes is not None else record['profile']
            if (record['source'] != bound or saved_profile != profile or
                    (profile_bytes is not None and record['profile_sha256'] != hashlib.sha256(profile_bytes).hexdigest())):
                raise ValueError('record not bound to the live message')
            payload = _mentions(record)
            outcome = payload['outcome']
            coverage = ('complete' if outcome.startswith('assessed_') else 'pending' if outcome == 'unprocessed'
                        else outcome)
            assessment = 'partial' if outcome == 'partial' else 'complete'
            for finding in payload['findings']:
                start, end = finding['span']['start'], finding['span']['end']
                key = unicodedata.normalize('NFC', row[2][start:end].strip())
                if not key or len(key) > 256:
                    unrepresentable += 1
                    continue
                event = (bound['source_ref'], start, end)
                group = events.setdefault(unicodedata.normalize('NFC', key.casefold()), {})
                group.setdefault(event, (bound['speaker_ref'], assessment, sent, row[1], key))
        elif failed:
            coverage = 'unsupported' if failed[0][3] == 'unsupported_input' else 'failed'
        else:
            coverage = 'pending'
        counts[coverage] += 1
        low = sent if low is None else min(low, sent)
        high = sent if high is None else max(high, sent)
    ranked = []
    for key, group in events.items():
        senders = {value[0] for value in group.values()}
        messages = {source for source, _, _ in group}
        if len(senders) >= 2:
            ranked.append((-len(senders), -len(messages), key, len(senders), len(messages), len(group)))
    ranked.sort()
    rows, evidence = [], []
    for _, _, key, senders, messages, occurrences in ranked:
        group = events[key]
        ordered = sorted(group, key=lambda event: (-group[event][2], group[event][3], *event[1:]))
        rows.append((key, group[ordered[0]][4], senders, messages, occurrences))
        for event in ordered:
            evidence.append((key, group[event][1], *event))
    coverage = {f'{name}_messages': counts[name] for name in COVERAGE}
    coverage.update(eligible_messages=sum(counts.values()), scan_complete=scan_complete,
                    unrepresentable_occurrences=unrepresentable)
    return {'availability': 'available', 'rows': rows, 'coverage': coverage, 'evidence': evidence,
            'effective': (low, high)}
