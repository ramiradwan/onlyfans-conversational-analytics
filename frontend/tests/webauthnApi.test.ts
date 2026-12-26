import { afterEach, describe, expect, it, vi } from 'vitest';

import { AccessFollower, createWebAuthnApi, lapsedAccess, type PushedAccess } from '../shared-setup/webauthn';

function json(value: unknown): Response {
  return new Response(JSON.stringify(value), {
    headers: { 'Content-Type': 'application/json' },
  });
}

function bytes(value: number[]): ArrayBuffer {
  return new Uint8Array(value).buffer;
}

afterEach(() => { vi.unstubAllGlobals(); sessionStorage.removeItem('desktop-presentation'); });

describe('WebAuthn ceremony API', () => {
  it.each(['issued', 'unavailable', 'lost-reply'])('uses only the admitted first-access request (%s)', async outcome => {
    const generation = '11111111-1111-4111-8111-111111111111';
    sessionStorage.setItem('desktop-presentation', generation);
    const saved = vi.fn();
    const request = vi.fn(async (path: string, _options?: RequestInit) => {
      if (path.endsWith('/desktop/session')) return json({
        role: 'desktop', stage: 'runtime', generation, csrf_token: 'A'.repeat(43),
      });
      if (path.endsWith('/login/initial')) {
        if (outcome === 'lost-reply') throw new TypeError('reply lost');
        if (outcome === 'unavailable') return new Response(JSON.stringify({ detail: 'initial_access_unavailable' }), { status: 409 });
        return json({ csrf_token: 'first-session' });
      }
      if (path.endsWith('/session-state')) return json({
        enrolled: true, authenticated: true, native_required: true, csrf_token: 'first-session',
      });
      throw Error('Unexpected ceremony');
    });
    const api = createWebAuthnApi({ fetch: request, setCsrfToken: saved });
    await expect(api.initial!()).resolves.toBe(outcome !== 'unavailable');
    expect(request.mock.calls.map(([path]) => path)).toEqual([
      '/api/v1/desktop/session', '/api/v1/webauthn/login/initial',
      ...(outcome === 'lost-reply' ? ['/api/v1/webauthn/session-state'] : []),
    ]);
    expect(request.mock.calls[1][1]).toMatchObject({
      method: 'POST', credentials: 'same-origin', redirect: 'error',
      headers: { 'X-Desktop-Generation': generation, 'X-Desktop-CSRF': 'A'.repeat(43) },
    });
    if (outcome !== 'unavailable') expect(saved).toHaveBeenCalledExactlyOnceWith('first-session');
    else expect(saved).not.toHaveBeenCalled();
  });

  it('preserves the explicit native-only status and refuses a legacy assertion as fallback', async () => {
    const credential = vi.fn();
    vi.stubGlobal('navigator', { credentials: { create: credential, get: credential } });
    const request = vi.fn(async (path: string) => path.endsWith('/session-state')
      ? json({ enrolled: false, authenticated: false, native_required: true, csrf_token: null })
      : json({ challenge: 'AQID', rpId: 'bridge.localhost', allowCredentials: [] }));
    const api = createWebAuthnApi({ fetch: request });
    const signal = new AbortController().signal;
    await expect(api.state!(signal)).resolves.toEqual({ enrolled: false, authenticated: false, nativeRequired: true });
    await expect(api.login(signal, true)).rejects.toMatchObject({ stage: 'begin' });
    expect(request.mock.calls.map(([path]) => path)).toEqual(['/api/v1/webauthn/session-state', '/api/v1/webauthn/login/begin']);
    expect(credential).not.toHaveBeenCalled();
  });
  it('restores only the current authenticated session request context and clears it on sign-out', async () => {
    const setCsrfToken = vi.fn();
    const request = vi.fn().mockResolvedValueOnce(json({ enrolled: true, authenticated: true, csrf_token: 'current-session-context' }))
      .mockResolvedValueOnce(json({ enrolled: true, authenticated: false, csrf_token: null }));
    const api = createWebAuthnApi({ fetch: request, setCsrfToken });
    const signal = new AbortController().signal;
    await api.state!(signal); expect(setCsrfToken).toHaveBeenLastCalledWith('current-session-context');
    await api.state!(signal); expect(setCsrfToken).toHaveBeenLastCalledWith(null);
    expect(request.mock.calls.every(([path]) => path.endsWith('/session-state'))).toBe(true);
  });
  it('reads a closed owner session state once without beginning either ceremony', async () => {
    const request = vi.fn(async () => json({ enrolled: false, authenticated: false, csrf_token: null }));
    const api = createWebAuthnApi({ fetch: request as typeof fetch });
    const signal = new AbortController().signal;
    await expect(api.state!(signal)).resolves.toEqual({ enrolled: false, authenticated: false });
    expect(request).toHaveBeenCalledTimes(1);
    expect(request).toHaveBeenCalledWith('/api/v1/webauthn/session-state', expect.objectContaining({ signal: expect.any(AbortSignal), credentials: 'same-origin', cache: 'no-store', redirect: 'error' }));
  });

  it.each([{ enrolled: false, authenticated: true }, { enrolled: false, authenticated: false, extra: 'value' }])('refuses inconsistent or extended session facts', async (state) => {
    const api = createWebAuthnApi({ fetch: vi.fn(async () => json({ ...state, csrf_token: state.authenticated ? 'fixture-csrf' : null })) as typeof fetch });
    await expect(api.state!(new AbortController().signal)).rejects.toMatchObject({ name: 'WebAuthnStatusError', kind: 'invalid' });
  });
  it.each([
    [{ authenticated: true, enrolled: true }, true],
    [{ authenticated: false, enrolled: true }, false],
    [{ authenticated: false, enrolled: false }, false],
    [{ authenticated: true, enrolled: false }, false],
  ])('reconciles a lost finish response without replay or a second ceremony (%j)', async (state, success) => {
    const create = vi.fn(async () => ({ id: 'Bwg', rawId: bytes([7, 8]), type: 'public-key',
      response: { clientDataJSON: bytes([9, 10]), attestationObject: bytes([11, 12]) } }));
    const get = vi.fn();
    vi.stubGlobal('navigator', { credentials: { create, get } });
    const request = vi.fn(async (path: string) => {
      if (path.endsWith('/begin')) return json({ challenge: 'AQID',
        rp: { id: 'bridge.localhost', name: 'Bridge' },
        user: { id: 'BAUG', name: 'creator-1', displayName: 'creator-1' },
        pubKeyCredParams: [{ type: 'public-key', alg: -7 }] });
      if (path.endsWith('/finish')) throw new TypeError('response lost');
      return json({ ...state, csrf_token: state.authenticated ? 'fixture-csrf' : null });
    });
    const attempt = createWebAuthnApi({ fetch: request as typeof fetch }).enroll();
    if (success) await expect(attempt).resolves.toBeUndefined();
    else await expect(attempt).rejects.toMatchObject({ name: 'EnrollmentOutcomeError',
      enrolled: state.authenticated && !state.enrolled ? null : state.enrolled });
    expect(request.mock.calls.map(([path]) => path)).toEqual([
      '/api/v1/webauthn/registration/begin', '/api/v1/webauthn/registration/finish', '/api/v1/webauthn/session-state',
    ]);
    expect(create).toHaveBeenCalledTimes(1);
    expect(get).not.toHaveBeenCalled();
  });

  it('uses the registration contract and base64url challenge round trip', async () => {
    const create = vi.fn(async () => ({
      id: 'Bwg',
      rawId: bytes([7, 8]),
      type: 'public-key',
      response: {
        clientDataJSON: bytes([9, 10]),
        attestationObject: bytes([11, 12]),
      },
    }));
    vi.stubGlobal('navigator', { credentials: { create } });
    const fetch = vi.fn(async () => json(fetch.mock.calls.length === 1 ? {
      challenge: 'AQID-_8',
      rp: { id: 'bridge.localhost', name: 'Bridge' },
      user: { id: 'BAUG', name: 'creator-1', displayName: 'creator-1' },
      pubKeyCredParams: [{ type: 'public-key', alg: -7 }],
    } : { profile: 'local-first-enrollment-result.v1', status: 'registered', csrf_token: 'x'.repeat(43) }));

    await createWebAuthnApi({ fetch }).enroll();

    expect(fetch.mock.calls.map(([path]) => path)).toEqual([
      '/api/v1/webauthn/registration/begin',
      '/api/v1/webauthn/registration/finish',
    ]);
    const publicKey = create.mock.calls[0][0].publicKey;
    expect([...new Uint8Array(publicKey.challenge)]).toEqual([1, 2, 3, 251, 255]);
    expect([...new Uint8Array(publicKey.user.id)]).toEqual([4, 5, 6]);
    expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({
      id: 'Bwg',
      rawId: 'Bwg',
      type: 'public-key',
      response: { clientDataJSON: 'CQo', attestationObject: 'Cww' },
    });
  });

  it('uses the login contract and sends CSRF only when it exists', async () => {
    const get = vi.fn(async () => ({
      id: 'Bwg',
      rawId: bytes([7, 8]),
      type: 'public-key',
      response: {
        clientDataJSON: bytes([9, 10]),
        authenticatorData: bytes([11, 12]),
        signature: bytes([13, 14]),
        userHandle: null,
      },
    }));
    vi.stubGlobal('navigator', { credentials: { get } });
    const fetch = vi.fn(async () => json(fetch.mock.calls.length === 1 ? {
      challenge: 'AQID-_8',
      rpId: 'bridge.localhost',
      allowCredentials: [{ type: 'public-key', id: 'Bwg' }],
      userVerification: 'required',
    } : { csrf_token: 'next-token' }));

    await createWebAuthnApi({ fetch, getCsrfToken: () => 'csrf-token-1' }).login();

    expect(fetch.mock.calls.map(([path]) => path)).toEqual([
      '/api/v1/webauthn/login/begin',
      '/api/v1/webauthn/login/finish',
    ]);
    expect([...new Uint8Array(get.mock.calls[0][0].publicKey.challenge)]).toEqual([1, 2, 3, 251, 255]);
    expect([...new Uint8Array(get.mock.calls[0][0].publicKey.allowCredentials[0].id)]).toEqual([7, 8]);
    expect(fetch.mock.calls[0][1].headers).toEqual({
      Accept: 'application/json',
      'X-CSRF-Token': 'csrf-token-1',
    });
    expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({
      id: 'Bwg',
      rawId: 'Bwg',
      type: 'public-key',
      response: {
        clientDataJSON: 'CQo',
        authenticatorData: 'Cww',
        signature: 'DQ4',
        userHandle: null,
      },
    });
  });
});

