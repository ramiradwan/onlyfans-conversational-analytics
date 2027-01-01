import { z } from 'zod';

import { failedRead, readBoundedFindingsJson } from './findingsClient';
import { FindingsContractError, instantMicros } from './findingsContract';
import { publication, samePublication, reportPin, type FindingsPublication } from './findingsPublication';
import { literalKey, subjectKey } from './literalsContract';
import { evidenceKey, reportEvidence } from './questionContract';
import { FINDINGS } from '../config/endpoints';
import { createQuestionApi } from '../services/questionApi';
import { ownRead, readStoreData, type ReadSignal } from '../services/startupReadiness';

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
const phrase = z.object({
  subject_id: subject, literal_key: exactSpelling,
  supporting_senders: count.min(2), supporting_messages: count.min(2), occurrences: count.min(2),
}).strict().refine((r) => r.supporting_senders <= r.supporting_messages && r.supporting_messages <= r.occurrences);
const occurrence = z.object({
  subject_id: subject, literal_key: exactSpelling, assessment: z.enum(['complete', 'partial']), reference: reportEvidence.refine((r) => r.span != null),
}).strict();
const speaker = z.string().regex(/^p1:[0-9a-f]{64}$/);
const evidence = occurrence.extend({
  passage_start: count.optional(), text: z.string().max(2050), browser_span: z.object({ start: count, end: count }).strict(),
  conversation_title: z.string().min(1), speaker_ref: speaker, additional_messages: count,
  stored_version_kept: z.boolean().optional(),
}).superRefine((item, ctx) => {
  const span = item.reference.span!, browser = item.browser_span;
  const points = Array.from(item.text);
  const offset = (item.passage_start ?? 0) - (item.passage_start ? 1 : 0);
  const positionMatches = span.start >= offset && span.end <= points.length + offset
    && browser.start === points.slice(0, span.start - offset).join('').length
    && browser.end === points.slice(0, span.end - offset).join('').length;
  // A span with over 1,024 characters of surrounding whitespace is reduced to the phrase itself.
  if ((!positionMatches && span.end - span.start <= 1024) || browser.end > item.text.length
    || literalKey(item.text.slice(browser.start, browser.end)) !== item.literal_key) {
    ctx.addIssue({ code: 'custom', message: 'The marked phrase changed.' });
  }
});
const row = phrase.safeExtend({ preview: evidence });
const paging = { cursor: cursor.nullable(), next_cursor: cursor.nullable(), limit: count.min(1).max(100), total: count, has_more: z.boolean() };
const common = {
  publication, normalization_sha256: digest.nullable(), subject_id: subject.nullable(), requested_window: windowRange, effective_window: windowRange,
  availability: z.enum(['available', 'unavailable']), unavailable_reason: z.enum(['task_not_declared', 'not_prepared', 'capacity']).nullable(), coverage: coverage.nullable(),
};
const reportSchema = z.object({
  ...common, schema_version: z.literal('analytics-recurring-mentions.v4'), speaker_ref: speaker.nullable(), expires_at: instant.nullable(),
  row_page: z.object({ ...paging, items: z.array(row).max(40) }).strict(),
  evidence_page: z.object({ ...paging, items: z.array(evidence).max(40) }).strict(),
}).strict();
// The exported file contains every occurrence. Names and message bodies stay in the app.
const exportSchema = z.object({
  ...common, schema_version: z.literal('analytics-recurring-export.v1'),
  row_page: z.object({ ...paging, items: z.array(phrase).max(100) }).strict(),
  evidence_page: z.object({ ...paging, items: z.array(occurrence).max(100) }).strict(),
}).strict();
export const paidInsightsCapability = z.object({
  schema_version: z.literal('paid-insights-pilot.v1'), profile_sha256: z.string().regex(/^[0-9a-f]{64}$/),
  can_acquire_preview: z.boolean(), can_preview: z.boolean(), can_purchase: z.boolean(), can_process: z.boolean(),
}).strict();
export type PaidInsightsCapability = z.infer<typeof paidInsightsCapability>;
export type RecurringReport = z.infer<typeof reportSchema>;
export type RecurringExportPage = z.infer<typeof exportSchema>;
export type MentionEvidence = z.infer<typeof evidence>;
export type RecurringRow = z.infer<typeof row>;
export type RecurringReportRequest = {
  baseline: FindingsPublication;
  subjectId: number | null; normalization: string | null;
  rowCursor: string | null; evidenceCursor: string | null; limit: number;
  speakerRef?: string; evidenceLimit?: number;
};

function check(condition: unknown): asserts condition {
  if (!condition) throw new FindingsContractError();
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
  checkPage(report, request);
  const { row_page: rows, evidence_page: messages } = report;
  check(report.speaker_ref === (request.speakerRef ?? null));
  if (report.availability === 'available') {
    check(report.subject_id === (request.subjectId ?? rows.items[0]?.subject_id ?? null));
    const selected = rows.items.find(row => row.subject_id === report.subject_id);
    if (selected && !request.speakerRef) check(messages.total === selected.supporting_senders);
    if (!report.subject_id) check(messages.total === 0);
  }
  for (const row of rows.items) {
    check(row.preview.subject_id === row.subject_id && subjectKey(row.preview.literal_key) === subjectKey(row.literal_key));
    check(row.preview.additional_messages <= row.supporting_messages - row.supporting_senders);
  }
  const speakers = new Set<string>();
  for (const item of messages.items) {
    check(item.subject_id === report.subject_id);
    if (request.speakerRef) check(item.speaker_ref === request.speakerRef && item.additional_messages === 0);
    else check(!speakers.has(item.speaker_ref));
    speakers.add(item.speaker_ref);
  }
  return report;
}

