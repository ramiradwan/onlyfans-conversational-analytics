import { z } from 'zod';

import {
  AnalyticsContractError,
  parseAnalyticsUpdate,
  type AnalyticsUpdateDocument,
} from './analyticsContract';
import { rangeDates, type AnalyticsDateRange } from './analyticsRange';
import { INSIGHTS_FULL } from '../config/endpoints';
import { readStoreData } from '../services/startupReadiness';

const errorDetailSchema = z
  .object({
    code: z.string().min(1),
    message: z.string().min(1),
    availability: z.string().nullable().optional(),
    retryable: z.boolean().nullable().optional(),
    days: z.array(z.iso.date()).max(2).nullable().optional(),
  })
  .strict();
const errorEnvelopeSchema = z.object({ detail: errorDetailSchema }).strict();

export type AnalyticsHttpStatus = 401 | 403 | 404 | 422 | 503;

export class AnalyticsClientError extends Error {
  readonly status: AnalyticsHttpStatus | null;
  readonly code: string;
  readonly availability: string | null;
  readonly retryable: boolean;
  /** The first and the last UTC day with messages in the requested dates, none, or null when the service didn't say. */
  readonly days: readonly string[] | null;

  constructor(options: {
    status?: AnalyticsHttpStatus;
    code: string;
    message: string;
    availability?: string | null;
    retryable?: boolean;
    days?: readonly string[] | null;
  }) {
    super(options.message);
    this.name = 'AnalyticsClientError';
    this.status = options.status ?? null;
    this.code = options.code;
    this.availability = options.availability ?? null;
    this.retryable = options.retryable ?? false;
    this.days = options.days ?? null;
  }
}

function utcBoundary(date: string, boundary: 'start' | 'end'): string {
  const suffix = boundary === 'start' ? 'T00:00:00.000Z' : 'T23:59:59.999Z';
  return new Date(`${date}${suffix}`).toISOString();
}

export function buildAnalyticsUrl(baseUrl: string, range?: AnalyticsDateRange): string {
  const base = baseUrl.replace(/\/$/, '');
  const url = new URL(`${base}${INSIGHTS_FULL}`, window.location.origin);
  if (!range) return url.toString();
  const { startDate, endDate } = rangeDates(range);
  if (startDate) url.searchParams.set('start_date', utcBoundary(startDate, 'start'));
  // The last days have no end, so a message that is stamped slightly ahead of this clock counts too.
  if (endDate && !('days' in range)) url.searchParams.set('end_date', utcBoundary(endDate, 'end'));
  return url.toString();
}

async function parseError(response: Response): Promise<AnalyticsClientError> {
  let detail: z.infer<typeof errorDetailSchema> | null = null;
  try {
    const parsed = errorEnvelopeSchema.safeParse(await response.json());
    if (parsed.success) detail = parsed.data.detail;
  } catch {
    detail = null;
  }

  const status = [401, 403, 404, 422, 503].includes(response.status)
    ? (response.status as AnalyticsHttpStatus)
    : null;
  const defaults: Record<AnalyticsHttpStatus, { code: string; message: string }> = {
    401: { code: 'authentication_failed', message: 'Your session ended.' },
    403: { code: 'account_binding_mismatch', message: 'This account can’t view these analytics.' },
    404: { code: 'analytics_unavailable', message: 'Analytics aren’t available for this account yet.' },
    422: { code: 'analytics_request_invalid', message: 'Choose a valid date range.' },
    503: { code: 'analytics_unavailable', message: 'Analytics are unavailable right now.' },
  };
  const fallback = status === null
    ? { code: 'analytics_http_error', message: 'The app keeps trying.' }
    : defaults[status];
  return new AnalyticsClientError({
    status: status ?? undefined,
    code: detail?.code ?? fallback.code,
    message: status === 503 && detail?.availability === 'building'
      ? 'Your analytics are still being prepared.' : fallback.message,
    availability: detail?.availability ?? null,
    retryable: detail?.retryable ?? status === 503,
    days: detail?.days,
  });
}

export interface FetchAnalyticsUpdateOptions {
  baseUrl?: string;
  range?: AnalyticsDateRange;
  signal?: AbortSignal;
  fetcher?: typeof fetch;
}

/**
 * Fetches the account-bound analytics snapshot from the bridge-session-authenticated
 * REST surface. Authority comes solely from the same-origin session cookie the browser
 * attaches automatically (mirrors `messageApi`/`historySettingsApi`); no ticket, header,
 * or account identifier is sent, and none is read, logged, or persisted here.
 */
export async function fetchAnalyticsUpdate(
  options: FetchAnalyticsUpdateOptions = {},
): Promise<AnalyticsUpdateDocument> {
  const request = options.fetcher ?? globalThis.fetch.bind(globalThis);
  let response: Response;
  try {
    response = await readStoreData('analytics', request, buildAnalyticsUrl(options.baseUrl ?? '', options.range), {
      credentials: 'same-origin', cache: 'no-store',
      headers: { Accept: 'application/json' },
      method: 'GET',
      signal: options.signal,
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error;
    throw new AnalyticsClientError({
      code: 'analytics_network_error',
      message: 'The app couldn’t be reached. Check that it’s running.',
      retryable: true,
    });
  }
  if (!response.ok) throw await parseError(response);
  let document: unknown;
  try {
    document = await response.json();
  } catch {
    throw new AnalyticsContractError('The analytics response was not valid JSON.');
  }
  return parseAnalyticsUpdate(document);
}