function assertion() {
  return { id: 'Bwg', rawId: bytes([7, 8]), type: 'public-key', response: {
    clientDataJSON: bytes([9, 10]), authenticatorData: bytes([11, 12]), signature: bytes([13, 14]), userHandle: null,
  } };
}
const loginOptions = { challenge: 'AQID', rpId: 'bridge.localhost', allowCredentials: [{ type: 'public-key', id: 'Bwg' }] };
it.each([true, false])('reconciles lost login finish once without another assertion authenticated=%s', async (authenticated) => {
  const get = vi.fn(async () => assertion()); const create = vi.fn();
  vi.stubGlobal('navigator', { credentials: { get, create } });
  const request = vi.fn(async (path: string) => {
    if (path.endsWith('/begin')) return json(loginOptions);
    if (path.endsWith('/finish')) throw Error('Lost reply');
    return json({ enrolled: true, authenticated, csrf_token: authenticated ? 'fixture-csrf' : null });
  });
  const attempt = createWebAuthnApi({ fetch: request as typeof fetch }).login();
  if (authenticated) await expect(attempt).resolves.toBeUndefined();
  else await expect(attempt).rejects.toMatchObject({ name: 'LoginOutcomeError', stage: 'finish', outcomeUnknown: false });
  expect(request.mock.calls.map(([path]) => path)).toEqual([
    '/api/v1/webauthn/login/begin', '/api/v1/webauthn/login/finish', '/api/v1/webauthn/session-state',
  ]);
  expect(get).toHaveBeenCalledTimes(1); expect(create).not.toHaveBeenCalled();
});
it('does not reconcile a definite assertion refusal or begin a replacement enrollment', async () => {
  vi.stubGlobal('navigator', { credentials: { get: vi.fn(async () => assertion()) } });
  const request = vi.fn(async (path: string) => path.endsWith('/begin') ? json(loginOptions) : new Response('', { status: 403 }));
  await expect(createWebAuthnApi({ fetch: request as typeof fetch }).login()).rejects.toMatchObject({ stage: 'finish', outcomeUnknown: false });
  expect(request).toHaveBeenCalledTimes(2);
});
it.each([null, 'NotAllowedError'])('keeps the browser refusal ambiguous without submitting finish (%s)', async (failure) => {
  vi.stubGlobal('navigator', { credentials: { get: vi.fn(async () => {
    if (failure) throw new DOMException('Private technical cause', failure);
    return null;
  }) } });
  const request = vi.fn(async () => json(loginOptions));
  await expect(createWebAuthnApi({ fetch: request as typeof fetch }).login()).rejects.toMatchObject({ stage: 'credential' });
  expect(request).toHaveBeenCalledTimes(1);
});
it('bounds a stalled begin and does not start a browser ceremony', async () => {
  const get = vi.fn(); vi.stubGlobal('navigator', { credentials: { get } });
  const request = vi.fn(() => new Promise<Response>(() => {}));
  await expect(createWebAuthnApi({ fetch: request as typeof fetch, requestTimeoutMs: 5 }).login()).rejects.toMatchObject({ stage: 'begin' });
  expect(get).not.toHaveBeenCalled();
});
it('retiring a ceremony aborts credential acquisition and prevents finish', async () => {
  const controller = new AbortController();
  let signal: AbortSignal | undefined;
  vi.stubGlobal('navigator', { credentials: { get: vi.fn((options: CredentialRequestOptions) => {
    signal = options.signal; return new Promise<Credential>(() => {});
  }) } });
  const request = vi.fn(async () => json(loginOptions));
  const attempt = createWebAuthnApi({ fetch: request as typeof fetch }).login(controller.signal);
  while (!signal) await new Promise((resolve) => setTimeout(resolve, 0));
  controller.abort();
  await expect(attempt).rejects.toMatchObject({ stage: 'credential' });
  expect(signal.aborted).toBe(true); expect(request).toHaveBeenCalledTimes(1);
});


