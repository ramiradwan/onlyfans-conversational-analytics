import { FindingsClientError } from './findingsClient';
import { reportPin } from './findingsPublication';
import { LiteralsContractError, parseLiterals, type LiteralFindings, type LiteralsRequest } from './literalsContract';
import type { EvidenceContextRequest, EvidenceContext, QuestionEvidence, SourceEvidence } from './questionContract';
import { LITERAL_FINDINGS } from '../config/endpoints';
import { createQuestionApi } from '../services/questionApi';
import { readStoreData } from '../services/startupReadiness';

export class InvalidPhraseSelection extends FindingsClientError {
  constructor(readonly outdated = false) { super('error', 'Phrases could not be loaded. Check your filters and try again.', false); }
}
export interface LiteralsClient {
  read(request: LiteralsRequest, signal?: AbortSignal): Promise<LiteralFindings>;
  context(request: EvidenceContextRequest, source: SourceEvidence, signal?: AbortSignal): Promise<EvidenceContext>;
  evidence(reference: QuestionEvidence, signal?: AbortSignal): Promise<SourceEvidence>;
}
export function buildLiteralsUrl(r: LiteralsRequest): string {
  const params = new URLSearchParams({ ...reportPin(r.baseline), direction: r.direction, row_offset: String(r.row_offset), row_limit: String(r.row_limit), evidence_offset: String(r.evidence_offset), evidence_limit: String(r.evidence_limit) });
  if (r.conversation_ref !== null) params.set('conversation_ref', r.conversation_ref);
  if (r.category_filter) { params.set('category_task', r.category_filter.task); params.set('filter_category_id', r.category_filter.category_id); }
  if (r.subject_id !== null) params.set('subject_id', String(r.subject_id));
  if (r.category_id !== null) params.set('category_id', r.category_id);
  if (r.expected_normalization_sha256 !== null) params.set('expected_normalization_sha256', r.expected_normalization_sha256);
  if (r.baseline.requested_window.start !== null) params.set('start_date', r.baseline.requested_window.start);
  if (r.baseline.requested_window.end !== null) params.set('end_date', r.baseline.requested_window.end);
  return `${LITERAL_FINDINGS}?${params}`;
}
async function boundedJson(r: Response): Promise<unknown> {
  if (!r.body) throw new LiteralsContractError();
  const reader = r.body.getReader(); const chunks: Uint8Array[] = []; let size = 0;
  try {
    while (true) {
      const value = await reader.read(); if (value.done) break;
      size += value.value.byteLength;
      if (size > 1_048_576) { await reader.cancel(); throw new LiteralsContractError(); }
      chunks.push(value.value);
    }
    const bytes = new Uint8Array(size); let at = 0;
    for (const chunk of chunks) { bytes.set(chunk, at); at += chunk.length; }
    return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes));
  } finally { reader.releaseLock(); }
}
export function createLiteralsClient(options: { fetcher?: typeof fetch; csrf?: () => string | null } = {}): LiteralsClient {
  const fetcher = options.fetcher ?? globalThis.fetch.bind(globalThis); const sources = createQuestionApi({ ...options, store: 'findings' });
  return { evidence: sources.evidence, context: sources.context, async read(request, signal) {
    try {
      const response = await readStoreData('findings', fetcher, buildLiteralsUrl(request), { method: 'GET', credentials: 'same-origin', cache: 'no-store', redirect: 'error', headers: { Accept: 'application/json' }, signal });
      if (response.status === 401 || response.status === 403) throw new FindingsClientError('unavailable', 'Your session ended.');
      const value = response.ok ? await boundedJson(response) : await boundedJson(response).catch(() => null);
      if (!response.ok) {
        const code = value && typeof value === 'object' && 'detail' in value && value.detail && typeof value.detail === 'object' && 'code' in value.detail ? value.detail.code : null;
        if (code === 'analytics_projection_building') throw new FindingsClientError('building', 'Phrases aren’t ready yet. Try again.');
        if (code === 'analytics_findings_request_invalid') throw new InvalidPhraseSelection();
        if (code === 'report_normalization_changed') throw new InvalidPhraseSelection(true);
        if (code === 'analytics_literals_invalid') throw new LiteralsContractError();
        if (response.status === 503) throw new FindingsClientError('unavailable', 'Phrases are unavailable for these messages.', true);
        throw new FindingsClientError('error', 'Phrases could not be loaded. Check your filters and try again.', response.status >= 500);
      }
      return parseLiterals(value, request);
    } catch (error) {
      if (signal?.aborted) throw new DOMException('Cancelled', 'AbortError');
      if (error instanceof SyntaxError) throw new LiteralsContractError();
      if (error instanceof FindingsClientError || error instanceof LiteralsContractError) throw error;
      throw new FindingsClientError('error', 'The app could not be reached. Check that it is running and try again.');
    }
  } };
}
