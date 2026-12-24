import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { getStatusPresentation } from '../src/layouts/AppAppBar';
import { readiness, readStoreData, recheck, resultVersion, startReadiness, verifyBinding } from '../src/services/startupReadiness';
import { parseBridgeToBrainMessage } from '../src/protocol';
import {
  BridgeWebSocketService,
  type WebSocketLike,
} from '../src/services/websocketService';
import { createCommittedRead } from '../src/hooks/useCommittedRead';
import { bridgeTransportStore, createBridgeTransportStore } from '../src/store/transportStore';

const FIXTURES = resolve(process.cwd(), '../shared/fixtures/protocol/v2');
const BRIDGE_SESSION_ID = '60000000-0000-4000-8000-000000000001';

function fixture(name: string): Record<string, any> {
  return JSON.parse(readFileSync(resolve(FIXTURES, `${name}.json`), 'utf8'));
}

class MockSocket implements WebSocketLike {
  readyState = 0;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: (() => void) | null = null;
  sent: string[] = [];
  closeCode: number | undefined;

  send(data: string): void {
    this.sent.push(data);
  }

  close(code?: number): void {
    this.closeCode = code;
    this.readyState = 3;
    this.onclose?.();
  }

  open(): void {
    this.readyState = 1;
    this.onopen?.();
  }

  receive(document: unknown): void {
    this.onmessage?.({ data: JSON.stringify(document) });
  }

  drop(): void {
    this.readyState = 3;
    this.onclose?.();
  }
}

function harness(store = createBridgeTransportStore()) {
  const sockets: MockSocket[] = [];
  const service = new BridgeWebSocketService({
    authTicket: 'test-bridge-auth-ticket',
    bridgeSessionId: BRIDGE_SESSION_ID,
    creatorAccountId: 'dev-creator-account',
    store,
    random: () => 0.5,
    idFactory: () => '90000000-0000-4000-8000-000000000001',
    webSocketFactory: () => {
      const socket = new MockSocket();
      sockets.push(socket);
      return socket;
    },
  });
  return { service, sockets, store };
}

function completeHandshake(socket: MockSocket, connectionId?: string): void {
  const session = fixture('bridge.session');
  if (connectionId) session.payload.connection_id = connectionId;
  socket.receive(session);
}