it.each([[401, 'session'], [403, 'forbidden'], [404, 'invalid'], [503, 'unavailable']] as const)(
  'classifies passkey status HTTP %s without inventing enrollment', async (status, kind) => {
    const api = createWebAuthnApi({ fetch: vi.fn(async () => new Response('', { status })) as typeof fetch });
    await expect(api.state!(new AbortController().signal)).rejects.toMatchObject({ name: 'WebAuthnStatusError', kind, status });
  });
it('classifies a failed passkey status connection', async () => {
  const api = createWebAuthnApi({ fetch: vi.fn(async () => { throw new TypeError('offline'); }) as typeof fetch });
  await expect(api.state!(new AbortController().signal)).rejects.toMatchObject({ name: 'WebAuthnStatusError', kind: 'network' });
});
it.each([
  [{ available: true, authorization_expired: true }, 'access', 'expired'],
  [{ available: true }, 'unavailable', null],
  [{ available: false, authorization_expired: true }, 'unavailable', null],
] as const)('uses the local saved-data proof to explain an unavailable runtime', async (entry, kind, access) => {
  const request = vi.fn<typeof fetch>().mockResolvedValueOnce(new Response('', { status: 503 }))
    .mockResolvedValueOnce(json(entry));
  const api = createWebAuthnApi({ fetch: request });
  await expect(api.state!(new AbortController().signal)).rejects.toMatchObject({ kind, status: 503, access });
  expect(request).toHaveBeenNthCalledWith(2, '/api/v1/saved-data/available', expect.objectContaining({
    method: 'POST', credentials: 'same-origin', cache: 'no-store',
  }));
});

