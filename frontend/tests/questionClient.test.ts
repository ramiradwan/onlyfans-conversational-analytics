import { webcrypto } from 'node:crypto';

import { afterEach, describe, expect, it, vi } from 'vitest';

import { expectedAccountRef, parseQuestionResult, parseEvidenceContext, QuestionContractError } from '../src/analytics/questionContract';
import { initialQuestionDates, makeQuestionPlan } from '../src/analytics/questionWindow';
import { createQuestionApi } from '../src/services/questionApi';
import { findingsResponse, findingsSource } from '../src/story-only/findingsFixtures';
import { ACCOUNT, ACCOUNT_REF, answer, catalog, evidence, limitedQuestions, NOW, plan, stalledBody } from './questionFixture';

afterEach(() => vi.unstubAllGlobals());
describe('Question response contracts', () => {
  it('matches the backend account reference format', async () => {
    vi.stubGlobal('crypto', webcrypto);
    expect(await expectedAccountRef(ACCOUNT)).toBe(ACCOUNT_REF);
  });
  it('accepts a row snapshot only with its own complete identity and retention fields', () => {
    const value = answer();
    const snapshot = value.question.snapshot;
    expect(parseQuestionResult(value, plan).question.cutoff).toBe(plan.cutoff);
    for (const change of [{ source_snapshot_digest: undefined }, { source_snapshot_digest: 'bad' },
      { generation_id: 'invented' }, { derived_at: plan.cutoff }, { retention_due_at: null }]) {
      const question = { ...value.question, snapshot: { ...snapshot, ...change } };
      expect(() => parseQuestionResult({ ...value, question }, plan)).toThrow();
    }
  });
  it('accepts a source without a deadline only with an open-ended range', () => {
    const value = answer();
    value.question.retention_cutoff_exclusive = null;
    expect(() => parseQuestionResult(value, plan)).toThrow();
    value.question.snapshot.retention_due_at = null;
    value.question.snapshot.source_message_count = null;
    expect(parseQuestionResult(value, plan).page.rows).toHaveLength(1);
    value.question.selection_clipped_by_retention = true;
    expect(() => parseQuestionResult(value, plan)).toThrow();
  });
  it('validates a source-linked result and exact evidence', () => {
    expect(parseQuestionResult(answer(), plan).page.rows).toHaveLength(1);
    expect(parseEvidenceContext(evidence(), evidence().reference).items[0].text).toContain('Synthetic');
  });
  it.each(['scope', 'revision', 'rows', 'text', 'cursor', 'counts', 'window', 'truncated'])(
    'rejects a mismatched %s response', (fault) => {
      const value = answer();
      if (fault === 'scope') value.page.rows[0].account_ref = `a1:${'9'.repeat(64)}`;
      if (fault === 'revision') value.page.rows[0].evidence[0].source_revision = 8;
      if (fault === 'rows') value.page.rows.push(value.page.rows[0]);
      if (fault === 'text') Object.assign(value.page.rows[0], { text: 'private' });
      if (fault === 'cursor') value.next_cursor = 'unexpected';
      if (fault === 'counts') value.page.evaluated_conversation_count = 0;
      if (fault === 'window') value.question.plan.start = '2026-09-16T00:00:00Z';
      if (fault === 'truncated') value.page.truncated = true;
      expect(() => parseQuestionResult(value, plan)).toThrow();
    });
  it('rejects replacement source text and invalid browser spans', () => {
    const value = evidence();
    value.reference.source_version_digest = `sha256:${'2'.repeat(64)}`;
    expect(() => parseEvidenceContext(value, evidence().reference)).toThrow();
    const unicode = evidence();
    unicode.items[0].text = 'A👋B'; unicode.reference.span = { start: 1, end: 2 };
    unicode.items[0].browser_span = { start: 1, end: 3 };
    expect(parseEvidenceContext(unicode, unicode.reference).items[0].browser_span?.end).toBe(3);
    unicode.items[0].browser_span.end = 2;
    expect(() => parseEvidenceContext(unicode, unicode.reference)).toThrow();
  });
});
describe('Question client', () => {
  it('uses fixed same-origin routes, session cookies and CSRF without account selectors', async () => {
    const fetcher = vi.fn(async () => new Response(JSON.stringify(answer()), { status: 200 }));
    await createQuestionApi({ fetcher, csrf: () => 'synthetic-csrf' }).answer(plan);
    const [url, options] = fetcher.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('/api/v1/insights/questions');
    expect(options.credentials).toBe('same-origin'); expect(options.cache).toBe('no-store');
    expect(options.headers).toHaveProperty('X-CSRF-Token', 'synthetic-csrf');
    expect(String(options.body)).not.toContain(ACCOUNT);
  });
  it('does not submit requests without a session CSRF token', async () => {
    const fetcher = vi.fn();
    await expect(createQuestionApi({ fetcher, csrf: () => null }).answer(plan)).rejects.toMatchObject({
      state: 'unavailable', message: 'Your session ended.',
    });
    expect(fetcher).not.toHaveBeenCalled();
  });
  it.each([401, 403, 404, 422, 503])('does not echo server text for status %i', async (status) => {
    const api = createQuestionApi({ csrf: () => 'synthetic', fetcher: async () =>
      new Response(JSON.stringify({ detail: { code: 'unknown', message: 'synthetic-private-text' } }), { status }) });
    try { await api.answer(plan); expect.fail('Request should fail'); } catch (error) {
      expect(String(error)).not.toContain('synthetic-private-text');
      expect(String(error)).not.toContain('Choose a valid date range.');
    }
  });
  it('accepts the disabled pricing catalog and rejects oversized responses', async () => {
    const api = createQuestionApi({ fetcher: async () => new Response(JSON.stringify(catalog)) });
    expect((await api.catalog()).questions[1].enabled).toBe(false);
    const huge = createQuestionApi({ fetcher: async () => new Response('x'.repeat(1_048_577)) });
    await expect(huge.catalog()).rejects.toThrow(QuestionContractError);
  });
});
describe('Question calendar windows', () => {
  it('uses inclusive local dates and a separate follow-up cutoff', () => {
    const value = makeQuestionPlan(plan.question, '2026-09-16', '2026-09-17', NOW);
    expect(new Date(value.start).getDate()).toBe(16);
    expect(new Date(value.end).getDate()).toBe(18);
    expect(value.cutoff).toBe(NOW.toISOString());
    expect(initialQuestionDates(NOW).end).toContain('2026-09-19');
  });
  it.each([['2026-02-30', '2026-09-18'], ['', '2026-09-18'], ['2026-09-19', '2026-09-18'], ['2026-09-18', '2027-01-01']])(
    'rejects invalid dates %s to %s', (start, end) => {
      expect(() => makeQuestionPlan(plan.question, start, end, NOW)).toThrow();
    });
});