beforeEach(() => {
  vi.spyOn(Math, 'random').mockReturnValue(0.5);
  vi.useFakeTimers();
  vi.setSystemTime(new Date('2026-07-19T10:04:01Z'));
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe('Bridge WebSocket lifecycle', () => {
  it.each(['upgrade', 'hello', 'first frame', 'checkpoint'])('rebinds on missing %s and ignores the retired socket', async stage => {
    const { service, sockets, store } = harness();
    service.connect();
    const socket = sockets[0];
    if (stage !== 'upgrade') socket.open();
    if (stage === 'first frame' || stage === 'checkpoint') {
      const session = fixture('bridge.session');
      session.payload.binding = 'boot.scope';
      socket.receive(session);
      expect(store.getState().connection).toBe('connected');
    }
    if (stage === 'checkpoint') {
      socket.receive(fixture('state.snapshot'));
      socket.receive({ ...fixture('agent.state'), type: 'companion.state', payload: {
        creator_account_id: 'dev-creator-account', revision: 1, changed_at: new Date().toISOString(), view_revision: 42,
      } });
    }
    await vi.advanceTimersByTimeAsync(stage === 'checkpoint' ? 9999 : 2999);
    expect(socket.closeCode).toBeUndefined();
    await vi.advanceTimersByTimeAsync(501);
    expect(sockets).toHaveLength(2);
    socket.receive(fixture('agent.state'));
    expect(store.getState().agent).toBeNull();
    service.disconnect();
  });

  it('rejects late search replies on replacement, cancellation and disconnect', () => {
    const { service, sockets } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();
    const session = fixture('bridge.session');
    session.payload.binding = 'boot.scope';
    socket.receive(session);
    const result = vi.fn();
    const receive = (correlation_id: string) => socket.receive({ ...fixture('agent.state'), type: 'inbox.result', correlation_id,
      payload: { creator_account_id: 'dev-creator-account', items: [], total: 0, more: false } });
    service.search('東', false, null, result);
    const first = JSON.parse(socket.sent.at(-1)!).message_id;
    service.search('a', true, null, result);
    const second = JSON.parse(socket.sent.at(-1)!).message_id;
    expect(first).not.toBe(second);
    receive(first);
    expect(result).not.toHaveBeenCalled();
    receive(second);
    expect(result).toHaveBeenCalledTimes(1);
    service.search(null, false, null);
    receive(second);
    service.disconnect();
    receive(second);
    expect(result).toHaveBeenCalledTimes(1);
  });

  it('repairs a dropped final data frame against the applied revision', () => {
    const { service, sockets } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();
    const session = fixture('bridge.session');
    session.payload.binding = 'boot.scope';
    socket.receive(session);
    socket.receive(fixture('state.snapshot'));
    const head = (view_revision: number) => socket.receive({ ...fixture('agent.state'), type: 'companion.state', payload: {
      creator_account_id: 'dev-creator-account', revision: 5, changed_at: new Date().toISOString(), view_revision,
    } });
    head(42);
    expect(socket.sent).toHaveLength(1);
    head(43);
    expect(JSON.parse(socket.sent.at(-1)!).type).toBe('state.resync');
    service.disconnect();
  });

  it('checks a replacement binding while the previous check is still pending', async () => {
    const held = Promise.withResolvers<Response>();
    const checks: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
      if (init.method === 'HEAD') {
        checks.push(new Headers(init.headers).get('X-Bridge-Binding')!);
        return held.promise;
      }
      return new Response(null, { status: 503 });
    }));
    const ended = vi.fn();
    const first = startReadiness(ended, 'first');
    const pending = verifyBinding();
    first();
    const second = startReadiness(ended, 'second');
    try {
      const current = verifyBinding();
      void verifyBinding();
      held.resolve(new Response(null, { status: 401 }));
      await Promise.all([pending, current]);
      expect(checks).toEqual(['first', 'second']);
      expect(ended).toHaveBeenCalledOnce();
    } finally { second(); }
  });

  it('drops a held analytics reply on same-account replacement and rejects an earlier boot', async () => {
    let binding = 'old.scope';
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' }, { headers: { 'X-Bridge-Binding': binding } })));
    const ended = vi.fn();
    const first = startReadiness(ended, binding);
    await vi.advanceTimersByTimeAsync(0);
    let release!: (response: Response) => void;
    const pending = readStoreData('analytics', () => new Promise(resolve => { release = resolve; }), '/api/v1/analytics', {});
    first();
    binding = 'new.scope';
    const second = startReadiness(ended, binding);
    const { service, sockets, store } = harness();
    try {
      release(Response.json({}));
      await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
      await vi.advanceTimersByTimeAsync(0);
      service.connect();
      sockets[0].open();
      expect(JSON.parse(sockets[0].sent[0]).payload.capabilities).toContain('bridge.lifetime');
      const session = fixture('bridge.session');
      session.payload.binding = 'old.scope';
      sockets[0].receive(session);
      expect(store.getState().protocolError?.code).toBe('unauthorized');
      expect(store.getState().session).toBeNull();
    } finally { service.disconnect(); second(); vi.unstubAllGlobals(); }
  });

  it('follows a refused analytics session', async () => {
    const ended = vi.fn();
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' }, { headers: { 'X-Bridge-Binding': 'boot.scope' } })));
    const stop = startReadiness(ended, 'boot.scope');
    try {
      await vi.advanceTimersByTimeAsync(0);
      const refused = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => new Response(null, { status: 401 }));
      await readStoreData('analytics', refused, '/api/v1/analytics', {}).catch(() => undefined);
      expect(new Headers(refused.mock.calls[0][1]?.headers).get('X-Bridge-Binding')).toBe('boot.scope');
      expect(ended).toHaveBeenCalledOnce();
    } finally { stop(); vi.unstubAllGlobals(); }
  });
  it('negotiates, stores and fences catch-up freshness across reconnects', () => {
    const { service, sockets, store } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();
    expect(JSON.parse(socket.sent[0]).payload.capabilities).toContain('state.catchup_freshness');
    expect(JSON.parse(socket.sent[0]).payload.capabilities).toContain('companion.checkpoint');
    completeHandshake(socket);
    const snapshot = fixture('state.snapshot');
    const freshness = { status: 'current', reason: null, gap_epoch: 1, uncertain_since: null,
      check_id: null, last_closed_at: '2026-07-19T10:00:00Z', observing_since: '2026-07-19T10:00:00Z', evaluated_at: '2026-07-19T10:00:00Z' };
    snapshot.payload.catchup_freshness = freshness;
    socket.receive(snapshot);
    expect(store.getState().catchupFreshness).toEqual(freshness);
    const delta = fixture('state.delta');
    delta.payload.view_revision = snapshot.payload.view_revision + 1;
    const paused = { ...freshness, status: 'paused', reason: 'extension_offline' };
    delta.payload.changes = [{ type: 'catchup_freshness.replace', catchup_freshness: paused }];
    socket.receive(delta);
    expect(store.getState().catchupFreshness).toEqual(paused);
    socket.receive({ ...snapshot, payload: { ...snapshot.payload, view_revision: delta.payload.view_revision + 1, catchup_freshness: { ...freshness, reason: 'unknown_reason' } } });
    expect(store.getState().readModelState).toBe('resyncing');
    service.disconnect();
    service.connect();
    sockets[1].open();
    completeHandshake(sockets[1]);
    expect(store.getState().catchupFreshness).toBeNull();
    store.bindAccount('different');
    expect(store.getState().catchupFreshness).toBeNull();
    service.disconnect();
  });
  it('uses the golden handshake and dispatches all initial state slices', () => {
    const { service, sockets, store } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();

    const hello = parseBridgeToBrainMessage(JSON.parse(socket.sent[0]));
    expect(hello.type).toBe('bridge.hello');
    expect(hello.payload.auth_ticket).toBe('test-bridge-auth-ticket');
    expect(hello.payload.bridge_session_id).toBe(BRIDGE_SESSION_ID);

    completeHandshake(socket);
    socket.receive(fixture('state.snapshot'));
    socket.receive(fixture('presence.state'));
    socket.receive(fixture('agent.state'));
    socket.receive(fixture('system.state'));

    const state = store.getState();
    expect(state.connection).toBe('connected');
    expect(state.readModelState).toBe('realtime');
    expect(state.viewRevision).toBe(42);
    expect(state.presence?.freshness).toBe('current');
    expect(state.agent?.status).toBe('connected');
    expect(state.system?.readiness).toBe('ready');
  });

  it('applies only contiguous deltas and sends state.resync on a gap', () => {
    const { service, sockets, store } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();
    completeHandshake(socket);
    socket.receive(fixture('state.snapshot'));

    const fresh = fixture('state.delta');
    fresh.payload.changes = [{ type: 'live_freshness.replace', live_freshness: fixture('state.snapshot').payload.live_freshness }];
    socket.receive(fresh);
    expect(store.getState().viewRevision).toBe(43);
    socket.receive(fresh);
    expect(store.getState().viewRevision).toBe(43);

    const gap = fixture('state.delta');
    gap.payload.view_revision = 45;
    socket.receive(gap);
    const resync = parseBridgeToBrainMessage(JSON.parse(socket.sent.at(-1)!));
    expect(resync.type).toBe('state.resync');
    expect(resync.payload.reason).toBe('revision_gap');
    expect(resync.payload.last_applied_view_revision).toBe(43);
    expect(store.getState().readModelState).toBe('resyncing');
  });

  it('turns the invalid state.snapshot fixture into resync without crashing', () => {
    const { service, sockets, store } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();
    completeHandshake(socket);
    socket.receive(fixture('state.snapshot'));

    const invalidSnapshot = fixture('invalid/wrong-type.state.snapshot');
    socket.receive(invalidSnapshot);

    const resync = parseBridgeToBrainMessage(JSON.parse(socket.sent.at(-1)!));
    expect(resync.type).toBe('state.resync');
    expect(resync.payload.reason).toBe('invalid_delta');
    expect(store.getState().readModelState).toBe('resyncing');
  });

  it.each([true, false])('expires current presence during a drop: %s', dropped => {
    const { service, sockets, store } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();
    completeHandshake(socket);
    socket.receive(fixture('presence.state'));

    expect(store.getState().presence?.freshness).toBe('current');
    if (dropped) socket.drop();
    vi.advanceTimersByTime(120_000);
    expect(store.getState().presence?.freshness).toBe('unknown');
    expect(store.getState().presence?.online_platform_user_ids).toEqual([]);
    expect(store.getState().presence?.last_observation).not.toBeNull();
  });

  it('reconnects with backoff and repeats the hello/session handshake', () => {
    const { service, sockets, store } = harness();
    service.connect();
    sockets[0].open();
    completeHandshake(sockets[0]);
    sockets[0].receive(fixture('state.snapshot'));

    sockets[0].drop();
    expect(store.getState().connection).toBe('reconnecting');
    vi.advanceTimersByTime(500);
    expect(sockets).toHaveLength(2);
    sockets[1].open();
    expect(JSON.parse(sockets[1].sent[0]).type).toBe('bridge.hello');
    expect(JSON.parse(sockets[1].sent[0]).payload.last_view_revision).toBe(42);

    completeHandshake(sockets[1], '10000000-0000-4000-8000-000000000099');
    sockets[1].receive(fixture('state.snapshot'));
    expect(store.getState().connection).toBe('connected');
    expect(store.getState().session?.connection_id).toBe(
      '10000000-0000-4000-8000-000000000099',
    );
  });

  it('honors fatal non-retryable protocol.error without a reconnect storm', () => {
    const { service, sockets, store } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();
    const error = fixture('protocol.error');
    error.payload.fatal = true;
    error.payload.retryable = false;
    socket.receive(error);

    expect(socket.closeCode).toBe(1002);
    vi.runAllTimers();
    expect(sockets).toHaveLength(1);
    expect(store.getState().protocolError?.fatal).toBe(true);
  });
});