const refused = (body: string) => createWebAuthnApi({ fetch: vi.fn(async () => new Response(body, { status: 409 })) as typeof fetch })
  .state!(new AbortController().signal).catch((error: unknown) => error);
const frame = (access: string) => `event: access\ndata: {"access":"${access}"}\n\n`;
function events(chunks: string[], close = true, cancel?: () => void): Response {
  const encoder = new TextEncoder();
  return new Response(new ReadableStream({
    start(stream) { for (const chunk of chunks) stream.enqueue(encoder.encode(chunk)); if (close) stream.close(); },
    cancel,
  }), { headers: { 'Content-Type': 'text/event-stream' } });
}

describe('pushed access', () => {
  it.each(['renewing', 'expired', 'removed'] as const)('reads a %s refusal as a lapsed access state', async (access) => {
    const failure = await refused(JSON.stringify({ detail: 'Enrollment state is unavailable', access }));
    expect(failure).toMatchObject({ name: 'WebAuthnStatusError', kind: 'access', status: 409, access });
    expect(lapsedAccess(failure)).toBe(access);
  });

  it.each([
    JSON.stringify({ detail: 'Enrollment state is unavailable', access: 'paused' }),
    JSON.stringify({ detail: 'Enrollment state is unavailable', access: 'renewing', reason: 'membership' }),
    JSON.stringify({ access: 'renewing' }),
    '{"detail":"Enrollment state is unavailable","access":"renewing","access":"removed"}',
    'Enrollment state is unavailable',
  ])('fails closed for an unrecognized refusal: %s', async (body) => {
    const failure = await refused(body);
    expect(failure).toMatchObject({ name: 'WebAuthnStatusError', kind: 'invalid', status: 409 });
    expect(lapsedAccess(failure)).toBeNull();
  });

  it('delivers each access frame across chunk boundaries from one connection', async () => {
    const text = frame('renewing') + ': keepalive\n\n' + 'event: other\ndata: {"access":"removed"}\n\n' + frame('available');
    const controller = new AbortController();
    const received: PushedAccess[] = [];
    const request = vi.fn(async () => events([text.slice(0, 9), text.slice(9, 40), text.slice(40)], false));
    await createWebAuthnApi({ fetch: request as typeof fetch }).watch!(controller.signal, (access) => {
      received.push(access);
      if (received.length === 2) controller.abort();
    });
    expect(received).toEqual(['renewing', 'available']);
    expect(request).toHaveBeenCalledOnce();
    expect(request).toHaveBeenCalledWith('/api/v1/webauthn/session-state/events', expect.objectContaining({
      credentials: 'same-origin', cache: 'no-store', redirect: 'error', headers: { Accept: 'text/event-stream' },
    }));
  });

  it('staggered admission rechecks state and promotes after a slot opens', async () => {
    vi.useFakeTimers();
    const random = vi.spyOn(Math, 'random').mockReturnValue(0.5);
    const stop = new AbortController();
    try {
      const receive = vi.fn();
      const request = vi.fn().mockResolvedValueOnce(new Response('', { status: 429 }))
        .mockResolvedValueOnce(events([frame('removed')]));
      const watching = createWebAuthnApi({ fetch: request as typeof fetch }).watch!(stop.signal, receive);
      await vi.advanceTimersByTimeAsync(1000);
      expect(request).toHaveBeenCalledOnce();
      expect(receive).toHaveBeenCalledWith('available', true);
      await vi.advanceTimersByTimeAsync(500);
      expect(request).toHaveBeenCalledTimes(2);
      expect(receive).toHaveBeenCalledWith('removed', true);
      stop.abort();
      await watching;
    } finally { stop.abort(); random.mockRestore(); vi.useRealTimers(); }
  });

  it('reconnects with a growing delay after invalid or ended streams and stops for a refused origin', async () => {
    vi.useFakeTimers();
    try {
      const received: PushedAccess[] = [];
      const request = vi.fn()
        .mockResolvedValueOnce(events([frame('paused'), frame('available')]))
        .mockResolvedValueOnce(events([frame('removed')]))
        .mockResolvedValueOnce(new Response('', { status: 403 }));
      const watching = createWebAuthnApi({ fetch: request as typeof fetch }).watch!(new AbortController().signal, (access) => received.push(access));
      await vi.advanceTimersByTimeAsync(999);
      expect(request).toHaveBeenCalledOnce();
      await vi.advanceTimersByTimeAsync(1);
      expect(request).toHaveBeenCalledTimes(2);
      await vi.advanceTimersByTimeAsync(2000);
      await watching;
      expect(request).toHaveBeenCalledTimes(3);
      expect(received).toEqual(['removed']);
    } finally { vi.useRealTimers(); }
  });

  it('drops a stream that goes quiet past its keepalive interval', async () => {
    vi.useFakeTimers();
    try {
      const controller = new AbortController();
      let cancelled = false;
      const request = vi.fn()
        .mockResolvedValueOnce(events([frame('available')], false, () => { cancelled = true; }))
        .mockImplementationOnce(async () => { controller.abort(); return new Response('', { status: 503 }); });
      const watching = createWebAuthnApi({ fetch: request as typeof fetch }).watch!(controller.signal, () => undefined);
      await vi.advanceTimersByTimeAsync(44_999);
      expect(cancelled).toBe(false);
      await vi.advanceTimersByTimeAsync(1);
      expect(cancelled).toBe(true);
      await vi.advanceTimersByTimeAsync(1000);
      await watching;
      expect(request).toHaveBeenCalledTimes(2);
    } finally { vi.useRealTimers(); }
  });

  it('starts the reconnect delay over after a connection that lasted', async () => {
    vi.useFakeTimers();
    try {
      const controller = new AbortController();
      let control: ReadableStreamDefaultController<Uint8Array> | undefined;
      const request = vi.fn()
        .mockResolvedValueOnce(events([]))
        .mockResolvedValueOnce(events([]))
        .mockImplementationOnce(async () => new Response(new ReadableStream<Uint8Array>({ start(stream) { control = stream; } }),
          { headers: { 'Content-Type': 'text/event-stream' } }))
        .mockImplementationOnce(async () => { controller.abort(); return new Response('', { status: 503 }); });
      const watching = createWebAuthnApi({ fetch: request as typeof fetch }).watch!(controller.signal, () => undefined);
      await vi.advanceTimersByTimeAsync(3000);
      expect(request).toHaveBeenCalledTimes(3);
      for (let tick = 0; tick < 4; tick++) {
        await vi.advanceTimersByTimeAsync(15_000);
        control!.enqueue(new TextEncoder().encode(': keepalive\n\n'));
      }
      await vi.advanceTimersByTimeAsync(1001);
      control!.close();
      await vi.advanceTimersByTimeAsync(999);
      expect(request).toHaveBeenCalledTimes(3);
      await vi.advanceTimersByTimeAsync(1);
      await watching;
      expect(request).toHaveBeenCalledTimes(4);
    } finally { vi.useRealTimers(); }
  });

  it.each([
    ['a data field over 256 characters', [`event: access\ndata: {"access":"removed"${' '.repeat(240)}}\n\n`, frame('removed')]],
    ['a line over 1024 characters', [`: ${'x'.repeat(1023)}\n\n`, frame('removed')]],
    ['an unterminated line over 1024 characters', ['x'.repeat(1025)]],
  ])('drops a stream with %s and reconnects', async (_case, chunks) => {
    vi.useFakeTimers();
    try {
      const controller = new AbortController();
      const received: PushedAccess[] = [];
      const request = vi.fn()
        .mockResolvedValueOnce(events(chunks, false))
        .mockImplementationOnce(async () => { controller.abort(); return new Response('', { status: 503 }); });
      const watching = createWebAuthnApi({ fetch: request as typeof fetch }).watch!(controller.signal, (access) => received.push(access));
      await vi.advanceTimersByTimeAsync(1000);
      await watching;
      expect(request).toHaveBeenCalledTimes(2);
      expect(received).toEqual([]);
    } finally { vi.useRealTimers(); }
  });

  it('cancels the open stream when the page retires it', async () => {
    const controller = new AbortController();
    let cancelled = false;
    const request = vi.fn(async () => events([frame('available')], false, () => { cancelled = true; }));
    await createWebAuthnApi({ fetch: request as typeof fetch }).watch!(controller.signal, () => controller.abort());
    expect(cancelled).toBe(true);
    expect(request).toHaveBeenCalledOnce();
  });
});

