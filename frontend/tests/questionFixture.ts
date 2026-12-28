import { createQuestionApi } from '../src/services/questionApi';
import type { QuestionCatalog, QuestionPlan, QuestionResult, EvidenceContext } from '../src/analytics/questionContract';
import type { MessagePageResponse } from '../src/protocol';
import { createBridgeTransportStore } from '../src/store/transportStore';

export const ACCOUNT = 'synthetic-question-account';
export const ACCOUNT_REF = 'a1:f4b9e6888355be647493a70419d2b6320d6d58375f062450acb63246a8ff202f';
export const NOW = new Date('2026-09-19T12:00:00Z');
const digest = `sha256:${'1'.repeat(64)}`;
export const catalog: QuestionCatalog = { questions: [
  { question: 'no_later_creator_reply.v1', enabled: true, limitations: ['synthetic'] },
  { question: 'pricing_discussions.v1', enabled: false, reason: 'analytics_pricing_not_qualified' },
  { question: 'participant_activity_decline.v1', enabled: true },
] };
export const plan = { question: 'no_later_creator_reply.v1',
  start: '2026-09-18T00:00:00Z', end: NOW.toISOString(), cutoff: NOW.toISOString(), timezone: 'UTC', page_size: 50 } satisfies QuestionPlan;
export function answer(request: QuestionPlan = plan, index = 1): QuestionResult {
  const conversation = `c1:${String(index).repeat(64)}`;
  const reference = { account_ref: ACCOUNT_REF, conversation_ref: conversation,
    message_ref: `m1:${String(index).repeat(64)}`, source_revision: 7,
    source_version_digest: digest, sent_at: '2026-09-19T10:00:00Z', span: null };
  return { schema_version: 'analytics-question-result.v1', availability: 'available', counting_unit: 'conversations',
    question: { plan: { ...request, cursor: null, cutoff: NOW.toISOString() }, account_ref: ACCOUNT_REF,
      cutoff: NOW.toISOString(), retention_cutoff_exclusive: '2026-06-21T12:00:00Z', selection_clipped_by_retention: false,
      definition_digest: digest, snapshot: { account_ref: ACCOUNT_REF, source_revision: 7,
        source_snapshot_digest: digest, source_message_count: 3, retention_due_at: '2026-09-20T12:00:00Z' } },
    page: { rows: [{ account_ref: ACCOUNT_REF, conversation_ref: conversation,
      latest_evidence_at: reference.sent_at, reason: 'no_later_creator_reply', coverage: 'partial',
      evidence: [reference], evidence_truncated: false }],
      coverage: { history: 'partial', ordering: 'inferred', supported_languages: [] },
      evaluated_conversation_count: 1, undetermined_conversation_count: 0, total_matching_conversations: 1,
      has_more: false, truncated: false }, checked_at: NOW.toISOString(), next_cursor: null };
}
export function evidence(): EvidenceContext {
  const reference = answer().page.rows[0].evidence[0];
  return { schema_version: 'analytics-evidence-context.v3', expires_at: '2099-12-31T23:59:59Z', reference, conversation_title: 'Riley Morgan',
    location: { conversation_id: 'synthetic-chat', message_id: 'synthetic-message' },
    checked_at: NOW.toISOString(), anchor_index: 0, has_earlier_stored_items: false, has_later_stored_items: false,
    items: [{ reference, text: 'Synthetic <img src=x onerror=alert(1)>', direction: 'inbound', browser_span: null },
      { reference: { ...reference, message_ref: 'm1:' + '3'.repeat(64) },
        text: 'Synthetic saved conversation', direction: 'outbound', browser_span: null }] };
}
export function context() {
  return { ...createBridgeTransportStore().getState(), creatorAccountId: ACCOUNT, viewRevision: 7,
    connection: 'connected' as const, readModelState: 'realtime' as const,
    projection: { status: 'current' as const, canonical_revision: 7, projected_revision: 7, projected_at: NOW.toISOString(), reason: null } };
}
export function thread(): MessagePageResponse {
  return { creator_account_id: ACCOUNT, conversation_id: 'synthetic-chat', projection_generation: 'synthetic-history',
    read_revision: 7, generated_at: NOW.toISOString(), items: [{ message_id: 'synthetic-message',
      text: 'Synthetic saved conversation', sent_at: '2026-09-19T10:00:00Z', direction: 'inbound', sentiment: 'unknown' }],
    older_cursor: null, has_older_stored_items: false,
    conversation_coverage: { status: 'partial', boundary: null, earliest_available_at: null,
      latest_acquired_at: NOW.toISOString(), data_as_of: NOW.toISOString(), reason_code: null },
    projection: context().projection };
}

export const limitedQuestions = createQuestionApi({
  csrf: () => 'synthetic',
  fetcher: async () => Response.json({ detail: { code: 'analytics_question_limit_exceeded' } }, { status: 503 }),
});

export function stalledBody(status: number): typeof fetch {
  return async (_url, init) => new Response(new ReadableStream({
    start(controller) {
      init!.signal!.addEventListener('abort', () => controller.error(new DOMException('Cancelled', 'AbortError')));
    },
  }), { status });
}
