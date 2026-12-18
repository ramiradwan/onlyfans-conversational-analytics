"""Windowed findings from a single authenticated report."""
from base64 import b64decode
from collections import Counter
from datetime import datetime, timezone
import json

from app.analytics.errors import InvalidAnalyticsRequest
from app.analytics.nlp_report_read import ReportReadUnavailable, _page, _publication, read_page
from app.models.analytics import AnalyticsWindow, WindowScope
from app.models.insights import FindingsRequest, FindingsResponse, GroupedFindingsRequest
from app.models.nlp_literals import LiteralFindingsRequest, LiteralFindingsResponse
from app.models.nlp_observations import ObservationLinksRequest, ObservationLinksResponse
from app.nlp.navigation import navigation_identity
from app.nlp.presentation import catalogue_resolver, frozen_labels


def source_window(account, request, *, previous_start=None, all_conversations=False):
    """Report source predicates. The previous window excludes the shared boundary."""
    clauses = ['s.account_ref=:account']
    values = {'account': account}
    previous = previous_start is not None
    start, end = (previous_start, request.start_date) if previous else (request.start_date, request.end_date)
    if start is not None:
        clauses.append('s.sent_at>=:start')
        values['start'] = start.timestamp()
    if end is not None:
        clauses.append('s.sent_at<:end' if previous else 's.sent_at<=:end')
        values['end'] = end.timestamp()
    if request.direction != 'all':
        clauses.append('s.direction=:direction')
        values['direction'] = request.direction
    if not all_conversations and request.conversation_ref is not None:
        clauses.append('s.conversation_ref=:chat')
        values['chat'] = request.conversation_ref
    return ' AND '.join(clauses), values


_ASSESSMENT = "CASE WHEN f.task='message_topics' THEN s.topic_coverage ELSE s.coverage END"
_SUPPORT = f"""
    count(DISTINCT s.message_id),count(DISTINCT s.conversation_ref),
    count(DISTINCT CASE WHEN {_ASSESSMENT}='complete' THEN s.message_id END),
    count(DISTINCT CASE WHEN {_ASSESSMENT}='partial' THEN s.message_id END)
"""
_JOIN = "nlp_report_findings f JOIN nlp_report_sources s USING(account_ref,message_id)"


def _support(totals, complete):
    messages, conversations, full, partial = totals
    return dict(supporting_messages=messages, supporting_conversations=conversations,
                complete_supporting_messages=full, partial_supporting_messages=partial,
                share_of_complete_messages=full / complete if complete else None)


def _groups(db, window, navigation, tasks):
    if navigation is None:
        return None
    where, params = window
    members = [(i, group.task, category) for i, group in enumerate(navigation.groups) for category in group.member_ids]
    totals = db.execute(f"""
        SELECT json_extract(m.value,'$[0]') AS ordinal,{_SUPPORT}
        FROM json_each(:members) m CROSS JOIN nlp_report_findings f INDEXED BY nlp_report_category
          ON f.account_ref=:account AND f.task=json_extract(m.value,'$[1]')
           AND f.category_id=json_extract(m.value,'$[2]')
        CROSS JOIN nlp_report_sources s ON s.account_ref=f.account_ref AND s.message_id=f.message_id
        WHERE {where} GROUP BY ordinal
        """, dict(params, members=json.dumps(members)))
    support = {r[0]: r[1:] for r in totals}
    complete = {task['task']: task['complete_messages'] for task in tasks}
    return [dict(group_id=group.group_id, task=group.task,
                 **_support(support.get(i, (0, 0, 0, 0)), complete[group.task]))
            for i, group in enumerate(navigation.groups)]


