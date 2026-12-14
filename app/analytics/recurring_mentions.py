"""Saved incoming mentions from one eligible report cut."""
from app.analytics.errors import InvalidAnalyticsRequest
from app.analytics.historical_derivation import historical_retention_cutoff
from app.analytics.nlp_literal_read import literal_unavailable
from app.analytics.nlp_literals import POLICY
from app.analytics.nlp_report_read import (
    _coverage, _page, _publication, _read_pages, _require_literal_capacity, read_page,
)
from app.models.analytics import AnalyticsWindow, WindowScope
from app.models.recurring_mentions import RecurringMentionsReport


def read(resources, policy, request, budget):
    def query(db, state, selected):
        publication = _publication(state)
        cut = publication.cut_at
        start = historical_retention_cutoff(cut)
        ref = publication.account_ref
        unavailable = None
        if selected.profile is None:
            unavailable = 'not_prepared'
        elif not any(b.task == 'concept_mentions' for b in selected.profile.bindings):
            unavailable = 'task_not_declared'
        elif selected.recovery is not None and selected.recovery.get('normalization') != POLICY.sha256:
            unavailable = 'not_prepared'
        else:
            _require_literal_capacity(db, ref)
            unavailable = literal_unavailable(db, ref)
        normalization = None if unavailable else 'sha256:' + POLICY.sha256
        if request.expected_normalization_sha256 not in (None, normalization):
            raise InvalidAnalyticsRequest('analytics_findings_request_invalid', 'This selection is unavailable.')
        window = ref, start.timestamp(), cut.timestamp()
        if unavailable:
            coverage, effective = None, AnalyticsWindow(scope=WindowScope.EFFECTIVE, start=None, end=None)
            rows, total, evidence, evidence_total = [], 0, [], 0
        else:
            coverage, effective = _coverage(db, window, state)
            rows, total, evidence, evidence_total = _read_pages(db, window, request)
        return dict(publication=publication, normalization_sha256=normalization, phrase_id=request.phrase_id,
                    requested_window=AnalyticsWindow(scope=WindowScope.REQUESTED, start=start, end=cut),
                    effective_window=effective, availability='unavailable' if unavailable else 'available',
                    unavailable_reason=unavailable, coverage=coverage,
                    row_page=_page(rows, total, request.row_offset, request.row_limit),
                    evidence=evidence, evidence_total=evidence_total)

    def present(page, hits, refs):
        items = [dict(phrase_id=hit['phrase_id'], assessment=hit['assessment'], reference=ref)
                 for hit, ref in zip(hits, refs, strict=True)]
        evidence = _page(items, page.pop('evidence_total'), request.evidence_offset, request.evidence_limit)
        return RecurringMentionsReport(**page, evidence_page=evidence)

    return read_page(resources, policy, request, budget, query, present)