function readySocket() {
  let inbox = 'ready';
  const checks = vi.fn(async () => Response.json({ inbox, findings: 'ready', analytics: 'ready' }));
  vi.stubGlobal('fetch', checks);
  const stop = startReadiness(vi.fn());
  const { service, sockets, store } = harness();
  service.connect();
  return { sockets, store, checks, setInbox(value: string) { inbox = value; },
    status: () => getStatusPresentation(store.getState()).label,
    dispose: () => { service.disconnect(); stop(); vi.unstubAllGlobals(); } };
}

it.each(['inbox', 'analytics'])('replaces discovery on bind, including %s regression and recovery', async store => {
  const binding = 'boot.scope';
  const checks = vi.fn(async () => Response.json({ inbox: 'ready', findings: 'starting', analytics: 'starting' }, { headers: { 'X-Bridge-Binding': binding } }));
  vi.stubGlobal('fetch', checks);
  const stop = startReadiness(vi.fn(), binding);
  const { service, sockets } = harness();
  try {
    service.connect();
    await vi.advanceTimersByTimeAsync(0);
    sockets[0].open();
    const session = fixture('bridge.session');
    session.payload.binding = binding;
    sockets[0].receive(session);
    function push(value: string, marker = binding) {
      const state = fixture('system.state');
      state.payload.startup = { binding: marker, findings: 'ready', analytics: 'ready', inbox: 'ready', [store]: value };
      sockets[0].receive(state);
    }
    push('ready');
    expect(readiness()?.analytics).toBe('ready');
    push('unavailable', 'former.scope');
    expect(readiness()?.[store]).toBe('ready');
    push('starting');
    expect(readiness()?.[store]).toBe('starting');
    push('ready');
    await vi.advanceTimersByTimeAsync(2300);
    expect(readiness()?.[store]).toBe('ready');
    expect(sockets).toHaveLength(1);
    expect(checks).toHaveBeenCalledTimes(2); // Initial GET and session HEAD.
  } finally { service.disconnect(); stop(); vi.unstubAllGlobals(); }
});

