import { webcrypto } from 'node:crypto';

import { afterEach, describe, expect, it, vi } from 'vitest';

import { createFindingsClient, readFindingsPublication } from '../src/analytics/findingsClient';
import { findingsAccount, identity, findingsRequest, findingsResponse, findingsFilteredResponse, findingsSource, findingsSubsetResponse } from '../src/story-only/findingsFixtures';

describe('findings client', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('accepts only authenticated publication metadata for this account and consistent coverage', async () => {
    vi.stubGlobal('crypto', webcrypto);
    const task = { task: 'concept_mentions', availability: 'partial', eligible_messages: 2, complete_messages: 1,
      partial_messages: 0, pending_messages: 1, failed_messages: 0, unsupported_messages: 0, uncertain_messages: 0,
      scan_complete: true };
    const ready = { schema_version: 'analytics-findings-readiness.v1', publication: identity, availability: 'available',
      unavailable_reason: null, processing_mode: 'enabled', coverage: [task] };
    const fetcher = vi.fn(async () => Response.json(ready));
    vi.stubGlobal('fetch', fetcher);
    const { signal } = new AbortController();
    await expect(readFindingsPublication(findingsAccount, signal)).resolves.toEqual(identity);
    expect(fetcher).toHaveBeenCalledWith('/api/v1/insights/findings/publication',
      { credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal });
    await expect(readFindingsPublication('another-account', signal)).rejects.toThrow();
    for (const invalid of [{ coverage: [task, task] }, { coverage: [{ ...task, pending_messages: 0 }] },
      { publication: { ...identity, profile_sha256: null } }, { projection_generation: 1 }]) {
      fetcher.mockResolvedValueOnce(Response.json({ ...ready, ...invalid }));
      await expect(readFindingsPublication(findingsAccount, signal)).rejects.toThrow();
    }
    fetcher.mockResolvedValueOnce(Response.json({ ...ready, availability: 'unavailable', coverage: [],
      processing_mode: null, unavailable_reason: 'not_prepared' }));
    await expect(readFindingsPublication(findingsAccount, signal)).resolves.toBeNull();
    fetcher.mockResolvedValueOnce(new Response(null, { status: 403 }));
    await expect(readFindingsPublication(findingsAccount, signal)).rejects.toThrow();
  });

  it('binds both category fields to the authenticated saved read', async () => {
    const request = { ...findingsRequest, category_filter: { task: 'message_topics' as const, category_id: 'synthetic-topic' } };
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify(findingsFilteredResponse(request))));
    const value = await createFindingsClient({ fetcher }).read(request);
    const url = new URL(fetcher.mock.calls[0][0], 'https://example.invalid');
    expect(url.searchParams.get('category_task')).toBe('message_topics');
    expect(url.searchParams.get('category_id')).toBe('synthetic-topic');
    expect(value.schema_version).toBe('analytics-findings.v5');
    fetcher.mockResolvedValue(new Response(JSON.stringify(findingsResponse(request))));
    await expect(createFindingsClient({ fetcher }).read(request)).rejects.toThrow();
  });
  it('reads the explicit subset format through the existing authenticated endpoint', async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify(findingsSubsetResponse())));
    const value = await createFindingsClient({ fetcher }).read(findingsRequest);
    expect(value.schema_version).toBe('analytics-findings.v5');
    expect(value.tasks.map((task) => task.task)).toEqual(['concept_mentions']);
    expect(value.evidence_page.items).toHaveLength(2);
  });
  it('uses a publication-bound cached-forbidden GET without account or mutation credentials', async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify(findingsResponse())));
    const csrf = vi.fn(); const api = createFindingsClient({ fetcher, csrf });
    await api.read(findingsRequest);
    const [path, options] = fetcher.mock.calls[0]; const url = new URL(path, 'https://example.invalid');
    expect(url.pathname).toBe('/api/v1/insights/findings');
    expect(url.searchParams.get('request_version')).toBe('analytics-findings-request.v1');
    expect(url.searchParams.get('expected_publication_id')).toBe(findingsRequest.baseline.publication_id);
    expect(url.searchParams.get('start_date')).toBe(findingsRequest.baseline.requested_window.start);
    expect(url.searchParams.has('account_id')).toBe(false);
    expect(options).toMatchObject({ method: 'GET', cache: 'no-store', redirect: 'error', credentials: 'same-origin' });
    expect(csrf).not.toHaveBeenCalled();
  });
  it('opens evidence only through the existing CSRF-protected live resolver', async () => {
    const reference = findingsResponse().evidence_page.items[1].reference;
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify(findingsSource(reference))));
    await createFindingsClient({ fetcher, csrf: () => 'synthetic-token' }).evidence(reference);
    expect(fetcher).toHaveBeenCalledWith('/api/v1/insights/questions/evidence/context', expect.objectContaining({ method: 'POST', headers: expect.objectContaining({ 'X-CSRF-Token': 'synthetic-token' }) }));
    expect(JSON.parse(fetcher.mock.calls[0][1].body)).toMatchObject({ reference, expected_publication_id: reference.report_publication });
  });
  it.each([
    ['analytics_projection_building', 'building', 'Your topics aren’t ready yet.'],
    ['analytics_projection_unavailable', 'unavailable', 'Text analysis is unavailable for this saved analysis. Other analytics remain available.'],
    [null, 'unavailable', 'Text analysis is unavailable for this saved analysis. Other analytics remain available.'],
  ])('maps %s to fixed saved-state copy without claiming progress', async (code, state, message) => {
    const fetcher = vi.fn().mockResolvedValue(Response.json({ detail: { code, message: 'untrusted exception text',
      phase: 'processing', checked: 27, total: 100, automatic: true } }, { status: 503 }));
    await expect(createFindingsClient({ fetcher }).read(findingsRequest)).rejects.toMatchObject({ state, message });
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
  it.each([
    ['report_waiting_for_capture', 'error', 'We couldn’t open the saved results.'],
    ['report_expired', 'error', 'We couldn’t open the saved results.'],
    ['analytics_projection_unavailable', 'unavailable', 'Text analysis is unavailable for this saved analysis. Other analytics remain available.'],
  ])('repeats %s only when the answer marks it as passing', async (code, state, message) => {
    for (const retryable of [true, false, undefined]) {
      const fetcher = vi.fn().mockResolvedValue(Response.json({ detail: { code, retryable } }, { status: 503 }));
      await expect(createFindingsClient({ fetcher }).read(findingsRequest)).rejects.toMatchObject({ state, message,
        recovery: retryable || state === 'error' ? 'repeats' : 'none' });
    }
  });
  it('rejects an unsupported legacy result without turning its counts into saved evidence', async () => {
    const fetcher = vi.fn().mockResolvedValue(Response.json({ schema_version: 'legacy', checked: 27, total: 100 }));
    await expect(createFindingsClient({ fetcher }).read(findingsRequest)).rejects.toThrow(/couldn’t open/);
  });
  it('rejects oversized response bodies', async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(' '.repeat(1_048_577)));
    await expect(createFindingsClient({ fetcher }).read(findingsRequest)).rejects.toThrow(/couldn’t open/);
  });
});
