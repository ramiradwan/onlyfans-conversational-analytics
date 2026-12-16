import savedExample from '../../shared/nlp/application/v1/fixtures/preview-saved-recurring.json';
import type { RecurringReportRequest, RecurringReport } from '../src/analytics/recurringMentions';
import { findingsBaselineFixture } from '../src/story-only/findingsFixtures';

export const subjectId = 100;
export const normalization = `sha256:${'4'.repeat(64)}`;
export const reportRequest: RecurringReportRequest = {
  baseline: findingsBaselineFixture, subjectId: null, normalization: null, rowCursor: null, evidenceCursor: null, limit: 20,
};
export function reportFixture(request = reportRequest): RecurringReport {
  const { requested_window: _, ...b } = request.baseline;
  const rows = [{ subject_id: subjectId, literal_key: 'item', supporting_senders: 2, supporting_messages: 2, occurrences: 2 }];
  const refs = ['a', 'b'].map((id) => ({
    subject_id: subjectId, literal_key: 'item', assessment: 'complete' as const,
    reference: { report_publication: b.publication_id, account_ref: b.account_ref, conversation_ref: `c1:${id.repeat(64)}`, message_ref: `m1:${id.repeat(64)}`,
      sent_at: '2026-09-19T10:00:00Z', source_revision: b.source_revision, source_version_digest: `sha256:${'1'.repeat(64)}`, span: { start: 5, end: 9 } },
  }));
  const page = <T,>(items: T[], cursor: string | null) => {
    const offset = Number(cursor ?? 0);
    const next = offset + request.limit;
    const next_cursor = next < items.length ? String(next) : null;
    return { cursor, next_cursor, limit: request.limit, total: items.length,
      has_more: next_cursor !== null, items: items.slice(offset, next) };
  };
  return {
    schema_version: 'analytics-recurring-mentions.v3', publication: b, normalization_sha256: normalization, subject_id: request.subjectId,
    requested_window: { scope: 'requested', start: new Date(Date.parse(b.cut_at) - 90 * 86_400_000).toISOString(), end: b.cut_at },
    effective_window: { scope: 'effective', start: refs[0].reference.sent_at, end: refs[1].reference.sent_at },
    availability: 'available', unavailable_reason: null,
    coverage: { eligible_messages: 3, complete_messages: 2, partial_messages: 0, failed_messages: 0,
      pending_messages: 0, uncertain_messages: 1, unsupported_messages: 0, scan_complete: true, unrepresentable_occurrences: 0 },
    row_page: page(rows, request.rowCursor), evidence_page: page(refs, request.evidenceCursor),
  };
}

export function recurringSavedFixture() { return structuredClone(savedExample); }