it('keeps a connection whose list arrives between its first frames and its first checkpoint', async () => {
  const { service, sockets, store } = harness();
  try {
    service.connect();
    const [socket] = sockets;
    socket.open();
    const session = fixture('bridge.session');
    session.payload.binding = 'boot.scope';
    socket.receive(session);
    // The list is withheld, so the first companion state names no revision of it.
    const companion = { ...fixture('agent.state'), type: 'companion.state', payload: {
      creator_account_id: 'dev-creator-account', revision: 1, changed_at: new Date().toISOString() } };
    socket.receive(companion);
    await vi.advanceTimersByTimeAsync(2000);
    const list = fixture('state.snapshot');
    socket.receive(list);
    await vi.advanceTimersByTimeAsync(3000);
    expect(socket.closeCode).toBeUndefined();
    socket.receive({ ...companion, payload: { ...companion.payload, view_revision: list.payload.view_revision } });
    await vi.advanceTimersByTimeAsync(5000);
    expect(socket.closeCode).toBeUndefined();
    expect(sockets).toHaveLength(1);
    expect(store.getState().readModelState).toBe('realtime');
  } finally { service.disconnect(); }
});

it.each([0, 1])('opens the connection, and again after %i removals, while the analysis takes longer to tell', async removed => {
  const binding = 'boot.scope';
  let removals = 0;
  // The service answers for the inbox at once, and for the analysis only when the page asks for all of it.
  const checks = vi.fn((url: string) => url.endsWith('?opening=true')
    ? Promise.resolve(Response.json({ inbox: 'ready', findings: 'ready', removals }, { headers: { 'X-Bridge-Binding': binding } }))
    : new Promise<Response>(() => {}));
  vi.stubGlobal('fetch', checks);
  const stop = startReadiness(vi.fn(), binding);
  const { service, sockets } = harness();
  try {
    service.connect();
    await vi.advanceTimersByTimeAsync(0);
    expect(sockets).toHaveLength(1);
    expect(readiness()?.analytics).toBe('checking');
    sockets[0].open();
    const session = fixture('bridge.session');
    session.payload.binding = binding;
    sockets[0].receive(session);
    const state = fixture('system.state');
    state.payload.startup = { binding, inbox: 'ready', findings: 'ready', analytics: 'ready', removals: 0 };
    sockets[0].receive(state);
    expect(readiness()?.analytics).toBe('ready');
    const metrics = resultVersion('metrics');
    removals = removed;
    sockets[0].drop();
    await vi.advanceTimersByTimeAsync(100);
    expect(sockets).toHaveLength(2);
    // Without a removal, the Summary stays on the page until the connection brings its state.
    expect(readiness()?.analytics).toBe(removed ? 'starting' : 'ready');
    expect(resultVersion('metrics')).toBe(metrics + removed);
  } finally { service.disconnect(); stop(); vi.unstubAllGlobals(); }
});

