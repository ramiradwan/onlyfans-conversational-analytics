"""Saved incoming mentions from one eligible report cut."""
from app.analytics.errors import InvalidAnalyticsRequest
from app.analytics.historical_derivation import historical_retention_cutoff
from app.analytics.nlp_literal_read import literal_unavailable
from app.analytics.nlp_literals import POLICY
from app.analytics.nlp_report_read import _coverage, _cursor_page, _fan_time, _publication, _read_pages, read_page
from app.models.analytics import AnalyticsWindow, WindowScope
from app.models.recurring_mentions import RecurringMentionsReport


def read(resources, policy, request, budget):
    def query(db, state, selected):
        publication = _publication(state)
        cut = publication.cut_at
        ref = publication.account_ref
        unavailable = None
        if selected.profile is None:
            unavailable = 'not_prepared'
        elif not any(b.task == 'concept_mentions' for b in selected.profile.bindings):
            unavailable = 'task_not_declared'
        else:
            unavailable = literal_unavailable(db, ref, selected.recovery)
        normalization = None if unavailable else 'sha256:' + POLICY.sha256
        if request.expected_normalization_sha256 not in (None, normalization):
            raise InvalidAnalyticsRequest('analytics_findings_request_invalid', 'This selection is unavailable.')
        if unavailable:
            newest = _fan_time(db, ref)
            coverage, effective = None, AnalyticsWindow(scope=WindowScope.EFFECTIVE, start=None, end=None)
            rows = _cursor_page([], 0, request.row_limit, request.row_cursor, None)
            evidence = _cursor_page([], 0, request.evidence_limit, request.evidence_cursor, None)
        else:
            coverage, effective = _coverage(db, ref, state)
            newest = effective.end
            rows, evidence = _read_pages(db, ref, request)
        period = AnalyticsWindow(scope=WindowScope.REQUESTED, start=historical_retention_cutoff(cut),
                                 end=max(cut, newest or cut))
        return dict(publication=publication, normalization_sha256=normalization, subject_id=request.subject_id,
                    requested_window=period, effective_window=effective,
                    availability='unavailable' if unavailable else 'available', unavailable_reason=unavailable,
                    coverage=coverage, row_page=rows, evidence=evidence.pop('items'), evidence_page=evidence)

    def present(page, hits, refs):
        items = [dict(subject_id=hit['subject_id'], literal_key=hit['literal_key'],
                      assessment=hit['assessment'], reference=ref)
                 for hit, ref in zip(hits, refs, strict=True)]
        return RecurringMentionsReport(**(page | {'evidence_page': page['evidence_page'] | {'items': items}}))

    return read_page(resources, policy, request, budget, query, present)