describe('access follower', () => {
  it('reads again once for a pushed value the last read did not observe', () => {
    const reread = vi.fn();
    const follower = new AccessFollower(reread);
    follower.hold(); follower.push('renewing'); follower.release('renewing');
    follower.push('renewing');
    expect(reread).not.toHaveBeenCalled();
    follower.push('available');
    expect(reread).toHaveBeenCalledOnce();
    // A failed read does not ask again until something new is pushed.
    follower.hold(); follower.release(null);
    expect(reread).toHaveBeenCalledOnce();
    follower.push('available');
    expect(reread).toHaveBeenCalledTimes(2);
  });

  it('compares a value pushed during a ceremony when it ends', () => {
    const reread = vi.fn();
    const follower = new AccessFollower(reread);
    follower.hold(); follower.release('available');
    follower.hold(); follower.push('removed'); follower.push('available'); follower.release();
    expect(reread).not.toHaveBeenCalled();
    follower.hold(); follower.push('removed'); follower.release();
    expect(reread).toHaveBeenCalledOnce();
  });

  it('keeps the comparison for a read retired before it answered', () => {
    const reread = vi.fn();
    const follower = new AccessFollower(reread);
    follower.hold(); follower.release('available');
    follower.push('renewing');
    expect(reread).toHaveBeenCalledOnce();
    // A newer read retires the one the push asked for and answers with the older value.
    follower.hold(); follower.abandon();
    follower.hold(); follower.release('available');
    expect(reread).toHaveBeenCalledTimes(2);
  });

  it('compares a read that answered during a ceremony when the ceremony ends', () => {
    const reread = vi.fn();
    const follower = new AccessFollower(reread);
    follower.hold(); follower.release('available');
    follower.push('renewing');
    expect(reread).toHaveBeenCalledOnce();
    follower.hold(); follower.hold();
    follower.release('available');
    expect(reread).toHaveBeenCalledOnce();
    follower.release();
    expect(reread).toHaveBeenCalledTimes(2);
  });
});