it('reconnects immediately on unchanged ready after a missed check', async () => {
  const x = readySocket();
  try {
    await vi.advanceTimersByTimeAsync(0);
    for (let attempt = 0; attempt < 7; attempt++) {
      x.sockets.at(-1)!.drop();
      await vi.advanceTimersByTimeAsync(31000);
      expect(x.sockets).toHaveLength(attempt + 2);
    }
    const before = x.checks.mock.calls.length;
    x.checks.mockRejectedValueOnce(new Error('missed'));
    x.sockets.at(-1)!.drop();
    await vi.advanceTimersByTimeAsync(99);
    expect(x.checks).toHaveBeenCalledTimes(before + 1);
    expect(x.sockets).toHaveLength(8);
    await vi.advanceTimersByTimeAsync(1);
    expect(x.checks).toHaveBeenCalledTimes(before + 2);
    expect(x.sockets).toHaveLength(9);
    await vi.advanceTimersByTimeAsync(31000);
    expect(x.sockets).toHaveLength(9);
  } finally { x.dispose(); }
});

it('reconnects at the successful check after a restart with repeated missed checks', async () => {
  const x = readySocket();
  try {
    await vi.advanceTimersByTimeAsync(0);
    establish(x.sockets[0]);
    let reachable = false;
    const checks: number[] = [];
    x.checks.mockImplementation(async () => {
      checks.push(Date.now());
      if (!reachable) throw new TypeError();
      return Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' });
    });
    x.sockets[0].drop();
    for (let second = 0; second < 16; second++) {
      await vi.advanceTimersByTimeAsync(1000);
      if (x.sockets.at(-1)!.readyState !== 3) x.sockets.at(-1)!.drop();
    }
    await vi.advanceTimersByTimeAsync(0);
    expect(checks.map(value => value - checks[0])).toEqual([0, 100, 350, 850, 1850, 3850, 5850, 7850, 9850, 11850, 13850, 15850]);
    expect(x.sockets).toHaveLength(1);
    const count = x.sockets.length;
    reachable = true;
    window.dispatchEvent(new Event('online'));
    await vi.advanceTimersByTimeAsync(0);
    expect(x.sockets).toHaveLength(count + 1);
    const last = x.checks.mock.calls.length;
    await vi.advanceTimersByTimeAsync(60000);
    expect(x.sockets).toHaveLength(count + 1);
    expect(x.checks).toHaveBeenCalledTimes(last);
  } finally { x.dispose(); }
});

function establish(socket: MockSocket) {
  socket.open();
  completeHandshake(socket);
  const snapshot = fixture('state.snapshot');
  snapshot.payload.catchup_freshness = { status: 'current', reason: null, gap_epoch: 1, uncertain_since: null,
    check_id: null, last_closed_at: '2026-07-19T10:00:00Z', observing_since: '2026-07-19T10:00:00Z', evaluated_at: '2026-07-19T10:00:00Z' };
  snapshot.payload.live_freshness.expires_at = new Date(Date.now() + 60000).toISOString();
  socket.receive(snapshot);
  socket.receive(fixture('agent.state'));
}

it.each(['method', 'callback'])('drops protected data immediately on lock during reconnect by %s', async mode => {
  const x = readySocket();
  try {
    await vi.advanceTimersByTimeAsync(0);
    establish(x.sockets[0]);
    x.sockets[0].drop();
    expect(x.store.getState().viewRevision).not.toBeNull();
    const report = mode === 'callback' ? x.store.setProtocolError : x.store.setProtocolError.bind(x.store);
    report({ code: 'unauthorized', fatal: true, retryable: false, detail: '', related_message_id: null });
    expect(x.store.getState().viewRevision).toBeNull();
    expect(x.store.getState().reconnectGrace).toBeUndefined();
    expect(x.store.getState().agent).toBeNull();
  } finally { x.dispose(); }
});

it('withdraws a current claim when its live proof expires without another frame', async () => {
  const x = readySocket();
  try {
    await vi.advanceTimersByTimeAsync(0);
    establish(x.sockets[0]);
    expect(x.status()).toBe('Up to date');
    await vi.advanceTimersByTimeAsync(60001);
    expect(x.status()).toBe('Catching up');
  } finally { x.dispose(); }
});