def report_coverage(db, window, profile, scan_complete):
    where, params = window
    if where == 's.account_ref=:account':
        account = params['account']
        coverage = report_readiness_coverage(db, account, profile, scan_complete)
        low, high = db.execute(
            'SELECT min(sent_at) FROM nlp_report_sources INDEXED BY nlp_report_sources_time WHERE account_ref=?',
            (account,),
        ).fetchone()[0], db.execute(
            'SELECT max(sent_at) FROM nlp_report_sources INDEXED BY nlp_report_sources_time WHERE account_ref=?',
            (account,),
        ).fetchone()[0]
        return coverage, AnalyticsWindow(
            scope=WindowScope.EFFECTIVE,
            start=datetime.fromtimestamp(low, timezone.utc) if low is not None else None,
            end=datetime.fromtimestamp(high, timezone.utc) if high is not None else None,
        )
    coverage = {'message_topics': Counter(), 'concept_mentions': Counter()}
    first, last = [], []
    for topic, mention, size, low, high in db.execute(
            f'SELECT topic_coverage,coverage,count(*),min(sent_at),max(sent_at) '
            f'FROM nlp_report_sources s WHERE {where} GROUP BY topic_coverage,coverage', params):
        coverage['message_topics'][topic] += size
        coverage['concept_mentions'][mention] += size
        first.append(low)
        last.append(high)
    effective = AnalyticsWindow(scope=WindowScope.EFFECTIVE,
                                start=datetime.fromtimestamp(min(first), timezone.utc) if first else None,
                                end=datetime.fromtimestamp(max(last), timezone.utc) if last else None)
    return _task_coverage(coverage, profile, scan_complete), effective


def report_readiness_coverage(db, account, profile, scan_complete):
    coverage = {'message_topics': Counter(), 'concept_mentions': Counter()}
    for task, assessment, size in db.execute(
            'SELECT task,coverage,messages FROM nlp_report_task_coverage WHERE account_ref=?', (account,)):
        coverage[task][assessment or None] = size
    return _task_coverage(coverage, profile, scan_complete)


def _task_coverage(coverage, profile, scan_complete):
    tasks = {}
    for binding in profile.bindings:
        counts = coverage[binding.task]
        if counts[None]:
            raise ValueError('report_task_missing')
        size = sum(counts.values())
        availability = ('pending' if counts['pending'] or not scan_complete else
                        'partial' if size != counts['complete'] else 'current')
        tasks[binding.task] = dict(task=binding.task, availability=availability, eligible_messages=size,
                          complete_messages=counts['complete'], partial_messages=counts['partial'],
                          pending_messages=counts['pending'], failed_messages=counts['failed'],
                          unsupported_messages=counts['unsupported'], uncertain_messages=counts['uncertain'],
                          scan_complete=scan_complete)
    return tasks


def report_summary(db, window, profile, labels, scan_complete, budget):
    """Count assessments before filtering the list of conversations or evidence."""
    where, params = window
    coverage, effective = report_coverage(db, window, profile, scan_complete)
    support = {(r[0], r[1]): r[2:] for r in db.execute(
        f'SELECT f.task,f.category_id,count(*),{_SUPPORT} FROM {_JOIN} '
        f'WHERE {where} GROUP BY f.task,f.category_id', params)}
    tasks = []
    for binding in profile.bindings:
        component = profile.component(binding.component_id)
        descriptor = next(t for t in component.tasks if t.task == binding.task)
        rows = []
        for category in descriptor.enabled_ids:
            budget.check()
            label = labels[descriptor.task_contract, category]
            occurrences, *totals = support.get((binding.task, category), (0, 0, 0, 0, 0))
            rows.append(dict(category_id=category, display_label=label['display_label'],
                             label_status=label['label_status'], label_identity_sha256=label['label_identity_sha256'],
                             occurrences=occurrences, **_support(totals, coverage[binding.task]['complete_messages'])))
        tasks.append(dict(**coverage[binding.task], task_contract=descriptor.task_contract,
                          component_id=component.component_id, component_sha256='sha256:' + component.identity_digest(),
                          taxonomy=descriptor.taxonomy, rows=rows))
    return tasks, effective