it('distinguishes an unconfirmed sign-in finish from a definite refusal', async () => {
  const get = vi.fn(async () => assertion());
  vi.stubGlobal('navigator', { credentials: { get } });
  const request = vi.fn(async (path: string) => {
    if (path.endsWith('/begin')) return json(loginOptions);
    if (path.endsWith('/finish')) throw new TypeError('Lost reply');
    throw new TypeError('Status connection interrupted');
  });
  await expect(createWebAuthnApi({ fetch: request as typeof fetch }).login()).rejects.toMatchObject({
    stage: 'finish', outcomeUnknown: true,
  });
  expect(get).toHaveBeenCalledOnce();
  expect(request).toHaveBeenCalledTimes(3);
});

it('recognizes explicitly unavailable access as a recoverable status', async () => {
  const failure = await refused(JSON.stringify({ detail: 'Enrollment state is unavailable', access: 'unavailable' }));
  expect(failure).toMatchObject({ name: 'WebAuthnStatusError', kind: 'unavailable', status: 409, access: 'unavailable' });
});

it('distinguishes an unreadable saved entry from confirmed absence', async () => {
  const { savedDataEntry } = await import('../shared-setup/saved-data-entry');
  expect(await savedDataEntry(undefined, async () => new Response(null, { status: 503 }))).toBe('unknown');
  expect(await savedDataEntry(undefined, async () => json({ available: false }))).toBe('unavailable');
  for (const status of [401, 403, 404, 409]) {
    expect(await savedDataEntry(undefined, async () => new Response(null, { status }))).toBe('unavailable');
  }
});