it.each(['recovers', 'stays offline', 'loses a second session before its snapshot', 'starts again', 'starts during reconnect'])('holds established status across a drop that %s', async outcome => {
  const x = readySocket();
  try {
    await vi.advanceTimersByTimeAsync(0);
    establish(x.sockets[0]);
    expect(x.status()).toBe('Up to date');
    const labels: string[] = [];
    const off = x.store.subscribe(() => labels.push(x.status()));
    if (outcome === 'starts again') x.setInbox('starting');
    x.sockets[0].drop();
    expect(x.store.getState().session).toBeNull();
    expect(x.status()).toBe('Reconnecting…');
    await vi.advanceTimersByTimeAsync(1000);
    if (outcome === 'starts again') {
      await vi.advanceTimersByTimeAsync(9000);
      expect(x.sockets).toHaveLength(1);
      expect(x.status()).not.toBe('Status connection interrupted');
      expect(labels).not.toContain('Status connection interrupted');
    } else {
      expect(x.status()).toBe('Reconnecting…');
      expect(x.sockets).toHaveLength(2);
      if (outcome === 'starts during reconnect') {
        x.setInbox('starting');
        recheck('inbox', 'starting');
        await vi.advanceTimersByTimeAsync(4000);
        expect(x.status()).not.toBe('Status connection interrupted');
        expect(labels).not.toContain('Status connection interrupted');
      } else if (outcome === 'recovers') {
        establish(x.sockets[1]);
        await vi.advanceTimersByTimeAsync(4000);
        expect(x.status()).toBe('Up to date');
        expect(labels).not.toContain('Status connection interrupted');
      } else {
        if (outcome === 'loses a second session before its snapshot') {
          x.sockets[1].open();
          completeHandshake(x.sockets[1]);
          expect(x.status()).toBe('Catching up');
        }
        x.sockets[1].drop();
        expect(x.store.getState().session).toBeNull();
        await vi.advanceTimersByTimeAsync(1999);
        expect(x.store.getState().reconnectGrace).toBeDefined();
        expect(x.status()).toBe('Reconnecting…');
        await vi.advanceTimersByTimeAsync(1);
        expect(x.status()).toBe('Reconnecting…');
        expect(x.store.getState().reconnectGrace).toBeUndefined();
        x.sockets.at(-1)!.drop();
        await vi.advanceTimersByTimeAsync(1000);
        expect(x.status()).toBe('Reconnecting…');
        expect(x.store.getState().reconnectGrace).toBeUndefined();
      }
    }
    off();
  } finally { x.dispose(); }
});

it('bounds checks when a ready server keeps refusing the socket', async () => {
  const x = readySocket();
  try {
    await vi.advanceTimersByTimeAsync(0);
    for (let i = 0; i < 50; i++) {
      if (x.sockets.at(-1)!.readyState !== 3) x.sockets.at(-1)!.drop();
      await vi.advanceTimersByTimeAsync(100);
    }
    expect(x.checks.mock.calls.length).toBeLessThanOrEqual(8);
    expect(x.sockets.length).toBeGreaterThan(4);
  } finally { x.dispose(); }
});

it('dropped same-revision rebind snapshot gets repaired while checkpoints arrive',async()=>{
  const {service,sockets,store}=harness();
  const baseline=fixture('state.snapshot');
  const checkpoint=()=>({ ...fixture('agent.state'), type:'companion.state', payload:{
    creator_account_id:'dev-creator-account', revision:1, changed_at:new Date().toISOString(),view_revision:baseline.payload.view_revision,
  }});
  function accept(socket:MockSocket,id:string) {
    socket.open();
    const session=fixture('bridge.session');
    Object.assign(session.payload,{binding:'boot.scope',connection_id:id});
    socket.receive(session);
  }
  service.connect();
  accept(sockets[0],'10000000-0000-4000-8000-000000000001');
  sockets[0].receive(baseline);
  sockets[0].receive(checkpoint());
  sockets[0].drop();
  await vi.advanceTimersByTimeAsync(500);
  accept(sockets[1],'10000000-0000-4000-8000-000000000002');
  for(let n=0;n<4;n++){
    sockets[1].receive(checkpoint());
    await vi.advanceTimersByTimeAsync(5000);
  }
  service.disconnect();
  expect(sockets.length>2||sockets[1].sent.some(f=>JSON.parse(f).type==='state.resync')).toBe(true);
});

it('identity conflict clears the last accepted data',()=>{
  const {service,sockets,store}=harness();
  service.connect();
  const socket=sockets[0];
  socket.open();
  const session=fixture('bridge.session');
  session.payload.binding='boot.scope';
  socket.receive(session);
  socket.receive(fixture('state.snapshot'));
  const conflicting=fixture('agent.state');
  conflicting.payload.creator_account_id='other-fixture';
  socket.receive(conflicting);
  expect(store.getState().conversations).toEqual([]);
  expect(store.getState().viewRevision).toBeNull();
  service.disconnect();
});

it('clears the invalidated baseline before reconnecting', () => {
  const { service, sockets, store } = harness();
  service.connect();
  const socket = sockets[0];
  socket.open();
  completeHandshake(socket);
  socket.receive(fixture('state.snapshot'));
  expect(store.getState().conversations.length).toBeGreaterThan(0);
  (socket.onclose as WebSocketLike['onclose'])?.({ code: 1012 });
  expect(store.getState().conversations).toEqual([]);
  service.disconnect();
});