def _conversations(db, account, request, *, all_conversations=True):
    where, params = source_window(account, request, all_conversations=all_conversations)
    having = ''
    if request.category_filter is not None:
        # Count every eligible message in a matching conversation.
        having = ('HAVING max(EXISTS(SELECT 1 FROM nlp_report_findings f WHERE f.account_ref=s.account_ref '
                  'AND f.message_id=s.message_id AND f.task=:task AND f.category_id=:category))')
        params.update(task=request.category_filter.task, category=request.category_filter.category_id)
    rows = db.execute(f"""
        WITH chats AS MATERIALIZED (
            SELECT s.conversation_ref,count(*) AS eligible_messages FROM nlp_report_sources s
            WHERE {where} GROUP BY s.conversation_ref {having}
        ), page AS (SELECT * FROM chats ORDER BY conversation_ref LIMIT :limit OFFSET :offset)
        SELECT page.*,total FROM (SELECT count(*) AS total FROM chats) LEFT JOIN page ON 1=1
        ORDER BY conversation_ref
        """, dict(params, limit=request.conversation_limit, offset=request.conversation_offset)).fetchall()
    total = rows[0]['total']
    items = [dict(conversation_ref=r[0], eligible_messages=r[1]) for r in rows if r[0] is not None]
    return dict(items=items, total=total, offset=request.conversation_offset, limit=request.conversation_limit,
                has_more=request.conversation_offset + len(items) < total)


def finding_page(db, window, request, *, literal=False, support=False):
    """Fetch exact locators only for the requested page, retaining the full support counts."""
    where, params = window
    order = ('source_ref,subject_id,category_id,span_start,span_end' if literal else
             'task,category_id,source_ref,span_start,span_end')
    counts = ',' + _SUPPORT if support else ''
    page = db.execute(f"""
        WITH page AS (
            SELECT f.task,f.category_id,s.source_ref,f.span_start,f.span_end,{_ASSESSMENT} AS assessment,
                   s.message_id,s.conversation_id,s.source_version,s.valid_until,s.record_sha256,s.speaker_ref,
                   f.subject_id,f.literal_key
            FROM {_JOIN} WHERE {where} ORDER BY {order} LIMIT :limit OFFSET :offset
        )
        SELECT totals.*,page.* FROM (SELECT count(*) AS total{counts} FROM {_JOIN} WHERE {where}) totals
        LEFT JOIN page ON 1=1 ORDER BY {order}
        """, dict(params, limit=request.evidence_limit, offset=request.evidence_offset)).fetchall()
    result = dict(evidence=[r for r in page if r['task'] is not None], evidence_total=page[0]['total'])
    if support:
        if request.evidence_offset > result['evidence_total']:
            raise InvalidAnalyticsRequest('analytics_findings_request_invalid', 'The selected page is unavailable.')
        result['support'] = dict(occurrences=result['evidence_total'], supporting_messages=page[0][1],
                                 supporting_conversations=page[0][2], complete_supporting_messages=page[0][3],
                                 partial_supporting_messages=page[0][4])
    return result


def require_category(tasks, category):
    if category is not None and not any(task['task'] == category.task and row['category_id'] == category.category_id
                                        for task in tasks for row in task['rows']):
        raise InvalidAnalyticsRequest(
            'analytics_findings_request_invalid', 'The selected category is unavailable for this analysis profile.')


def aggregate_categories(db, state, profile, labels, request, budget, *, navigation=None):
    account = state['account_ref']
    scanned = bool(state['scan_complete'])
    window = source_window(account, request)
    tasks, effective = report_summary(db, window, profile, labels, scanned, budget)
    category = request.category_filter
    require_category(tasks, category)
    start, end = request.start_date, request.end_date
    comparison = dict(availability='unavailable', requested_window=None, effective_window=None, tasks=[],
                      unavailable_reason='unbounded_window' if start is None or end is None else 'zero_width_window')
    previous_groups = None
    if start is not None and end is not None and start < end:
        try:
            previous_start = start - (end - start)
        except OverflowError:
            comparison['unavailable_reason'] = 'window_out_of_range'
        else:
            previous = source_window(account, request, previous_start=previous_start)
            prior, prior_window = report_summary(db, previous, profile, labels, scanned, budget)
            previous_groups = _groups(db, previous, navigation, prior)
            comparison = dict(availability='available', unavailable_reason=None, tasks=prior,
                              requested_window=AnalyticsWindow(scope=WindowScope.REQUESTED, start=previous_start, end=start),
                              effective_window=prior_window)
    where, params = window
    if category is not None:
        where += ' AND f.task=:task AND f.category_id=:category'
        params = dict(params, task=category.task, category=category.category_id)
    evidence = finding_page(db, (where, params), request)
    return dict(tasks=tasks, effective_window=effective, comparison=comparison,
                conversation_page=_conversations(db, account, request), **evidence,
                current_groups=_groups(db, window, navigation, tasks), previous_groups=previous_groups)