it('drains a same-category checkpoint after a held status read', () => {
  const read = vi.fn(), follower = new AccessFollower(read);
  follower.hold();
  follower.push('available', true);
  expect(read).not.toHaveBeenCalled();
  follower.release('available');
  expect(read).toHaveBeenCalledOnce();
});

it('marks a delivered server checkpoint for full session reconciliation', async () => {
  const receive = vi.fn(), stop = new AbortController();
  const request = vi.fn(async () => events([frame('available')], false));
  await createWebAuthnApi({ fetch: request }).watch!(stop.signal, (...args) => { receive(...args); stop.abort(); });
  expect(receive).toHaveBeenCalledWith('available', true);
});

it('coalesces saved entry notifications and ignores an expired read', async () => {
  const { followSavedEntry, invalidateSavedEntry } = await import('../shared-setup/saved-data-entry');
  vi.useFakeTimers();
  const reads: Array<(value: Response) => void> = [];
  const receive = vi.fn();
  const request = vi.fn(() => new Promise<Response>(resolve => reads.push(resolve)));
  vi.stubGlobal('fetch', request);
  const stop = followSavedEntry(receive);
  try {
    for (let n = 0; n < 8; n++) {
      invalidateSavedEntry();
      invalidateSavedEntry();
      expect(request).toHaveBeenCalledTimes(n + 1);
      reads[n](json({ available: true }));
      await vi.advanceTimersByTimeAsync(0);
      expect(receive).toHaveBeenCalledTimes(n + 1);
    }
    invalidateSavedEntry();
    await vi.advanceTimersByTimeAsync(8000 + 2000);
    expect(request).toHaveBeenCalledTimes(10);
    reads[9](json({ available: false }));
    await vi.advanceTimersByTimeAsync(0);
    reads[8](json({ available: true }));
    await vi.advanceTimersByTimeAsync(0);
    expect(receive).toHaveBeenLastCalledWith('unavailable');
  } finally { stop(); vi.useRealTimers(); vi.unstubAllGlobals(); }
});

