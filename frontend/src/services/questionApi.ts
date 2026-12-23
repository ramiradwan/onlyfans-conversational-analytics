import { analyticsDeadline, readStoreData, scoped, type Store } from './startupReadiness';
import {
  evidenceContextRequest, parseEvidenceContext, type EvidenceContextRequest, type EvidenceContext,
  parseQuestionResult, parseSourceEvidence, questionCatalog, evidenceReference, questionPlan,
  QuestionContractError, type QuestionCatalog, type QuestionEvidence, type QuestionPlan,
  type QuestionResult, type SourceEvidence,
} from '../analytics/questionContract';

export class QuestionApiError extends Error {
  constructor(readonly state: 'error' | 'building' | 'unavailable' | 'stale', message: string, readonly invalidatesReport = false,
    readonly missingEvidence = false) {
    super(message);
  }
}

export const contextUnavailable = 'Surrounding messages aren’t available.';

class ContextUnavailableError extends QuestionApiError {
  constructor() { super('unavailable', contextUnavailable); }
}

export const messageUnavailable = 'This message is no longer available.';
export const contextRetry = 'We couldn’t open the surrounding messages. Try again.';

export function contextFailure(error: unknown) {
  if (error instanceof QuestionApiError && error.invalidatesReport) {
    return { source: null, sourceError: messageUnavailable };
  }
  return { contextError: error instanceof ContextUnavailableError ? error.message : contextRetry };
}

export class QuoteTimeoutError extends QuestionApiError {
  constructor() { super('error', 'Opening this quote took too long. Try again.'); }
}

export function quoteFailure(error: unknown, retrySource?: () => void, fallback = 'We couldn’t open this quote.') {
  if (error instanceof QuoteTimeoutError) {
    return { sourceError: retrySource ? error.message : 'This quote can’t be opened right now.', retrySource };
  }
  return { sourceError: fallback, retrySource: undefined };
}

export interface QuestionApi {
  catalog(signal?: AbortSignal): Promise<QuestionCatalog>;
  answer(plan: QuestionPlan, signal?: AbortSignal): Promise<QuestionResult>;
  evidence(reference: QuestionEvidence, signal?: AbortSignal): Promise<SourceEvidence>;
  context(request: EvidenceContextRequest, source: SourceEvidence, signal?: AbortSignal): Promise<EvidenceContext>;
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
    return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes));
  } finally { reader.releaseLock(); }
}
function httpError(status: number, value: unknown, method: string, path: string): QuestionApiError {
  const detail = value && typeof value === 'object' && 'detail' in value ? value.detail : null;
  const code = detail && typeof detail === 'object' && 'code' in detail ? detail.code : null;
  const availability = detail && typeof detail === 'object' && 'availability' in detail ? detail.availability : null;
  if (status === 401 || status === 403) return new QuestionApiError('unavailable', 'Your session ended.', true);
  if (code === 'analytics_pricing_not_qualified') return new QuestionApiError('unavailable', 'Pricing discussions are not available yet.');
  const invalidated = code === 'report_expired' || code === 'report_publication_changed'
    || code === 'report_evidence_changed' || code === 'report_selection_changed'
    || code === 'analytics_question_cursor_stale' || code === 'analytics_question_cursor_invalid';
  if (status === 404 && path === '/evidence/context' && code === 'analytics_evidence_unavailable') {
    return new ContextUnavailableError();
  }
  if (status === 404 || invalidated) {
    return new QuestionApiError('stale', 'These results or source messages are no longer available. Run the question again.', true,
      !invalidated && status === 404 && path === '/evidence');
  }
  if (status === 503 && (availability === 'building' || detail === 'starting' || code === 'starting')) {
    return new QuestionApiError('building', 'We couldn’t answer this question.');
  }
  if (code === 'analytics_question_limit_exceeded') {
    if (method === 'POST' && path === '/evidence') return new QuoteTimeoutError();
    return new QuestionApiError('unavailable', method === 'POST' && !path
      ? 'This question could not be completed. Try again.' : 'This request could not be completed. Try again.');
  }
  if (status === 422) return new QuestionApiError('error', 'Choose a valid date range and run the question again.');
  if (availability === 'error') return new QuestionApiError('error', 'The saved analysis could not be prepared. Try again shortly.');
  if (status === 503) return new QuestionApiError('unavailable', 'Conversation questions are not available right now. Try again shortly.');
  return new QuestionApiError('error', 'The question could not be completed. Try again.');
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
      // The question store owns the bounded retry for an answer.
      const read = method === 'DELETE' || (method === 'POST' && !path) ? scoped(fetcher) : (url: string, init: RequestInit) =>
        readStoreData(store, fetcher, url, init);
      const response = await read(`/api/v1/insights/questions${path}`, {
        method, headers, credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        body: body === undefined ? undefined : JSON.stringify(body), signal: controller.signal,
      });
      const value = response.status === 204 ? null : await boundedJson(response).catch(error => {
        if (response.ok) throw error;
        return null;
      });
      if (!response.ok) throw httpError(response.status, value, method, path);
      return value;
    } catch (error) {
      if (signal?.aborted) throw new DOMException('Cancelled', 'AbortError');
      if (error instanceof QuestionApiError) throw error;
      if (controller.signal.aborted && method === 'POST' && path === '/evidence') throw new QuoteTimeoutError();
      if (error instanceof QuestionContractError) throw error;
      throw new QuestionApiError('error', 'The app could not be reached. Check that it is running and try again.');
    } finally { cancelDeadline(); signal?.removeEventListener('abort', abort); }
  }
  async function evidence(reference: QuestionEvidence, signal?: AbortSignal) {
    const checked = evidenceReference.safeParse(reference);
    if (!checked.success) throw new QuestionContractError();
    return parseSourceEvidence(await request('POST', '/evidence', checked.data, signal), checked.data);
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
    evidence,
    async context(input, source, signal) {
      const checked = evidenceContextRequest.safeParse(input);
      if (!checked.success) throw new QuestionContractError();
      try {
        return parseEvidenceContext(await request('POST', '/evidence/context', checked.data, signal), checked.data, source);
      } catch (error) {
        if (!(error instanceof ContextUnavailableError) || signal?.aborted) throw error;
        // A missing message can be the quote itself or any other row in the group.
        const current = await evidence(checked.data.reference, signal);
        if (current.text !== source.text || current.direction !== source.direction) {
          throw new QuestionApiError('stale', messageUnavailable, true);
        }
        throw error;
      }
    },
    async clear(signal) { await request('DELETE', '/evidence', undefined, signal); },
  };
}