def _labels(selected):
    profile = selected.profile
    resolver = None
    if selected.recovery is not None:
        from app.analytics.nlp_recovery import _resolver
        data = selected.recovery['presentation']
        if data is not None:
            resolver = _resolver(profile, b64decode(data, validate=True))
    elif selected.presentation is not None:
        resolver = catalogue_resolver(profile, selected.presentation)
    return {(r['task_contract'], r['category_id']): r for r in frozen_labels(profile, resolver)}


def read(resources, policy, request, budget):
    from app.analytics import nlp_literal_read, nlp_observation_read

    if type(request) not in (FindingsRequest, GroupedFindingsRequest, LiteralFindingsRequest, ObservationLinksRequest):
        raise InvalidAnalyticsRequest('analytics_findings_request_invalid', 'The findings request is invalid.')
    try:
        request = type(request).model_validate(request)
    except ValueError:
        raise InvalidAnalyticsRequest('analytics_findings_request_invalid', 'The findings request is invalid.') from None
    literals = isinstance(request, LiteralFindingsRequest)
    observations = isinstance(request, ObservationLinksRequest)
    grouped = isinstance(request, GroupedFindingsRequest)

    def query(db, state, selected):
        profile = selected.profile
        if profile is None:
            raise ReportReadUnavailable('report_not_prepared')
        common = dict(publication=_publication(state), presentation=profile.presentation,
                      requested_window=AnalyticsWindow(scope=WindowScope.REQUESTED,
                                                      start=request.start_date, end=request.end_date),
                      direction=request.direction, conversation_ref=request.conversation_ref)
        args = db, state, profile, _labels(selected), request, budget
        if not literals:
            declared = {b.task for b in profile.bindings}
            common.update(processing_mode=selected.mode, task_availability=[
                dict(task=task, availability='declared' if task in declared else 'not_declared')
                for task in ('message_topics', 'concept_mentions')])
        if observations:
            return nlp_observation_read.observations(common, selected.recovery, *args)
        common.update(category_filter=request.category_filter)
        if literals:
            return nlp_literal_read.literals(common, selected.recovery, *args)
        declaration = (resources.findings_navigation.resolve(profile, request.expected_navigation_sha256)
                       if grouped else None)
        page = aggregate_categories(*args, navigation=declaration)
        current, previous = page.pop('current_groups'), page.pop('previous_groups')
        navigation = None
        if grouped:
            navigation = dict(availability='available' if declaration else 'not_declared',
                              declaration=declaration, policy=navigation_identity(declaration) if declaration else None,
                              current=current or [], previous=previous)
        return dict(common, **page, view='grouped' if grouped else None, navigation=navigation)

    def present(page, hits, refs):
        total = page.pop('evidence_total')
        if observations:
            items = nlp_observation_read.links(page, hits, refs)
            return ObservationLinksResponse(**page,
                link_page=_page(items, total, request.evidence_offset, request.evidence_limit))
        items = []
        for hit, ref in zip(hits, refs, strict=True):
            key = dict(subject_id=hit['subject_id']) if literals else dict(task=hit['task'])
            items.append(dict(key, category_id=hit['category_id'], assessment=hit['assessment'], reference=ref))
        model = LiteralFindingsResponse if literals else FindingsResponse
        return model(**page, evidence_page=_page(items, total, request.evidence_offset, request.evidence_limit))

    return read_page(resources, policy, request, budget, query, present)
