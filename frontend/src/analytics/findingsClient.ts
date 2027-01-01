import { parseFindings, parseGroupedFindings, FindingsContractError, type FindingsRequest, type FindingsResponse } from './findingsContract';
import { labels } from './findingsCopy';
import { findingsReadiness, reportPin } from './findingsPublication';
import { expectedAccountRef } from './questionContract';
import type { EvidenceContext, QuestionEvidence } from './questionContract';
import { findingsRecovery, recoveryClass } from '../../shared-setup/recovery.js';
import { FINDINGS } from '../config/endpoints';
import { createQuestionApi } from '../services/questionApi';
import { readStoreData, type ReadSignal } from '../services/startupReadiness';
import { recoveryOfStatus, type Recovery } from '../utils/failure';

export class FindingsClientError extends Error {
  constructor(readonly state: 'building' | 'unavailable' | 'error', message?: string,
    readonly recovery: Recovery = state === 'unavailable' ? 'none' : 'repeats', readonly expired = false) { super(message); }
}
/** An answer that says no more than its status. */
export function failedRead(status: number) {
  const recovery = recoveryOfStatus(status);
  return new FindingsClientError(recovery === 'none' ? 'unavailable' : 'error', undefined, recovery);
}
export interface FindingsClient {
  read(request: FindingsRequest, signal?: ReadSignal): Promise<FindingsResponse>;
  evidence(reference: QuestionEvidence, signal?: AbortSignal): Promise<EvidenceContext>;
}
export function buildFindingsUrl(request: FindingsRequest): string {
  const params = new URLSearchParams({ ...reportPin(request.baseline), direction: request.direction,
    evidence_offset: String(request.evidence_offset), evidence_limit: String(request.evidence_limit),
    conversation_offset: String(request.conversation_offset), conversation_limit: String(request.conversation_limit) });
  if (request.conversation_ref !== null) params.set('conversation_ref', request.conversation_ref);
  if (request.category_filter) {
    params.set('category_task', request.category_filter.task);
    params.set('category_id', request.category_filter.category_id);
  }
  if (request.view === 'grouped') params.set('view', 'grouped');
  if (request.expected_navigation_sha256 != null) params.set('expected_navigation_sha256', request.expected_navigation_sha256);
  if (request.baseline.requested_window.start) params.set('start_date', request.baseline.requested_window.start);
  if (request.baseline.requested_window.end) params.set('end_date', request.baseline.requested_window.end);
  return `${FINDINGS}?${params}`;
}
export async function readBoundedFindingsJson(response: Response, limitBytes = 1_048_576): Promise<unknown> {
  if (!response.body) throw new FindingsContractError();
  const reader = response.body.getReader(); const chunks: Uint8Array[] = []; let size = 0;
  try {
    while (true) {
      const next = await reader.read(); if (next.done) break;
      size += next.value.byteLength;
      if (size > limitBytes) { await reader.cancel(); throw new FindingsContractError(); }
      chunks.push(next.value);
    }
    const data = new Uint8Array(size); let offset = 0;
    for (const chunk of chunks) { data.set(chunk, offset); offset += chunk.byteLength; }
    try { return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(data)); } catch { throw new FindingsContractError(); }
  } finally { reader.releaseLock(); }
}
export async function readFindingsPublication(account: string, signal: ReadSignal) {
  const response = await readStoreData('findings', fetch, FINDINGS + '/publication', {
    credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal,
  });
  if (response.status === 503) {
    const value = await readBoundedFindingsJson(response, 4096).catch(() => null);
    const detail = value && typeof value === 'object' && 'detail' in value ? value.detail : null;
    if (detail && typeof detail === 'object' && 'availability' in detail && detail.availability === 'building') {
      throw new FindingsClientError('building', labels.waiting, 'repeats', 'code' in detail && detail.code === 'report_expired');
    }
  }
  // Nothing is saved for this account yet.
  if (response.status === 404) return null;
  if (!response.ok) throw failedRead(response.status);
  const ready = findingsReadiness.parse(await readBoundedFindingsJson(response, 16_384));
  if (ready.publication.account_ref !== await expectedAccountRef(account)) throw new FindingsContractError();
  return ready.availability === 'available' ? ready.publication : null;
}

export function createFindingsClient(options: { fetcher?: typeof fetch; csrf?: () => string | null } = {}): FindingsClient {
  const fetcher = options.fetcher ?? globalThis.fetch.bind(globalThis);
  const sources = createQuestionApi({ ...options, store: 'findings' });
  return {
    evidence: sources.evidence,
    async read(request, signal) {
      try {
        const result = await readStoreData('findings', fetcher, buildFindingsUrl(request), { method: 'GET', credentials: 'same-origin',
          cache: 'no-store', redirect: 'error', headers: { Accept: 'application/json' }, signal });
        if ([401, 403, 404].includes(result.status)) throw failedRead(result.status);
        const value = result.ok ? await readBoundedFindingsJson(result) : await readBoundedFindingsJson(result).catch(() => null);
        if (!result.ok) {
          const detail = value && typeof value === 'object' && 'detail' in value && value.detail
            && typeof value.detail === 'object' ? value.detail : {};
          const code = 'code' in detail ? detail.code : null;
          const passing = 'retryable' in detail && detail.retryable === true;
          const classification = recoveryClass(findingsRecovery, code);
          if (classification === 'operation_pending') throw new FindingsClientError('building', labels.waiting);
          if (classification === 'invariant_failed') throw new FindingsClientError('error', 'We couldn’t open the saved results.');
          if (classification === 'owner_unavailable' || result.status === 503 && classification === null) throw new FindingsClientError('unavailable', 'Text analysis is unavailable for this saved analysis. Other analytics remain available.', passing || classification === null ? 'repeats' : 'none');
          throw failedRead(result.status);
        }
        const parsed = request.view === 'grouped' ? await parseGroupedFindings(value, request) : parseFindings(value, request);
        if (signal?.aborted) throw new DOMException('Cancelled', 'AbortError');
        return parsed;
      } catch (error) {
        if (signal?.aborted) throw new DOMException('Cancelled', 'AbortError');
        if (error instanceof FindingsClientError || error instanceof FindingsContractError) throw error;
        throw new FindingsClientError('error', 'The app could not be reached.');
      }
    },
  };
}