it('live starting frame before first snapshot keeps readiness push active',async()=>{
  const binding='boot.scope';
  const checks=vi.fn(async()=>Response.json({inbox:'ready',findings:'ready',analytics:'ready'},{headers:{'X-Bridge-Binding':binding}}));
  vi.stubGlobal('fetch',checks);
  const stop=startReadiness(vi.fn(),binding);
  const {service,sockets}=harness();
  try{
    service.connect();
    await vi.advanceTimersByTimeAsync(0);
    sockets[0].open();
    const session=fixture('bridge.session');
    session.payload.binding=binding;
    sockets[0].receive(session);
    const state=fixture('system.state');
    state.payload.startup={binding,inbox:'starting',findings:'ready',analytics:'ready'};
    sockets[0].receive(state);
    sockets[0].receive({...fixture('agent.state'),type:'companion.state',payload:{
      creator_account_id:'dev-creator-account',revision:1,changed_at:new Date().toISOString(),
    }});
    expect(readiness()?.inbox).toBe('starting');
    await vi.advanceTimersByTimeAsync(3001);
    expect(sockets[0].closeCode).toBeUndefined();
  }finally{service.disconnect();stop();vi.unstubAllGlobals();}
});

it('repairs a missed window replacement at the requested place without replaying search', async () => {
  const { sockets, service, store } = harness();
  const check = vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' },
    { headers: { 'X-Bridge-Binding': 'boot.scope' } }));
  const stop = startReadiness(vi.fn(), 'boot.scope');
  try {
    await vi.advanceTimersByTimeAsync(0);
    service.setInboxWindow({ selected: 'outside', start: 'ff01' });
    service.connect();
    const socket = sockets[0];
    socket.open();
    const expected = { selected: 'outside', start: 'ff01' };
    const hello = JSON.parse(socket.sent[0]);
    expect(hello.payload.capabilities).toContain('inbox.window');
    expect(hello.payload.window).toEqual(expected);
    const session = fixture('bridge.session');
    session.payload.binding = 'boot.scope';
    socket.receive(session);
    const data = fixture('state.snapshot');
    // The page's first chat moved up, so its first row has another rank.
    data.payload.window = { total: 1000, unread: 92, next: 'ff09', previous: '00', selected: null,
      generation: 'first', revision: 42, start: 'ff01', rank: 'ff02' };
    socket.receive(data);
    expect(store.getState().window?.total).toBe(1000);
    socket.receive({ ...fixture('agent.state'), type: 'companion.state', payload: {
      creator_account_id: session.payload.creator_account_id, revision: 7,
      changed_at: new Date().toISOString(), view_revision: 43,
    } });
    const retry = JSON.parse(socket.sent.at(-1)!);
    expect(retry.type).toBe('state.resync');
    expect(retry.payload.window).toEqual(expected);
    expect(socket.sent).toHaveLength(2);

    // An earlier repair can arrive between Next and its answer.
    service.setInboxWindow({ start: 'ff09' });
    data.payload.view_revision = 43;
    socket.receive(data);
    service.requestResync('revision_gap');
    expect(JSON.parse(socket.sent.at(-1)!).payload.window).toEqual({ selected: 'outside', start: 'ff09' });
  } finally { service.disconnect(); stop(); check.mockRestore(); }
});

it('says which conversation is on the screen, and when there is none', async () => {
  const { sockets, service } = harness();
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' },
    { headers: { 'X-Bridge-Binding': 'boot.scope' } }));
  const stop = startReadiness(vi.fn(), 'boot.scope');
  try {
    await vi.advanceTimersByTimeAsync(0);
    service.setInboxWindow({ selected: null, shown: 'first' });
    service.connect();
    const [socket] = sockets;
    socket.open();
    const position = () => JSON.parse(socket.sent.at(-1)!).payload.window;
    expect(position()).toMatchObject({ shown: 'first' });
    const accept = fixture('bridge.session');
    accept.payload.binding = 'boot.scope';
    socket.receive(accept);
    const sent = socket.sent.length;
    service.setInboxWindow({ shown: 'first' });
    expect(socket.sent).toHaveLength(sent);
    service.setInboxWindow({ shown: null });
    expect(position()).toMatchObject({ selected: null, shown: null });
  } finally { service.disconnect(); stop(); }
});

it('keeps selection changes between the opening request and session acceptance', async () => {
  const { sockets, service } = harness();
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' },
    { headers: { 'X-Bridge-Binding': 'boot.scope' } }));
  const stop = startReadiness(vi.fn(), 'boot.scope');
  try {
    await vi.advanceTimersByTimeAsync(0);
    service.connect();
    const socket = sockets[0];
    socket.open();
    service.setInboxWindow({ selected: 'deep' });
    const accept = fixture('bridge.session');
    accept.payload.binding = 'boot.scope';
    socket.receive(accept);
    expect(JSON.parse(socket.sent.at(-1)!).payload.window.selected).toBe('deep');
  } finally { service.disconnect(); stop(); }
});

