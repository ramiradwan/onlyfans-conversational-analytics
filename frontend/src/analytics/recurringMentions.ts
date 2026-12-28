import { z } from 'zod';

import { readBoundedFindingsJson } from './findingsClient';
import { instantMicros } from './findingsContract';
import { publication, samePublication, reportPin, type FindingsPublication } from './findingsPublication';
import { literalKey, subjectKey } from './literalsContract';
import { evidenceKey, reportEvidence } from './questionContract';
import { FINDINGS } from '../config/endpoints';
import { createQuestionApi } from '../services/questionApi';
import { readStoreData } from '../services/startupReadiness';

const count = z.number().int().min(0).max(Number.MAX_SAFE_INTEGER);
const digest = z.string().regex(/^sha256:[0-9a-f]{64}$/);
const instant = z.string().datetime({ offset: true });
const windowRange = z.object({ scope: z.enum(['requested', 'effective']), start: instant.nullable(), end: instant.nullable() }).strict();
const coverage = z.object({
  eligible_messages: count, complete_messages: count, partial_messages: count, pending_messages: count,
  failed_messages: count, uncertain_messages: count, unsupported_messages: count, scan_complete: z.boolean(),
  unrepresentable_occurrences: count,
}).strict();
const subject = count.min(1);
const cursor = z.string().regex(/^[A-Za-z0-9_-]{1,512}$/);
const exactSpelling = z.string().refine((s) => s.isWellFormed() && s.length > 0 && Array.from(s).length <= 256 && literalKey(s) === s);
const row = z.object({
  subject_id: subject, literal_key: exactSpelling,
  supporting_senders: count.min(2), supporting_messages: count.min(2), occurrences: count.min(2),
}).strict().refine((r) => r.supporting_senders <= r.supporting_messages && r.supporting_messages <= r.occurrences);
const evidence = z.object({
  subject_id: subject, literal_key: exactSpelling, assessment: z.enum(['complete', 'partial']), reference: reportEvidence.refine((r) => r.span != null),
}).strict();
const paging = { cursor: cursor.nullable(), next_cursor: cursor.nullable(), limit: count.min(1).max(100), total: count, has_more: z.boolean() };
const reportSchema = z.object({
  schema_version: z.literal('analytics-recurring-mentions.v3'), publication,
  normalization_sha256: digest.nullable(), subject_id: subject.nullable(), requested_window: windowRange, effective_window: windowRange,
  availability: z.enum(['available', 'unavailable']), unavailable_reason: z.enum(['task_not_declared', 'not_prepared', 'capacity']).nullable(), coverage: coverage.nullable(),
  row_page: z.object({ ...paging, items: z.array(row).max(100) }).strict(),
  evidence_page: z.object({ ...paging, items: z.array(evidence).max(100) }).strict(),
}).strict();
export const paidInsightsCapability = z.object({
  schema_version: z.literal('paid-insights-pilot.v1'), profile_sha256: z.string().regex(/^[0-9a-f]{64}$/),
  can_acquire_preview: z.boolean(), can_preview: z.boolean(), can_purchase: z.boolean(), can_process: z.boolean(),
}).strict();
export type PaidInsightsCapability = z.infer<typeof paidInsightsCapability>;
export type RecurringReport = z.infer<typeof reportSchema>;
export type RecurringRow = z.infer<typeof row>;
export type RecurringReportRequest = {
  baseline: FindingsPublication;
  subjectId: number | null; normalization: string | null;
  rowCursor: string | null; evidenceCursor: string | null; limit: number;
};