function checkPage(report: RecurringReport | RecurringExportPage, request: RecurringReportRequest) {
  const { baseline } = request;
  check(samePublication(report.publication, baseline));
  check(request.normalization === null || report.normalization_sha256 === request.normalization);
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
    check(page.cursor === (index === 0 ? request.rowCursor : request.evidenceCursor) && page.limit === (index === 0 ? request.limit : request.evidenceLimit ?? request.limit));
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
  const previews = report.schema_version === 'analytics-recurring-mentions.v4' ? report.row_page.items.map(row => row.preview) : [];
  for (const item of [...report.evidence_page.items, ...previews]) {
    const preview = previews.some(value => value === item);
    const ref = item.reference, key = JSON.stringify([item.subject_id, evidenceKey(ref)]);
    check((preview || !seen.has(key)) && ref.report_publication === baseline.publication_id && ref.account_ref === baseline.account_ref && ref.source_revision === baseline.source_revision
      && (preview || request.subjectId === null || item.subject_id === request.subjectId) && ref.span != null && ref.span.end <= 131_072);
    const parent = report.row_page.items.find((row) => row.subject_id === item.subject_id);
    check(!parent || subjectKey(parent.literal_key) === subjectKey(item.literal_key));
    const sentAt = instantMicros(ref.sent_at);
    check(assessed.start !== null && assessed.end !== null &&
      sentAt >= instantMicros(assessed.start) && sentAt <= instantMicros(assessed.end));
    seen.add(key);
  }
}

export class ReportPublicationChanged extends Error {}

export const savedPhraseGroupingUnavailable = 'We can’t show phrases for this report.';

const changedPublication = z.object({ detail: z.object({ code: z.literal('report_publication_changed') }) });

export function createRecurringMentionsClient(fetcher = globalThis.fetch.bind(globalThis)) {
  const sources = createQuestionApi({ fetcher, store: 'findings' });
  const get = (url: string, signal?: ReadSignal, access = false) => readStoreData('findings', fetcher, url, {
    method: 'GET', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
    headers: { Accept: 'application/json' }, signal,
  }, access);
  async function readPage(request: RecurringReportRequest, signal?: ReadSignal, exporting = false) {
    const params = new URLSearchParams({
      ...reportPin(request.baseline),
      row_limit: String(request.limit), evidence_limit: String(request.evidenceLimit ?? request.limit),
    });
    if (exporting) params.set('view', 'export');
    if (request.speakerRef) params.set('speaker_ref', request.speakerRef);
    if (request.rowCursor !== null) params.set('row_cursor', request.rowCursor);
    if (request.evidenceCursor !== null) params.set('evidence_cursor', request.evidenceCursor);
    if (request.subjectId !== null) params.set('subject_id', String(request.subjectId));
    if (request.normalization !== null) params.set('expected_normalization_sha256', request.normalization);
    const response = await get(`${FINDINGS}/recurring-mentions?${params}`, signal);
    if (response.status === 503 && changedPublication.safeParse(await readBoundedFindingsJson(response, 4096).catch(() => null)).success) {
      throw new ReportPublicationChanged();
    }
    if (!response.ok) throw failedRead(response.status);
    return readBoundedFindingsJson(response);
  }
  return {
    evidence: sources.evidence,
    async capability(signal: AbortSignal): Promise<PaidInsightsCapability | null> {
      // Access determines which report to show while the data is opening.
      const response = await get('/api/v1/nlp/paid-insights', ownRead(signal), true);
      if (response.status === 401 || response.status === 403 || response.status === 404) return null;
      check(response.ok);
      return paidInsightsCapability.parse(await readBoundedFindingsJson(response));
    },
    async exportPage(request: RecurringReportRequest, signal: AbortSignal) {
      const result = exportSchema.parse(await readPage(request, ownRead(signal), true));
      check(result.subject_id === null);
      checkPage(result, request);
      return result;
    },
    async report(request: RecurringReportRequest, signal?: ReadSignal) {
      return parseRecurringReport(await readPage(request, signal), request);
    },
  };
}

export type RecurringMentionsClient = ReturnType<typeof createRecurringMentionsClient>;

export async function readEarlier(client: RecurringMentionsClient, report: RecurringReport, item: MentionEvidence,
  signal: ReadSignal, evidenceCursor: string | null = null) {
  const page = await client.report({ baseline: report.publication, normalization: report.normalization_sha256,
    subjectId: item.subject_id, speakerRef: item.speaker_ref, rowCursor: report.row_page.cursor, evidenceCursor, limit: 20 }, signal);
  signal.throwIfAborted();
  check(page.evidence_page.total === item.additional_messages && page.speaker_ref === item.speaker_ref
    && (!page.expires_at || Date.parse(page.expires_at) > Date.now()));
  return page;
}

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
  const phrases: RecurringExportPage['row_page']['items'] = [], references: RecurringExportPage['evidence_page']['items'] = [];
  let rowCursor: string | null = null, evidenceCursor: string | null = null;
  let rowTotal: number | undefined, evidenceTotal: number | undefined;
  let rowsDone = false, evidenceDone = false;
  while (!rowsDone || !evidenceDone) {
    signal.throwIfAborted();
    const page = await client.exportPage({ baseline, subjectId: null, normalization: original.normalization_sha256,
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
