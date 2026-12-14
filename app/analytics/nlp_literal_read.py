"""Literal recurrence on an authenticated report."""
from app.analytics.errors import InvalidAnalyticsRequest
from app.analytics.nlp_literals import POLICY
from app.analytics.nlp_report_read import ReportReadUnavailable, _page


def literal_unavailable(db, account, recovery=None):
    from app.analytics import nlp_literals

    if recovery is not None and recovery.get('normalization') != POLICY.sha256:
        return 'not_prepared'
    if db.execute(
        "SELECT EXISTS(SELECT 1 FROM nlp_report_sources WHERE account_ref=? AND status='record' LIMIT 1 OFFSET ?) "
        "OR EXISTS(SELECT 1 FROM nlp_report_findings WHERE account_ref=? AND task='concept_mentions' LIMIT 1 OFFSET ?)",
        (account, nlp_literals.MAX_RECORDS, account, nlp_literals.MAX_OCCURRENCES)
    ).fetchone()[0]:
        return 'capacity'
    reason = db.execute("SELECT reason FROM nlp_report_findings WHERE account_ref=? "
                        "AND task='concept_mentions' AND reason IN ('capacity','policy_unavailable') LIMIT 1",
                        (account,)).fetchone()
    if reason:
        return 'capacity' if reason[0] == 'capacity' else 'not_prepared'
    return None


def normalization_coverage(db, window, category=None):
    where, params = window
    if category is not None:
        where += ' AND f.category_id=:focus'
        params = dict(params, focus=category)
    total, mapped, messages = db.execute(
        'SELECT count(*),count(f.node_id),count(DISTINCT s.message_id) FROM nlp_report_findings f '
        "JOIN nlp_report_sources s USING(account_ref,message_id) WHERE f.task='concept_mentions' AND " + where,
        params).fetchone()
    return dict(eligible_occurrences=total, mapped_occurrences=mapped,
                unrepresentable_occurrences=total - mapped, supporting_messages=messages)


def node_category(db, account, node):
    row = db.execute('SELECT category_id FROM nlp_report_findings WHERE account_ref=? AND node_id=? LIMIT 1',
                     (account, node)).fetchone()
    if row is None:
        raise InvalidAnalyticsRequest('analytics_findings_request_invalid',
                                      'The selected literal value is unavailable for this saved analysis.')
    return row[0]


def aggregate_literals(db, state, profile, labels, request, budget, *, recovery=None):
    from app.analytics.nlp_read_projection import (
        finding_page, report_summary, require_category, source_window,
    )
    from app.nlp.normalization import literal_type_id

    account = state['account_ref']
    window = source_window(account, request)
    tasks, effective = report_summary(db, window, profile, labels, bool(state['scan_complete']), budget)
    category = request.category_filter
    require_category(tasks, category)
    task = next((t for t in tasks if t['task'] == 'concept_mentions'), None)
    reason = 'task_not_declared' if task is None else literal_unavailable(db, account, recovery)
    result = dict(extraction=task, effective_window=effective, unavailable_reason=reason)
    if reason:
        return result

    # A category selects messages. It does not discard other mentions from a matching message.
    where, params = window
    where += ' AND f.node_id IS NOT NULL'
    if category is not None:
        where += (' AND EXISTS(SELECT 1 FROM nlp_report_findings m WHERE m.account_ref=s.account_ref '
                  'AND m.message_id=s.message_id AND m.task=:task AND m.category_id=:category)')
        params = dict(params, task=category.task, category=category.category_id)
    order = 'conversations DESC,messages DESC,occurrences DESC,node_id'
    rows = db.execute(f"""
        WITH groups AS MATERIALIZED (
            SELECT f.node_id,f.category_id,f.literal_key,count(*) AS occurrences,
                   count(DISTINCT s.conversation_ref) AS conversations,count(DISTINCT s.message_id) AS messages,
                   count(DISTINCT CASE WHEN s.coverage='complete' THEN s.message_id END) AS complete,
                   count(DISTINCT CASE WHEN s.coverage='partial' THEN s.message_id END) AS partial
            FROM nlp_report_findings f JOIN nlp_report_sources s USING(account_ref,message_id)
            WHERE {where} GROUP BY f.node_id
        ), page AS (SELECT * FROM groups ORDER BY {order} LIMIT :limit OFFSET :offset)
        SELECT page.*,total FROM (SELECT count(*) AS total FROM groups) LEFT JOIN page ON 1=1 ORDER BY {order}
        """, dict(params, limit=request.row_limit, offset=request.row_offset)).fetchall()
    items = []
    for row in rows:
        budget.check()
        if row['node_id'] is None:
            continue
        category_id = row['category_id']
        label = labels[task['task_contract'], category_id]
        items.append(dict(node_id='sha256:' + row['node_id'], category_id=category_id,
                          type_id=literal_type_id(task['task_contract'], task['taxonomy'], category_id),
                          display_label=label['display_label'], label_status=label['label_status'],
                          label_identity_sha256=label['label_identity_sha256'], literal_key=row['literal_key'],
                          supporting_messages=row['messages'], supporting_conversations=row['conversations'],
                          occurrences=row['occurrences'], complete_supporting_messages=row['complete'],
                          partial_supporting_messages=row['partial']))
    if request.node_id is not None:
        node = request.node_id.removeprefix('sha256:')
        node_category(db, account, node)
        where += ' AND f.node_id=:node'
        params = dict(params, node=node)
    page = finding_page(db, (where, params), request, literal=True)
    if request.evidence_offset > page['evidence_total']:
        raise InvalidAnalyticsRequest('analytics_findings_request_invalid', 'The selected page is unavailable.')
    return dict(result, **page, normalization_coverage=normalization_coverage(db, window),
                row_page=_page(items, rows[0]['total'], request.row_offset, request.row_limit))


def normalization(request, reason, *, topic=False):
    policy = None if topic or reason else POLICY
    identity = None if policy is None else 'sha256:' + policy.sha256
    if request.expected_normalization_sha256 not in (None, identity):
        raise ReportReadUnavailable('report_normalization_changed')
    return dict(availability='unavailable' if reason else 'available',
                normalization_policy=policy, normalization_sha256=identity)


def literals(common, recovery, db, state, profile, labels, request, budget):
    page = aggregate_literals(db, state, profile, labels, request, budget, recovery=recovery)
    reason = page['unavailable_reason']
    if reason:
        page.update(evidence=[], evidence_total=0, normalization_coverage=None,
                    row_page=_page([], 0, request.row_offset, request.row_limit))
    return dict(common, **page, node_id=request.node_id, **normalization(request, reason))