function check(condition: unknown): asserts condition {
  if (!condition) throw new Error('The saved recurring mentions could not be verified.');
}
// Python ranks normalized spellings by Unicode scalar, including characters outside the BMP.
function phraseBefore(left: string, right: string) {
  const a = Array.from(left), b = Array.from(right);
  for (let i = 0; i < Math.min(a.length, b.length); i++) {
    if (a[i] !== b[i]) return a[i].codePointAt(0)! < b[i].codePointAt(0)!;
  }
  return a.length < b.length;
}
export function parseRecurringReport(value: unknown, request: RecurringReportRequest): RecurringReport {
  const report = reportSchema.parse(value);
  const { baseline } = request;
  check(samePublication(report.publication, baseline));
  check(report.subject_id === request.subjectId && (request.normalization === null || report.normalization_sha256 === request.normalization));
  const { requested_window: period, effective_window: assessed } = report;
  check(period.scope === 'requested' && period.start !== null && period.end !== null && assessed.scope === 'effective');
  const lower = instantMicros(period.start), cutoff = instantMicros(period.end);
  const publicationCut = instantMicros(baseline.cut_at);
  check(publicationCut - lower === 90n * 86400_000_000n);
  check((assessed.start === null) === (assessed.end === null));
  if (assessed.start !== null && assessed.end !== null) {
    const first = instantMicros(assessed.start), last = instantMicros(assessed.end);
    check(first > lower && last <= cutoff && first <= last);
  }
  if (report.availability === 'available') {
    check(cutoff === (assessed.end !== null && instantMicros(assessed.end) > publicationCut
      ? instantMicros(assessed.end) : publicationCut));
  } else check(cutoff >= publicationCut);
  check((report.availability === 'available') === (report.normalization_sha256 !== null));
  check((report.availability === 'unavailable') === (report.unavailable_reason !== null));
  check((report.availability === 'available') === (report.coverage !== null));
  if (report.coverage) {
    const c = report.coverage;
    check([c.complete_messages, c.partial_messages, c.pending_messages, c.failed_messages, c.uncertain_messages, c.unsupported_messages]
      .reduce((sum, n) => sum + BigInt(n), 0n) === BigInt(c.eligible_messages));
  }
  const pages = [report.row_page, report.evidence_page];
  for (const [index, page] of pages.entries()) {
    check(page.cursor === (index === 0 ? request.rowCursor : request.evidenceCursor) && page.limit === request.limit);
    check(page.items.length <= Math.min(page.limit, page.total)
      && page.has_more === (page.next_cursor !== null)
      && (!page.has_more || (page.next_cursor !== page.cursor && page.items.length === page.limit))
      && (page.cursor !== null || page.items.length === Math.min(page.limit, page.total)));
    if (report.availability === 'unavailable') check(page.total === 0);
  }
  check(new Set(report.row_page.items.map((item) => item.subject_id)).size === report.row_page.items.length);
  check(new Set(report.row_page.items.map((item) => subjectKey(item.literal_key))).size === report.row_page.items.length);
  for (const [index, item] of report.row_page.items.entries()) {
    check(report.coverage && item.supporting_messages <= report.coverage.complete_messages + report.coverage.partial_messages);
    const previous = report.row_page.items[index - 1];
    if (previous) check(previous.supporting_senders > item.supporting_senders || previous.supporting_senders === item.supporting_senders
      && (previous.supporting_messages > item.supporting_messages || previous.supporting_messages === item.supporting_messages && phraseBefore(subjectKey(previous.literal_key), subjectKey(item.literal_key))));
  }
  const seen = new Set<string>();
  for (const item of report.evidence_page.items) {
    const ref = item.reference, key = JSON.stringify([item.subject_id, evidenceKey(ref)]);
    check(!seen.has(key) && ref.report_publication === baseline.publication_id && ref.account_ref === baseline.account_ref && ref.source_revision === baseline.source_revision
      && (request.subjectId === null || item.subject_id === request.subjectId) && ref.span != null && ref.span.end <= 131_072);
    const parent = report.row_page.items.find((row) => row.subject_id === item.subject_id);
    check(!parent || subjectKey(parent.literal_key) === subjectKey(item.literal_key));
    const sentAt = instantMicros(ref.sent_at);
    check(assessed.start !== null && assessed.end !== null &&
      sentAt >= instantMicros(assessed.start) && sentAt <= instantMicros(assessed.end));
    seen.add(key);
  }
  return report;
}

export class ReportPublicationChanged extends Error {}

export const savedPhraseGroupingUnavailable = 'We can’t show phrases for this report.';
export const savedReportReadError = 'We couldn’t open the saved report.';

const changedPublication = z.object({ detail: z.object({ code: z.literal('report_publication_changed') }) });

export function createRecurringMentionsClient(fetcher = globalThis.fetch.bind(globalThis)) {
  const sources = createQuestionApi({ fetcher, store: 'findings' });
  const get = (url: string, signal: AbortSignal, access = false) => readStoreData('findings', fetcher, url, {
    method: 'GET', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
    headers: { Accept: 'application/json' }, signal,
  }, access);
  return {
    evidence: sources.evidence,
    async capability(signal: AbortSignal): Promise<PaidInsightsCapability | null> {
      // Access determines which report to show while the data is opening.
      const response = await get('/api/v1/nlp/paid-insights', signal, true);
      if (response.status === 401 || response.status === 403 || response.status === 404) return null;
      check(response.ok);
      return paidInsightsCapability.parse(await readBoundedFindingsJson(response));
    },
    async report(request: RecurringReportRequest, signal: AbortSignal): Promise<RecurringReport> {
      const params = new URLSearchParams({
        ...reportPin(request.baseline),
        row_limit: String(request.limit), evidence_limit: String(request.limit),
      });
      if (request.rowCursor !== null) params.set('row_cursor', request.rowCursor);
      if (request.evidenceCursor !== null) params.set('evidence_cursor', request.evidenceCursor);
      if (request.subjectId !== null) params.set('subject_id', String(request.subjectId));
      if (request.normalization !== null) params.set('expected_normalization_sha256', request.normalization);
      const response = await get(`${FINDINGS}/recurring-mentions?${params}`, signal);
      if (response.status === 503 && changedPublication.safeParse(await readBoundedFindingsJson(response, 4096)).success) {
        throw new ReportPublicationChanged();
      }
      check(response.ok);
      return parseRecurringReport(await readBoundedFindingsJson(response), request);
    },
  };
}
export type RecurringMentionsClient = ReturnType<typeof createRecurringMentionsClient>;

