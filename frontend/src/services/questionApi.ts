import { analyticsDeadline, recordAnswer, ownRead, readStoreData, scoped, type ReadSignal, type Store } from './startupReadiness';
import {
  evidenceContextRequest, parseEvidenceContext, type EvidenceContext,
  parseQuestionResult, questionCatalog, questionPlan,
  QuestionContractError, type QuestionCatalog, type QuestionEvidence, type QuestionPlan,
  type QuestionResult,
} from '../analytics/questionContract';

export class QuestionApiError extends Error {
  /** Without an answer there is none. */
  status: number | null = null;
  constructor(readonly state: 'error' | 'building' | 'unavailable' | 'stale', message?: string, readonly invalidatesReport = false,
    readonly missingEvidence = false) {
    super(message);
  }
}

export class QuoteTimeoutError extends QuestionApiError {
  constructor() { super('error', 'Opening this message took too long.'); }
}

export interface QuestionApi {
  catalog(signal?: ReadSignal): Promise<QuestionCatalog>;
  answer(plan: QuestionPlan, signal?: AbortSignal): Promise<QuestionResult>;
  evidence(reference: QuestionEvidence, signal?: AbortSignal, surrounding?: boolean): Promise<EvidenceContext>;
  clear(signal?: AbortSignal): Promise<void>;
}
interface Options {
  fetcher?: typeof fetch;
  csrf?: () => string | null;
  /** A quote of the saved report waits for that report, not for the Summary. */
  store?: Store;
}
async function boundedJson(response: Response): Promise<unknown> {
  if (!response.body) throw new QuestionContractError();
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > 1_048_576) { await reader.cancel(); throw new QuestionContractError(); }
      chunks.push(value);
    }
    const bytes = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
    try { return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)); } catch { throw new QuestionContractError(); }
  } finally { reader.releaseLock(); }
}
function httpError(status: number, value: unknown, method: string, path: string): QuestionApiError {
  const detail = value && typeof value === 'object' && 'detail' in value ? value.detail : null;
  const code = detail && typeof detail === 'object' && 'code' in detail ? detail.code : null;
  const availability = detail && typeof detail === 'object' && 'availability' in detail ? detail.availability : null;
  if (status === 401 || status === 403) return new QuestionApiError('unavailable');
  if (code === 'analytics_pricing_not_qualified') return new QuestionApiError('unavailable', 'Pricing discussions are not available yet.');
  const invalidated = code === 'report_expired' || code === 'report_publication_changed'
    || code === 'report_evidence_changed' || code === 'report_selection_changed'
    || code === 'analytics_question_cursor_stale' || code === 'analytics_question_cursor_invalid';
  if (status === 404 || invalidated) {
    return new QuestionApiError('stale', 'These results or source messages are no longer available.', true,
      !invalidated && status === 404 && path === '/evidence/context');
  }
  if (status === 503 && (availability === 'building' || detail === 'starting' || code === 'starting')) {
    return new QuestionApiError('building');
  }
  if (code === 'analytics_question_limit_exceeded') {
    if (method === 'POST' && path === '/evidence/context') return new QuoteTimeoutError();
    return new QuestionApiError('unavailable');
  }
  if (status === 503) return new QuestionApiError('unavailable');
  return new QuestionApiError('error');
}

export function createQuestionApi(options: Options = {}): QuestionApi {
  const fetcher = options.fetcher ?? globalThis.fetch.bind(globalThis);
  const csrf = options.csrf ?? (() => document.querySelector<HTMLMetaElement>('meta[name="csrf-token"]')?.content ?? null);
  const store = options.store ?? 'analytics';
  async function request(method: string, path = '', body?: unknown, signal?: AbortSignal): Promise<unknown> {
    const headers: Record<string, string> = { Accept: 'application/json' };
    if (method !== 'GET') {
      const token = csrf();
      if (!token) throw new QuestionApiError('unavailable', 'Your session ended.');
      headers['X-CSRF-Token'] = token;
    }
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    const controller = new AbortController();
    const abort = () => controller.abort();
    if (signal?.aborted) controller.abort();
    signal?.addEventListener('abort', abort, { once: true });
    const cancelDeadline = analyticsDeadline(abort, method === 'DELETE' ? null : store);
    try {
      // A question is pinned to one snapshot by the store.
      const read = method === 'DELETE' || (method === 'POST' && !path) ? scoped(fetcher) : (url: string, init: RequestInit) =>
        readStoreData(store, fetcher, url, { ...init, signal: ownRead(controller.signal) });
      const response = await read(`/api/v1/insights/questions${path}`, {
        method, headers, credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        body: body === undefined ? undefined : JSON.stringify(body), signal: controller.signal,
      });
      const value = response.status === 204 ? null : await boundedJson(response).catch(error => {
        if (response.ok) throw error;
        return null;
      });
      if (signal) recordAnswer(signal, response.status, value);
      if (!response.ok) throw Object.assign(httpError(response.status, value, method, path), { status: response.status });
      return value;
    } catch (error) {
      if (signal?.aborted) throw new DOMException('Cancelled', 'AbortError');
      if (error instanceof QuestionApiError) throw error;
      if (controller.signal.aborted && method === 'POST' && path === '/evidence/context') throw new QuoteTimeoutError();
      if (error instanceof QuestionContractError) throw error;
      throw new QuestionApiError('error', 'The app could not be reached.');
    } finally { cancelDeadline(); signal?.removeEventListener('abort', abort); }
  }
  return {
    async catalog(signal) {
      const parsed = questionCatalog.safeParse(await request('GET', '', undefined, signal));
      if (!parsed.success) throw new QuestionContractError();
      return parsed.data;
    },
    async answer(plan, signal) {
      const checked = questionPlan.safeParse(plan);
      if (!checked.success) throw new QuestionContractError();
      return parseQuestionResult(await request('POST', '', checked.data, signal), checked.data);
    },
    async evidence(reference, signal, surrounding = true) {
      const input = evidenceContextRequest(reference, surrounding);
      return parseEvidenceContext(await request('POST', '/evidence/context', input, signal), input.reference, surrounding);
    },
    async clear(signal) { await request('DELETE', '/evidence', undefined, signal); },
  };
}
