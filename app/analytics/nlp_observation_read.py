"""Source incidence on a pinned report cut."""
from app.analytics.errors import InvalidAnalyticsRequest
from app.analytics.nlp_literal_read import normalization
from app.analytics.nlp_report_read import ReportReadUnavailable
from app.models.nlp_observations import view_identity
from app.nlp.normalization import literal_type_id


def aggregate_observations(db, state, profile, labels, request, budget, *, recovery=None):
    from app.analytics.nlp_literal_read import literal_unavailable, require_subject_category, normalization_coverage
    from app.analytics.nlp_read_projection import finding_page, report_summary, source_window

    account = state['account_ref']
    window = source_window(account, request)
    tasks, effective = report_summary(db, window, profile, labels, bool(state['scan_complete']), budget)
    literal = request.focus.kind == 'literal'
    name = 'concept_mentions' if literal else request.focus.selection.task
    task = next((t for t in tasks if t['task'] == name), None)
    topic = name == 'message_topics'
    reason = 'task_not_declared' if task is None else None
    if not reason and not topic:
        reason = literal_unavailable(db, account, recovery)
    result = dict(tasks=tasks, effective_window=effective, unavailable_reason=reason,
                  normalization_coverage=None, focus_coverage=None)
    if reason:
        return result

    category = request.focus.category_id if literal else request.focus.selection.category_id
    if literal:
        require_subject_category(db, account, request.focus.subject_id, category)
    label = next((row for row in task['rows'] if row['category_id'] == category), None)
    if label is None:
        _invalid()
    where, params = window
    where += ' AND f.task=:task AND f.category_id=:category'
    params = dict(params, task=name, category=category)
    if not topic:
        result.update(normalization_coverage=normalization_coverage(db, window),
                      focus_coverage=normalization_coverage(db, window, category))
        if literal:
            where += ' AND f.subject_id=:subject'
            params.update(subject=request.focus.subject_id)
        else:
            where += ' AND f.subject_id IS NOT NULL'
    return dict(result, target=_target(task, label),
                **finding_page(db, (where, params), request, literal=not topic, support=True))


def _invalid():
    raise InvalidAnalyticsRequest('analytics_findings_request_invalid',
                                  'The selected observation is unavailable for this saved analysis.')


def _target(task, label):
    return {key: label[key] for key in ('category_id', 'display_label', 'label_status', 'label_identity_sha256')} | {
        'task': task['task'], 'task_contract': task['task_contract'], 'taxonomy': task['taxonomy']}


def observations(common, recovery, db, state, profile, labels, request, budget):
    page = aggregate_observations(db, state, profile, labels, request, budget, recovery=recovery)
    topic = request.focus.kind == 'category' and request.focus.selection.task == 'message_topics'
    reason = page['unavailable_reason']
    if reason:
        page.update(evidence=[], evidence_total=0, target=None,
                    support=dict(occurrences=0, supporting_messages=0, supporting_conversations=0,
                                 complete_supporting_messages=0, partial_supporting_messages=0))
    status = 'not_required' if topic else 'unavailable' if reason else 'available'
    result = dict(common, **page, focus=request.focus, normalization_status=status,
                  **normalization(request, reason, topic=topic))
    identity = view_identity(result)
    if request.expected_view_sha256 not in (None, identity):
        raise ReportReadUnavailable('report_view_changed')
    return dict(result, view_sha256=identity)


def links(page, hits, refs):
    target = page.pop('target')
    publication = page['publication']
    items = []
    if not hits:
        return items
    task = next(t for t in page['tasks'] if t['task'] == target['task'])
    contract = task['task_contract']
    for hit, ref in zip(hits, refs, strict=True):
        source = dict(account_scope=publication.account_ref, source_ref=hit['source_ref'],
                      source_version=hit['source_version'], speaker_ref=hit['speaker_ref'])
        provenance = dict(publication_id=publication.publication_id, task_contract=contract,
                          extraction_record_sha256=hit['record_sha256'],
                          profile_sha256=publication.profile_sha256.removeprefix('sha256:'),
                          component_id=task['component_id'], component_sha256=task['component_sha256'].removeprefix('sha256:'),
                          taxonomy=task['taxonomy'])
        if hit['task'] == 'message_topics':
            kind, value = 'message_topic', target
        else:
            kind = 'literal_occurrence'
            value = dict(target, subject_id=hit['subject_id'], literal_key=hit['literal_key'],
                         type_id=literal_type_id(contract, task['taxonomy'], hit['category_id']))
        items.append(dict(kind=kind, source=source, target=value, reference=ref, provenance=provenance,
                          assessment=hit['assessment']))
    return items