it.each([[503, 0], [undefined, 8000]])('waits longer after each failed question about saved data: %s', async (status, limit) => {
  const { followSavedEntry } = await import('../shared-setup/saved-data-entry');
  vi.useFakeTimers();
  const request = vi.fn(() => status ? Promise.resolve(new Response(null, { status })) : new Promise<Response>(() => {}));
  vi.stubGlobal('fetch', request);
  const stop = followSavedEntry(vi.fn());
  try {
    let asked = 1;
    for (const wait of [2000, 4000, 8000, 16_000, 30_000, 30_000]) {
      await vi.advanceTimersByTimeAsync(limit + wait - 1);
      expect(request).toHaveBeenCalledTimes(asked);
      await vi.advanceTimersByTimeAsync(1);
      expect(request).toHaveBeenCalledTimes(++asked);
    }
  } finally { stop(); vi.useRealTimers(); vi.unstubAllGlobals(); }
});

it('asks about saved data once more after a refusal only when the page wakes up', async () => {
  const { followSavedEntry } = await import('../shared-setup/saved-data-entry');
  vi.useFakeTimers();
  const receive = vi.fn(), request = vi.fn(async () => new Response(null, { status: 409 }));
  vi.stubGlobal('fetch', request);
  const stop = followSavedEntry(receive);
  try {
    await vi.advanceTimersByTimeAsync(120_000);
    expect(request).toHaveBeenCalledOnce();
    expect(receive).toHaveBeenLastCalledWith('unavailable');
    window.dispatchEvent(new Event('focus'));
    expect(request).toHaveBeenCalledTimes(2);
  } finally { stop(); vi.useRealTimers(); vi.unstubAllGlobals(); }
});

it('hears a changed entry to saved data from the stream, also after a lost connection, and asks for none', async () => {
  const { followSavedEntry } = await import('../shared-setup/saved-data-entry');
  vi.useFakeTimers();
  const receive = vi.fn(), stop = new AbortController(), encoder = new TextEncoder();
  let answer!: (value: Response) => void;
  const asked = vi.fn(() => new Promise<Response>(resolve => { answer = resolve; }));
  vi.stubGlobal('fetch', asked);
  let stream!: ReadableStreamDefaultController<Uint8Array>;
  const request = vi.fn(async () => new Response(new ReadableStream<Uint8Array>({ start: opened => { stream = opened; } }),
    { headers: { 'Content-Type': 'text/event-stream' } }));
  const push = async (entry: object) => {
    stream.enqueue(encoder.encode(`${frame('available')}event: saved\ndata: ${JSON.stringify(entry)}\n\n`));
    await vi.advanceTimersByTimeAsync(0);
  };
  const unfollow = followSavedEntry(receive);
  try {
    void createWebAuthnApi({ fetch: request as typeof fetch }).watch!(stop.signal, vi.fn());
    await vi.advanceTimersByTimeAsync(0);
    await push({ available: false });
    // The answer to the first question is older than what the program has said since.
    answer(json({ available: true }));
    await vi.advanceTimersByTimeAsync(0);
    expect(receive.mock.calls).toEqual([['unavailable']]);
    for (let n = 0; n < 8; n++) { await vi.advanceTimersByTimeAsync(15_000); await push({ available: true }); }
    expect(receive).toHaveBeenLastCalledWith('available');
    expect(asked).toHaveBeenCalledOnce();

    asked.mockRejectedValue(new TypeError('offline'));
    stream.close();
    await vi.advanceTimersByTimeAsync(1000);
    expect(request).toHaveBeenCalledTimes(2);
    await push({ available: true, authorization_expired: true });
    expect(receive).toHaveBeenLastCalledWith('authorization-expired');
    asked.mockClear();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(asked).not.toHaveBeenCalled();
  } finally { unfollow(); stop.abort(); vi.useRealTimers(); vi.unstubAllGlobals(); }
});
