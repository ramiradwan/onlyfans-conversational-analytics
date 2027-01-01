import { describe, expect, it, vi } from 'vitest';

import {
  CapabilityLicenseApiError,
  createCapabilityLicenseApi,
} from '../src/services/capabilityLicenseApi';

const CONTINUATION = `clr1.${'A'.repeat(43)}`;

function jsonResponse(value: unknown, status = 200): Response {
  return new Response(JSON.stringify(value), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

describe('capability license customer API', () => {
  it('submits only the opaque continuation and accepts only checking', async () => {
    const request = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => (
      jsonResponse({ state: 'checking' })
    ));
    const api = createCapabilityLicenseApi({
      fetch: request as unknown as typeof fetch,
      getCsrfToken: () => 'csrf-token',
    });

    await expect(api.redeem(CONTINUATION)).resolves.toEqual({ state: 'checking' });
    expect(request).toHaveBeenCalledTimes(1);
    const [url, init] = request.mock.calls[0];
    expect(url).toBe('/api/v1/capability-license/redeem');
    expect(init?.method).toBe('POST');
    expect(JSON.parse(String(init?.body))).toEqual({ continuation: CONTINUATION });
    expect(Object.keys(JSON.parse(String(init?.body)))).toEqual(['continuation']);
    expect(init?.credentials).toBe('same-origin');
    expect((init?.headers as Record<string, string>)['X-CSRF-Token']).toBe('csrf-token');
  });

  it('rejects malformed continuation before any redemption request', async () => {
    const request = vi.fn();
    const api = createCapabilityLicenseApi({
      fetch: request as unknown as typeof fetch,
      getCsrfToken: () => 'csrf-token',
    });

    await expect(api.redeem('clr1.too-short')).rejects.toBeInstanceOf(CapabilityLicenseApiError);
    expect(request).not.toHaveBeenCalled();
  });

  it('does not send activation without a request token or guess the cause', async () => {
    const request = vi.fn();
    const api = createCapabilityLicenseApi({
      fetch: request as unknown as typeof fetch,
      getCsrfToken: () => null,
    });
    await expect(api.redeem(CONTINUATION)).rejects.toThrow('Activation couldn’t start on this page.');
    expect(request).not.toHaveBeenCalled();
  });

  it('rejects a success response that exposes protected commercial fields', async () => {
    const request = vi.fn(async () => jsonResponse({
      state: 'checking',
      reference_id: 'must-not-reach-browser',
    }));
    const api = createCapabilityLicenseApi({
      fetch: request as unknown as typeof fetch,
      getCsrfToken: () => 'csrf-token',
    });

    await expect(api.redeem(CONTINUATION)).rejects.toThrow('couldn’t be checked');
  });

  it('has only explicit redemption and no readiness fallback transport', () => {
    const request = vi.fn();
    const api = createCapabilityLicenseApi({ fetch: request });
    expect(Object.keys(api)).toEqual(['redeem']);
    expect(request).not.toHaveBeenCalled();
  });

  it.each([
    [410, 'Activation couldn’t be confirmed.'],
    [404, 'Activation couldn’t be confirmed.'],
    [403, 'could not be verified'],
    [409, 'couldn’t be finished with this code'],
    [503, 'Activation couldn’t be confirmed.'],
  ])('keeps redemption failure %i customer-safe and actionable', async (status, message) => {
    const api = createCapabilityLicenseApi({
      fetch: vi.fn(async () => jsonResponse({ detail: 'internal-provider-detail' }, status)) as unknown as typeof fetch,
      getCsrfToken: () => 'csrf-token',
    });

    await expect(api.redeem(CONTINUATION)).rejects.toThrow(message);
    await expect(api.redeem(CONTINUATION)).rejects.not.toThrow('internal-provider-detail');
  });

  it.each([
    ['redemption_expired', 409, 'This code has expired.'],
    ['redemption_conflict', 409, 'already been used'],
    ['redemption_mismatch', 403, 'different computer or account'],
    ['installation_key_unavailable', 503, 'Quit the app from its icon next to the clock, then open it again.'],
    ['hosted_unavailable', 503, 'Activation couldn’t be confirmed.'],
  ])('names the recovery step for the %s refusal', async (detail, status, message) => {
    const api = createCapabilityLicenseApi({
      fetch: vi.fn(async () => jsonResponse({ detail }, status)) as unknown as typeof fetch,
      getCsrfToken: () => 'csrf-token',
    });

    await expect(api.redeem(CONTINUATION)).rejects.toThrow(message);
    await expect(api.redeem(CONTINUATION)).rejects.not.toThrow(detail);
  });
});

it.each([
  [410, 'redemption_expired', 'refused'],
  [409, 'redemption_conflict', 'refused'],
  [403, 'redemption_mismatch', 'refused'],
  [503, 'hosted_unavailable', 'unknown'],
  [503, 'installation_key_unavailable', 'unknown'],
  [409, 'unrecognized', 'unknown'],
  [404, 'unrecognized', 'unknown'],
  [410, 'unrecognized', 'unknown'],
  [403, 'unrecognized', 'unknown'],
])('classifies code response %i %s without assuming acceptance', async (status, detail, outcome) => {
  const api = createCapabilityLicenseApi({
    fetch: vi.fn(async () => jsonResponse({ detail }, status)) as unknown as typeof fetch,
    getCsrfToken: () => 'csrf-token',
  });
  await expect(api.redeem(CONTINUATION)).rejects.toMatchObject({ outcome });
});

it('classifies a lost reply as unknown and a missing token as not sent', async () => {
  const request = vi.fn(async () => { throw new TypeError('network'); });
  const api = createCapabilityLicenseApi({ fetch: request as unknown as typeof fetch, getCsrfToken: () => 'token' });
  await expect(api.redeem(CONTINUATION)).rejects.toMatchObject({ outcome: 'unknown' });
  expect(request).toHaveBeenCalledOnce();
  const unadmitted = createCapabilityLicenseApi({ fetch: request as unknown as typeof fetch, getCsrfToken: () => null });
  await expect(unadmitted.redeem(CONTINUATION)).rejects.toMatchObject({ outcome: 'not_sent' });
  expect(request).toHaveBeenCalledOnce();
});