it.each([true, false])('reads the card once and pins only report evidence (report = %s)', async report => {
  const card = report ? findingsSource(findingsResponse().evidence_page.items[0].reference) : evidence();
  const fetcher = vi.fn<typeof fetch>(async () => Response.json(card));
  const client = createQuestionApi({ csrf: () => 'synthetic', fetcher });
  expect(await client.evidence(card.reference)).toEqual(card);
  expect(fetcher).toHaveBeenCalledOnce();
  const [url, options] = fetcher.mock.calls[0];
  expect(url).toBe('/api/v1/insights/questions/evidence/context');
  expect(options?.method).toBe('POST');
  expect(JSON.parse(String(options?.body))).toStrictEqual({ reference: card.reference, request_version: 'analytics-findings-request.v1',
    ...(report && { expected_publication_id: findingsResponse().publication.publication_id }),
    before: 5, after: 5, include_reply: true });
});

it('withdraws an unavailable message without retrying it', async () => {
  const fetcher = vi.fn(async () => Response.json({ detail: { code: 'analytics_evidence_unavailable' } }, { status: 404 }));
  const client = createQuestionApi({ csrf: () => 'synthetic', fetcher });
  await expect(client.evidence(evidence().reference)).rejects.toMatchObject({ state: 'stale', status: 404 });
  expect(fetcher).toHaveBeenCalledOnce();
});

describe('Question limits', () => {
  it('distinguishes quote limits from questions, the catalog and clearing', async () => {
    await expect(limitedQuestions.evidence(evidence().reference)).rejects.toThrow('Opening this message took too long.');
    await expect(limitedQuestions.answer(plan)).rejects.toMatchObject({ state: 'unavailable', message: '' });
    await expect(limitedQuestions.catalog()).rejects.toMatchObject({ state: 'unavailable', message: '' });
    await expect(limitedQuestions.clear()).rejects.toMatchObject({ state: 'unavailable', message: '' });
  });
  it('distinguishes the quote timer from cancellation and a lost connection', async () => {
    vi.useFakeTimers();
    try {
      const api = createQuestionApi({ csrf: () => 'synthetic', fetcher: (_url, init) => new Promise((_resolve, reject) => {
        init!.signal!.addEventListener('abort', () => reject(new DOMException('Cancelled', 'AbortError')));
      }) });
      const timeout = api.evidence(evidence().reference).catch((error: unknown) => error);
      await vi.advanceTimersByTimeAsync(12_000);
      expect(await timeout).toMatchObject({ message: 'Opening this message took too long.' });
      const controller = new AbortController();
      const cancelled = api.evidence(evidence().reference, controller.signal);
      controller.abort();
      await expect(cancelled).rejects.toMatchObject({ name: 'AbortError' });
      const offline = createQuestionApi({ csrf: () => 'synthetic', fetcher: async () => { throw new TypeError(); } });
      await expect(offline.evidence(evidence().reference)).rejects.toThrow(/could not be reached/);
    } finally { vi.useRealTimers(); }
  });
});

it.each([401, 403, 404, 503])('preserves a stalled HTTP failure for quote %i', async status => {
  vi.useFakeTimers();
  try {
    const api = createQuestionApi({ csrf: () => 'synthetic', fetcher: stalledBody(status) });
    const read = api.evidence(evidence().reference).catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(12_000);
    expect(await read).toMatchObject({ state: status === 404 ? 'stale' : 'unavailable' });
  } finally { vi.useRealTimers(); }
});
