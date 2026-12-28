
import { z } from 'zod';

import { FindingsClientError, readBoundedFindingsJson } from './findingsClient';
import { FindingsContractError, instantMicros } from './findingsContract';
import { publication } from './findingsPublication';
import { literalKey, subjectKey } from './literalsContract';
import { evidenceKey, expectedAccountRef, reportEvidence, type ReportEvidence } from './questionContract';
import { FINDINGS } from '../config/endpoints';
import { createQuestionApi } from '../services/questionApi';
import { readStoreData } from '../services/startupReadiness';

const instant = z.string().datetime({ offset: true });
const count = z.number().int().positive().max(Number.MAX_SAFE_INTEGER);
const spelling = z.string().refine(value =>
  value.isWellFormed() && Array.from(value).length <= 256 && value.length > 0 && literalKey(value) === value);
const cursor = z.string().regex(/^[A-Za-z0-9_-]{1,512}$/);
const nextMessage = z.discriminatedUnion('state', [
  z.object({ state: z.literal('found'), reference: reportEvidence.refine(ref => ref.span === null) }).strict(),
  z.object({ state: z.enum(['none_yet', 'not_within', 'unreadable']), reference: z.null() }).strict(),
]);
const mention = z.object({
  reference: reportEvidence.refine(ref => ref.span !== null), sent_at: instant,
  literal_key: spelling, next: nextMessage,
}).strict();
const subject = z.object({
  subject_id: count, label: spelling, occurrences: count, messages: count,
  first_seen: instant, last_seen: instant, mentions: z.array(mention).min(1).max(3),
  /** Continues with the messages before the ones above. */
  earlier: cursor.nullable(),
}).strict();
const report = z.object({
  schema_version: z.literal('analytics-conversation-subjects.v1'),
  publication,
  /** The subjects and counts cover every conversation with this fan. */
  conversations: z.array(z.string()).min(1),
  normalization_sha256: z.string().regex(/^sha256:[0-9a-f]{64}$/).nullable(),
  effective_window: z.object({ scope: z.literal('effective'), start: instant.nullable(), end: instant.nullable() }).strict(),
  availability: z.enum(['available', 'unavailable']),
  expires_at: instant.nullable(),
  unavailable_reason: z.enum(['task_not_declared', 'not_prepared', 'capacity',
    'participant_unavailable', 'no_saved_sources', 'assessment_incomplete']).nullable(),
  /** This fan's messages, on the first page of the subjects. The total only comes while more than a few of them are unread. */
  reading: z.object({ complete: z.boolean(), unread: z.number().int().nonnegative(), messages: count.nullable(), paused: z.boolean() }).strict().nullable(),
  row_page: z.object({ items: z.array(subject).max(20), next_cursor: cursor.nullable(), has_more: z.boolean() }).strict(),
}).strict();

export type ConversationSubjectsPage = z.infer<typeof report>;
/** The shown pages together. */
export type ConversationSubjectsReport = ConversationSubjectsPage & { reading: NonNullable<ConversationSubjectsPage['reading']> };
export type FanSubject = z.infer<typeof subject>;
/** With a subject, the cursor continues with its earlier messages. Without one, it continues the list. */
type PageRequest = { account: string; conversationId: string; subjectId?: number; rowCursor?: string | null; normalization?: string | null };

function check(condition: unknown): asserts condition {
  if (!condition) throw new FindingsContractError();
}

const refusal = z.object({ detail: z.object({ code: z.string() }) });

/** A refused report has messages that are being removed, so nothing of it may stay on the screen. */
export const refusedReport = () => new FindingsClientError('building', 'This report is changing.');

async function readFailure(response: Response, request: PageRequest) {
  const { status } = response;
  if (status === 401 || status === 403) return new FindingsClientError('unavailable', 'Your session ended.');
  const { data } = refusal.safeParse(await readBoundedFindingsJson(response, 4096).catch(() => null));
  if (status === 503 && data?.detail.code.startsWith('report_')) return refusedReport();
  // A newer report refuses the cursor of the last one, so the read starts again.
  return new FindingsClientError('error', 'The report could not be read.', status >= 500 || Boolean(request.rowCursor));
}