/** Both the early row and the finished report open the same saved evidence. */
export async function resolveRecurringQuote(client: RecurringMentionsClient, report: RecurringReport,
  row: RecurringRow, reference: RecurringReport['evidence_page']['items'][number]['reference'], signal: AbortSignal) {
  const evidence = report.evidence_page.items.find(item => item.subject_id === row.subject_id && evidenceKey(item.reference) === evidenceKey(reference));
  check(report.row_page.items.some(item => item.subject_id === row.subject_id && item.literal_key === row.literal_key)
    && evidence && subjectKey(evidence.literal_key) === subjectKey(row.literal_key));
  const context = await client.evidence(reference, signal);
  const source = context.items[context.anchor_index];
  const span = source.browser_span;
  check(span && source.direction === 'inbound' && literalKey(source.text.slice(span.start, span.end)) === evidence.literal_key);
  return context;
}

/** Read all pages of the same published report before offering its local download. */
export async function exportRecurringReport(client: RecurringMentionsClient, baseline: RecurringReportRequest['baseline'],
  original: RecurringReport, signal: AbortSignal) {
  check(original.availability === 'available' && original.normalization_sha256 !== null);
  const phrases: RecurringRow[] = [], references: RecurringReport['evidence_page']['items'] = [];
  let rowCursor: string | null = null, evidenceCursor: string | null = null;
  let rowTotal: number | undefined, evidenceTotal: number | undefined;
  let rowsDone = false, evidenceDone = false;
  while (!rowsDone || !evidenceDone) {
    signal.throwIfAborted();
    const page = await client.report({ baseline, subjectId: null, normalization: original.normalization_sha256,
      rowCursor, evidenceCursor, limit: 100 }, signal);
    check(samePublication(page.publication, original.publication) && page.availability === 'available');
    check((rowTotal === undefined || rowTotal === page.row_page.total) && (evidenceTotal === undefined || evidenceTotal === page.evidence_page.total));
    rowTotal = page.row_page.total; evidenceTotal = page.evidence_page.total;
    if (!rowsDone) {
      phrases.push(...page.row_page.items);
      rowCursor = page.row_page.next_cursor;
      rowsDone = rowCursor === null;
      check(phrases.length <= rowTotal && (rowsDone ? phrases.length === rowTotal : phrases.length < rowTotal));
    }
    if (!evidenceDone) {
      references.push(...page.evidence_page.items);
      evidenceCursor = page.evidence_page.next_cursor;
      evidenceDone = evidenceCursor === null;
      check(references.length <= evidenceTotal && (evidenceDone ? references.length === evidenceTotal : references.length < evidenceTotal));
    }
  }
  signal.throwIfAborted();
  check(new Set(phrases.map((item) => item.subject_id)).size === phrases.length
    && new Set(references.map((item) => JSON.stringify([item.subject_id, evidenceKey(item.reference)]))).size === references.length);
  const counts = new Map(phrases.map((item) => [item.subject_id, {
    key: subjectKey(item.literal_key), occurrences: 0, messages: new Set<string>(),
  }]));
  for (const { subject_id, literal_key, reference } of references) {
    const counted = counts.get(subject_id); check(counted && counted.key === subjectKey(literal_key));
    counted.occurrences += 1; counted.messages.add(reference.message_ref);
  }
  for (const item of phrases) {
    const counted = counts.get(item.subject_id)!;
    check(counted.occurrences === item.occurrences && counted.messages.size === item.supporting_messages);
  }
  return { schema_version: 'recurring-mentions-export.v3', period: original.requested_window, coverage: original.coverage,
    publication: original.publication,
    normalization_sha256: original.normalization_sha256, phrases, sources: references };
}