it('rejects late samples and retires the report subscription with its last reader', () => {
  const { service, sockets } = harness();
  service.connect();
  const socket = sockets[0];
  socket.open();
  const session = fixture('bridge.session');
  session.payload.binding = 'boot.scope';
  socket.receive(session);
  const receive = vi.fn();
  const stop = service.watchReport(receive);
  const second = service.watchReport(vi.fn());
  const watch = JSON.parse(socket.sent.at(-1)!);
  expect(watch.type).toBe('report.watch');
  expect(watch.payload.active).toBe(true);
  const give = (sequence: number, status: string) => socket.receive({ ...fixture('agent.state'),
    type: 'report.progress', correlation_id: watch.message_id, payload: { creator_account_id: session.payload.creator_account_id,
      sequence, sampled_at: new Date().toISOString(), status, value: null } });
  give(2, 'inactive');
  give(1, 'error');
  expect(receive).toHaveBeenCalledOnce();
  expect(receive.mock.calls[0][0].status).toBe('inactive');
  stop();
  expect(JSON.parse(socket.sent.at(-1)!).payload.active).toBe(true);
  second();
  expect(JSON.parse(socket.sent.at(-1)!).payload.active).toBe(false);
  give(3, 'error');
  expect(receive).toHaveBeenCalledOnce();
  service.disconnect();
});

it('rejects late samples and retires the model subscription with its last reader', () => {
  const { service, sockets } = harness();
  service.connect();
  const socket = sockets[0];
  socket.open();
  const session = fixture('bridge.session');
  session.payload.binding = 'boot.scope';
  socket.receive(session);
  const receive = vi.fn();
  const stop = service.watchModel(receive);
  const second = service.watchModel(vi.fn());
  const watch = JSON.parse(socket.sent.at(-1)!);
  expect(watch.type).toBe('model.watch');
  expect(watch.payload.active).toBe(true);
  const give = (sequence: number, status: string) => socket.receive({ ...fixture('agent.state'),
    type: 'model.progress', correlation_id: watch.message_id, payload: { creator_account_id: session.payload.creator_account_id,
      sequence, sampled_at: new Date().toISOString(), status, value: null } });
  give(2, 'denied');
  give(1, 'error');
  expect(receive).toHaveBeenCalledOnce();
  expect(receive.mock.calls[0][0].status).toBe('denied');
  stop();
  expect(JSON.parse(socket.sent.at(-1)!).payload.active).toBe(true);
  second();
  expect(JSON.parse(socket.sent.at(-1)!).payload.active).toBe(false);
  give(3, 'error');
  expect(receive).toHaveBeenCalledOnce();
  service.disconnect();
});

it('repairs pins once when a new companion head also reports a missing view', async () => {
  const { service, sockets, store } = harness(bridgeTransportStore);
  service.connect();
  const socket = sockets[0];
  socket.open();
  const session = fixture('bridge.session');
  session.payload.binding = 'boot.scope';
  socket.receive(session);
  socket.receive(fixture('state.snapshot'));
  const checkpoint = (revision: number, view_revision: number) => socket.receive({
    ...fixture('agent.state'), type: 'companion.state', payload: {
      creator_account_id: session.payload.creator_account_id, revision, view_revision, changed_at: new Date().toISOString(),
    },
  });
  checkpoint(4, 42);
  const revisions: number[] = [];
  const stop = createCommittedRead(async () => {
    revisions.push(store.getState().companion!.revision);
    return undefined;
  }, vi.fn()).subscribe();
  try {
    await Promise.resolve();
    checkpoint(12, 43);
    await Promise.resolve();
    expect(store.getState().readModelState).toBe('resyncing');
    expect(revisions).toEqual([4, 12]);
    store.markDisconnected(true);
    await Promise.resolve();
    expect(revisions).toEqual([4, 12]);
  } finally { stop(); service.disconnect(); store.reset(); }
});

it('keeps a confirmed pairing change on the live binding across the previous idle boundary', async () => {
  const { service, sockets, store } = harness();
  service.connect();
  const socket = sockets[0];
  socket.open();
  const session = fixture('bridge.session');
  session.payload.binding = 'boot.scope';
  socket.receive(session);
  const snapshot = fixture('state.snapshot');
  socket.receive(snapshot);
  const notice = { ...fixture('agent.state'), type: 'companion.state', payload: {
    creator_account_id: session.payload.creator_account_id, revision: 1, changed_at: new Date().toISOString(),
  } };
  socket.receive({ ...notice, payload: { ...notice.payload, view_revision: snapshot.payload.view_revision } });
  await vi.advanceTimersByTimeAsync(9500);
  socket.receive({ ...notice, payload: { ...notice.payload, revision: 2 } });
  await vi.advanceTimersByTimeAsync(500);
  expect(store.getState().session).not.toBeNull();
  expect(socket.closeCode).toBeUndefined();
  await vi.advanceTimersByTimeAsync(9500);
  expect(socket.closeCode).toBe(4000);
  service.disconnect();
});
