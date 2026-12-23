import { z } from 'zod';

import type { AnalyticsDateRange } from './analyticsReadModel';

const count = z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER);
export const publicationId = z.string().regex(/^[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}$/);
export const publication = z.object({
  schema_version: z.literal('analytics-findings-publication.v1'),
  publication_id: publicationId,
  publication_revision: count.min(1),
  account_ref: z.string().regex(/^a1:[0-9a-f]{64}$/),
  profile_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/).nullable(),
  source_revision: count,
  cut_at: z.string().datetime({ offset: true }),
}).strict();
export type FindingsPublication = z.infer<typeof publication>;

const coverage = z.object({
  task: z.enum(['message_topics', 'concept_mentions']),
  availability: z.enum(['current', 'partial', 'pending']),
  eligible_messages: count, complete_messages: count, partial_messages: count,
  pending_messages: count, failed_messages: count, unsupported_messages: count, uncertain_messages: count,
  scan_complete: z.boolean(),
}).strict().refine(c => c.eligible_messages === c.complete_messages + c.partial_messages + c.pending_messages
  + c.failed_messages + c.unsupported_messages + c.uncertain_messages);

export const findingsReadiness = z.object({
  schema_version: z.literal('analytics-findings-readiness.v1'),
  publication,
  availability: z.enum(['available', 'unavailable']),
  unavailable_reason: z.literal('not_prepared').nullable(),
  processing_mode: z.enum(['enabled', 'paused']).nullable(),
  coverage: z.array(coverage).max(2),
}).strict().refine(r => {
  const available = r.availability === 'available';
  return available === (r.coverage.length > 0) && available === (r.processing_mode !== null)
    && available === (r.unavailable_reason === null) && (!available || r.publication.profile_sha256 !== null)
    && new Set(r.coverage.map(c => c.task)).size === r.coverage.length;
});

export function findingsScope(report: FindingsPublication, range?: AnalyticsDateRange) {
  return {
    ...report,
    requested_window: {
      scope: 'requested' as const,
      start: range?.startDate ? new Date(`${range.startDate}T00:00:00.000Z`).toISOString() : null,
      end: range?.endDate ? new Date(`${range.endDate}T23:59:59.999Z`).toISOString() : null,
    },
  };
}
export type FindingsScope = ReturnType<typeof findingsScope>;

export function samePublication(actual: FindingsPublication, expected: FindingsPublication) {
  return actual.profile_sha256 !== null && actual.publication_id === expected.publication_id
    && actual.publication_revision === expected.publication_revision && actual.account_ref === expected.account_ref
    && actual.profile_sha256 === expected.profile_sha256 && actual.source_revision === expected.source_revision
    && actual.cut_at === expected.cut_at && actual.schema_version === expected.schema_version;
}

export function reportPin(report: Pick<FindingsPublication, 'publication_id'>) {
  return { request_version: 'analytics-findings-request.v1' as const, expected_publication_id: report.publication_id };
}