async function verifyReport(value: unknown, request: PageRequest): Promise<ConversationSubjectsPage> {
  const page = report.parse(value);
  check(page.publication.account_ref === await expectedAccountRef(request.account)
    && page.conversations.includes(request.conversationId));
  check(!request.normalization || page.normalization_sha256 === request.normalization);
  const { start, end } = page.effective_window;
  const { items, next_cursor, has_more } = page.row_page;
  const { reading } = page;
  check((reading === null) === Boolean(request.rowCursor));
  check(!reading || (!reading.complete || reading.unread === 0)
    && (reading.messages === null || reading.unread > 0 && reading.unread <= reading.messages));
  const available = page.availability === 'available';
  check(available === (page.normalization_sha256 !== null) && available === (page.unavailable_reason === null));
  check(has_more === (next_cursor !== null) && (!has_more || (items.length > 0 && next_cursor !== request.rowCursor)));
  if (!available) {
    check(items.length === 0 && !has_more && start === null && end === null && page.expires_at === null);
    return page;
  }
  check(!request.subjectId || items.length === 1 && !has_more && items[0].subject_id === request.subjectId);
  check(start !== null && end !== null && instantMicros(start) <= instantMicros(end));
  const lower = instantMicros(start), upper = instantMicros(end);
  const seen = new Set<number>();
  let previous = upper;
  for (const row of items) {
    const newest = row.mentions[0];
    const last = instantMicros(row.last_seen), first = instantMicros(row.first_seen);
    check(last <= previous && !seen.has(row.subject_id) && row.messages <= row.occurrences
      && row.mentions.length <= row.messages && row.label === newest.literal_key && row.earlier !== request.rowCursor
      && first >= lower && (request.subjectId ? instantMicros(newest.sent_at) <= last : instantMicros(newest.sent_at) === last));
    seen.add(row.subject_id);
    previous = last;
    let previousMention = last;
    const refs = new Set<string>();
    for (const item of row.mentions) {
      const ref = item.reference;
      const at = instantMicros(item.sent_at);
      const key = evidenceKey(ref);
      check(at >= first && at <= previousMention && at === instantMicros(ref.sent_at)
        && subjectKey(item.literal_key) === subjectKey(row.label) && !refs.has(key));
      check(ref.account_ref === page.publication.account_ref && ref.report_publication === page.publication.publication_id
        && ref.source_revision === page.publication.source_revision);
      previousMention = at;
      refs.add(key);
      if (item.next.state === 'found') {
        const next = item.next.reference;
        check(next.account_ref === ref.account_ref && next.report_publication === ref.report_publication
          && next.source_revision === ref.source_revision && next.conversation_ref === ref.conversation_ref
          && next.message_ref !== ref.message_ref && instantMicros(next.sent_at) >= at);
      }
    }
  }
  return page;
}

export function createConversationSubjectsClient(fetcher = globalThis.fetch.bind(globalThis)) {
  const sources = createQuestionApi({ fetcher, store: 'fan' });
  return {
    evidence: (reference: ReportEvidence, signal: AbortSignal) => sources.evidence(reference, signal, false),
    async read(request: PageRequest, signal: AbortSignal) {
      const params = new URLSearchParams({ request_version: 'analytics-findings-request.v1', conversation_id: request.conversationId });
      if (request.subjectId) params.set('subject_id', String(request.subjectId));
      if (request.rowCursor) params.set('row_cursor', request.rowCursor);
      if (request.normalization) params.set('expected_normalization_sha256', request.normalization);
      const response = await readStoreData('fan', fetcher, FINDINGS + '/conversation-subjects?' + params, {
        credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal, headers: { Accept: 'application/json' },
      });
      if (!response.ok) throw await readFailure(response, request);
      return verifyReport(await readBoundedFindingsJson(response), request);
    },
  };
}
