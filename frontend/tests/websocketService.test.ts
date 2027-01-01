import { connectionGrace } from '../src/utils/connectionGrace';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { getStatusPresentation } from '../src/layouts/AppAppBar';
import { acceptReadiness, readiness, readStoreData, recheck, resultVersion, startReadiness, verifyBinding } from '../src/services/startupReadiness';
import { parseBridgeToBrainMessage } from '../src/protocol';
import {
  BridgeWebSocketService,
  type WebSocketLike,
} from '../src/services/websocketService';
import { createCommittedRead } from '../src/hooks/useCommittedRead';
import { bridgeTransportStore, createBridgeTransportStore } from '../src/store/transportStore';
import { checkCloseCode } from './programFixture';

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
    checkCloseCode(code);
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

function stateOf(startup: object, marker = 'boot.scope') {
  const state = fixture('system.state');
  state.payload.startup = { binding: marker, inbox: 'ready', findings: 'ready', analytics: 'ready', ...startup };
  return state;
}

/** Send the session and, unless there is none, the state of the start, which opens the session when the inbox is open. */
function accept(socket: MockSocket, startup: object | null = {}, session: object = {}) {
  const frame = fixture('bridge.session');
  Object.assign(frame.payload, { binding: 'boot.scope' }, session);
  socket.receive(frame);
  if (startup) socket.receive(stateOf(startup, frame.payload.binding));
  return frame;
}

const checkpoint = (payload: object = {}) => ({ ...fixture('agent.state'), type: 'companion.state', payload: {
  creator_account_id: 'dev-creator-account', revision: 1, changed_at: new Date().toISOString(), ...payload } });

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
  const opening: [string, (socket: MockSocket) => void][] = [
    ['first state of the start', socket => accept(socket, null, { heartbeat_interval_seconds: 5 })],
    ['opening of the inbox', socket => socket.receive(stateOf({ inbox: 'starting' }))],
    ['list', socket => socket.receive(stateOf({}))],
    ['checkpoint', socket => socket.receive(fixture('state.snapshot'))],
    ['next checkpoint', socket => socket.receive(checkpoint({ view_revision: 42 }))],
  ];
  it.each(opening.map(([late]) => late))('waits for a late %s while the connection lives, and leaves a silent one', async late => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(null)));
    const { sockets, store, dispose } = readySocket();
    const [socket] = sockets;
    try {
      socket.open();
      for (const [next, receive] of opening) {
        receive(socket);
        if (next === late) break;
      }
      for (let seconds = 0; seconds < 60; seconds += 5) {
        await vi.advanceTimersByTimeAsync(5000);
        socket.receive(fixture('bridge.heartbeat'));
      }
      await vi.advanceTimersByTimeAsync(14_999);
      expect(socket.closeCode).toBeUndefined();
      const { conversations } = store.getState();
      await vi.advanceTimersByTimeAsync(1);
      expect(socket.closeCode).toBe(4000);
      expect(store.getState().conversations).toEqual(conversations);
      await vi.advanceTimersByTimeAsync(500);
      expect(sockets).toHaveLength(2);
      socket.receive(fixture('agent.state'));
      expect(store.getState().agent).toBeNull();
    } finally { dispose(); vi.unstubAllGlobals(); }
  });

  it('takes any frame for a sign of life', async () => {
    const { sockets, dispose } = readySocket();
    try {
      sockets[0].open();
      accept(sockets[0], {}, { heartbeat_interval_seconds: 5 });
      for (const frame of ['state.snapshot', 'agent.state', 'presence.state', 'system.state', 'agent.state']) {
        await vi.advanceTimersByTimeAsync(14_999);
        sockets[0].receive(fixture(frame));
      }
      expect(sockets[0].closeCode).toBeUndefined();
    } finally { dispose(); }
  });

  it.each(['upgrade', 'session', 'heartbeat interval'])('sets no limit without the %s', async missing => {
    const { sockets, dispose } = readySocket();
    try {
      if (missing !== 'upgrade') sockets[0].open();
      if (missing === 'heartbeat interval') accept(sockets[0]);
      await vi.advanceTimersByTimeAsync(60_000);
      expect(sockets[0].closeCode).toBeUndefined();
      expect(sockets).toHaveLength(1);
    } finally { dispose(); }
  });

  it('marks a lasting loss when the program hangs, and leaves the messages on the screen', async () => {
    const { sockets, store, status, dispose } = readySocket();
    try {
      establish(sockets[0], { heartbeat_interval_seconds: 5 });
      const { conversations } = store.getState();
      expect(conversations.length).toBeGreaterThan(0);
      await vi.advanceTimersByTimeAsync(14_999);
      expect(status()).toBe('Up to date');
      await vi.advanceTimersByTimeAsync(1);
      expect(status()).toBe('');
      // The next attempt gets no answer either.
      await vi.advanceTimersByTimeAsync(15_000);
      expect(sockets).toHaveLength(2);
      expect(status()).toMatch(/Updated |Some things couldn’t load/);
      expect(store.getState().conversations).toEqual(conversations);
    } finally { dispose(); }
  });

  it('rejects late search replies on replacement, cancellation and disconnect', () => {
    const { service, sockets } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();
    accept(socket);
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

  it('asks for a list when a change is missing', () => {
    const { service, sockets, store } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();
    accept(socket);
    const list = fixture('state.snapshot');
    socket.receive(list);
    const change = fixture('state.delta');
    change.payload.view_revision = list.payload.view_revision + 2;
    socket.receive(change);
    expect(store.getState().viewRevision).toBe(list.payload.view_revision);
    expect(JSON.parse(socket.sent.at(-1)!)).toMatchObject({ type: 'state.resync', payload: { reason: 'revision_gap' } });
    socket.receive({ ...list, payload: { ...list.payload, view_revision: change.payload.view_revision } });
    expect(store.getState()).toMatchObject({ readModelState: 'realtime', viewRevision: change.payload.view_revision });
    expect(socket.closeCode).toBeUndefined();
    service.disconnect();
  });

  it('repairs a dropped final data frame against the applied revision', () => {
    const { service, sockets } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();
    accept(socket);
    socket.receive(fixture('state.snapshot'));
    const head = (view_revision: number) => socket.receive(checkpoint({ revision: 5, view_revision }));
    head(42);
    expect(socket.sent).toHaveLength(1);
    head(43);
    expect(JSON.parse(socket.sent.at(-1)!).type).toBe('state.resync');
    service.disconnect();
  });

  it('takes a pairing change that names no list, and asks for none', () => {
    const { service, sockets, store } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();
    accept(socket);
    socket.receive(fixture('state.snapshot'));
    socket.receive(checkpoint({ revision: 2 }));
    expect(store.getState()).toMatchObject({ companion: { revision: 2 }, readModelState: 'realtime' });
    expect(socket.sent).toHaveLength(1);
    expect(socket.closeCode).toBeUndefined();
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
    const ended = vi.fn();
    const first = startReadiness(ended, 'old.scope');
    acceptReadiness({ binding: 'old.scope', inbox: 'ready', findings: 'ready', analytics: 'ready' });
    let release!: (response: Response) => void;
    const pending = readStoreData('analytics', () => new Promise(resolve => { release = resolve; }), '/api/v1/analytics', {});
    first();
    const second = startReadiness(ended, 'new.scope');
    const { service, sockets, store } = harness();
    try {
      release(Response.json({}));
      await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
      await vi.advanceTimersByTimeAsync(0);
      service.connect();
      sockets[0].open();
      expect(JSON.parse(sockets[0].sent[0]).payload.capabilities).toContain('bridge.lifetime');
      accept(sockets[0], {}, { binding: 'old.scope' });
      expect(store.getState().protocolError?.code).toBe('unauthorized');
      expect(store.getState().session).toBeNull();
    } finally { service.disconnect(); second(); }
  });

  it('follows a refused analytics session', async () => {
    const ended = vi.fn();
    const stop = startReadiness(ended, 'boot.scope');
    acceptReadiness({ binding: 'boot.scope', inbox: 'ready', findings: 'ready', analytics: 'ready' });
    try {
      const refused = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => new Response(null, { status: 401 }));
      await readStoreData('analytics', refused, '/api/v1/analytics', {}).catch(() => undefined);
      expect(new Headers(refused.mock.calls[0][1]?.headers).get('X-Bridge-Binding')).toBe('boot.scope');
      expect(ended).toHaveBeenCalledOnce();
    } finally { stop(); }
  });
  it('negotiates, stores and fences catch-up freshness across reconnects', () => {
    const { service, sockets, store } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();
    expect(JSON.parse(socket.sent[0]).payload.capabilities).toContain('state.catchup_freshness');
    expect(JSON.parse(socket.sent[0]).payload.capabilities).toContain('state.catchup_freshness.v2');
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
    const partial = { ...freshness, reason: 'chats_unreadable', unreadable_chats: 2, proven_until: freshness.last_closed_at };
    delta.payload.changes = [{ type: 'catchup_freshness.replace', catchup_freshness: partial }];
    socket.receive(delta);
    expect(store.getState().catchupFreshness).toEqual(partial);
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

  it('owns the socket before telling the page it is connecting', () => {
    const { service, sockets, store } = harness();
    const stop = store.subscribe(() => {
      stop();
      service.connect();
    });
    service.connect();
    expect(sockets).toHaveLength(1);
    service.disconnect();
  });

  it.each(['waiting', 'opening'])('keeps one connection when asked to connect while a retry is %s', phase => {
    const { service, sockets } = harness();
    service.connect();
    sockets[0].open();
    completeHandshake(sockets[0]);
    sockets[0].drop();
    if (phase === 'opening') {
      vi.advanceTimersToNextTimer();
      expect(sockets).toHaveLength(2);
    }
    service.connect();
    expect(sockets).toHaveLength(2);
    vi.advanceTimersByTime(60_000);
    expect(sockets).toHaveLength(2);
    sockets[1].open();
    expect(sockets[1].sent).toHaveLength(1);
    service.disconnect();
    expect(sockets[1].closeCode).toBe(1000);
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

    expect(socket.closeCode).toBe(4002);
    vi.runAllTimers();
    expect(sockets).toHaveLength(1);
    expect(store.getState().protocolError?.fatal).toBe(true);
  });
});

function readySocket() {
  const stop = startReadiness(vi.fn(), 'boot.scope');
  const { service, sockets, store } = harness(createBridgeTransportStore(connectionGrace));
  service.connect();
  return { sockets, store, status: () => getStatusPresentation(store.getState()).label,
    dispose: () => { service.disconnect(); connectionGrace.dispose(); stop(); } };
}

it.each(['inbox', 'analytics'])('takes each state from the connection, including %s regression and recovery', async store => {
  const checks = vi.fn();
  vi.stubGlobal('fetch', checks);
  const { sockets, dispose } = readySocket();
  try {
    sockets[0].open();
    accept(sockets[0]);
    const push = (value: string, marker?: string) => sockets[0].receive(stateOf({ [store]: value }, marker));
    expect(readiness()?.analytics).toBe('ready');
    push('unavailable', 'former.scope');
    expect(readiness()?.[store]).toBe('ready');
    push('starting');
    expect(readiness()?.[store]).toBe('starting');
    push('ready');
    await vi.advanceTimersByTimeAsync(2300);
    expect(readiness()?.[store]).toBe('ready');
    expect(sockets).toHaveLength(1);
    expect(checks).not.toHaveBeenCalled();
  } finally { dispose(); vi.unstubAllGlobals(); }
});

it('opens the session once, whenever the inbox opens, and no reader asks before that', async () => {
  const { sockets, store, dispose } = readySocket();
  const [socket] = sockets;
  const sessions = new Set<unknown>();
  const off = store.subscribe(() => { if (store.getState().session) sessions.add(store.getState().session); });
  try {
    socket.open();
    accept(socket, { inbox: 'starting', findings: 'starting', analytics: undefined });
    for (let seconds = 0; seconds < 60; seconds += 5) {
      await vi.advanceTimersByTimeAsync(5000);
      socket.receive(stateOf({ inbox: 'starting' }));
    }
    expect(socket.sent).toHaveLength(1);
    expect([...sessions]).toEqual([]);
    socket.receive(stateOf({}));
    socket.receive(fixture('state.snapshot'));
    expect(store.getState().readModelState).toBe('realtime');
    // A store that closes again keeps the session, and its next opening is not another one.
    socket.receive(stateOf({ inbox: 'starting' }));
    socket.receive(stateOf({}));
    expect(sessions.size).toBe(1);
    expect(socket.sent).toHaveLength(1);
  } finally { off(); dispose(); }
});

it.each([0, 1])('keeps the analysis as it was across a drop with %i removals until the program can tell', async removed => {
  const { sockets, dispose } = readySocket();
  try {
    sockets[0].open();
    // The first state comes from memory, which can't tell the analysis.
    accept(sockets[0], { analytics: undefined, removals: 0 });
    expect(readiness()?.analytics).toBe('checking');
    sockets[0].receive(stateOf({ removals: 0 }));
    expect(readiness()?.analytics).toBe('ready');
    const metrics = resultVersion('metrics');
    sockets[0].drop();
    await vi.advanceTimersByTimeAsync(100);
    expect(readiness()?.analytics).toBe('ready');
    sockets[1].open();
    accept(sockets[1], { analytics: undefined, removals: removed });
    // Without a removal, the Summary stays on the page until the connection brings its state.
    expect(readiness()?.analytics).toBe(removed ? 'starting' : 'ready');
    expect(resultVersion('metrics')).toBe(metrics + removed);
  } finally { dispose(); }
});

it('tries again more slowly while connections break off, and at once after one that lasted', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(null)));
  const { sockets, dispose } = readySocket();
  try {
    const delays: number[] = [];
    for (let attempt = 0; attempt < 9; attempt++) {
      establish(sockets.at(-1)!);
      for (let seconds = 0; attempt === 8 && seconds < 15; seconds += 5) {
        await vi.advanceTimersByTimeAsync(5000);
        sockets.at(-1)!.receive(checkpoint({ view_revision: 42 }));
      }
      const dropped = Date.now();
      const count = sockets.length;
      sockets.at(-1)!.drop();
      while (sockets.length === count) await vi.advanceTimersByTimeAsync(1);
      delays.push(Date.now() - dropped);
    }
    expect(delays).toEqual([100, 200, 400, 800, 1600, 2000, 2000, 2000, 100]);
  } finally { dispose(); vi.unstubAllGlobals(); }
});

function establish(socket: MockSocket, session?: object) {
  socket.open();
  accept(socket, {}, session);
  const snapshot = fixture('state.snapshot');
  snapshot.payload.catchup_freshness = { status: 'current', reason: null, gap_epoch: 1, uncertain_since: null,
    check_id: null, last_closed_at: '2026-07-19T10:00:00Z', observing_since: '2026-07-19T10:00:00Z', evaluated_at: '2026-07-19T10:00:00Z' };
  snapshot.payload.live_freshness.expires_at = new Date(Date.now() + 60000).toISOString();
  socket.receive(snapshot);
  socket.receive(fixture('agent.state'));
}

it.each<[string, (socket: MockSocket) => void]>([
  ['text that is no JSON', socket => { establish(socket); socket.onmessage?.({ data: '{' }); }],
  ['an unknown frame', socket => { establish(socket); socket.receive({ type: 'unknown' }); }],
  ['a second session', socket => { establish(socket); accept(socket, null); }],
  ['a state before the session', socket => { socket.open(); socket.receive(stateOf({})); }],
])('recovers over a new connection from %s', async (_frame, receive) => {
  const { sockets, store, dispose } = readySocket();
  try {
    receive(sockets[0]);
    expect(sockets[0].closeCode).toBe(4002);
    await vi.advanceTimersByTimeAsync(1000);
    expect(sockets).toHaveLength(2);
    establish(sockets[1]);
    expect(store.getState()).toMatchObject({ connection: 'connected', readModelState: 'realtime' });
  } finally { dispose(); }
});

it('has a status during a first start only after a connection was lost', async () => {
  const { sockets, status, dispose } = readySocket();
  try {
    expect(status()).toBe('');
    sockets[0].open();
    expect(status()).toBe('');
    accept(sockets[0], { inbox: 'starting' });
    expect(status()).toBe('');
    sockets[0].drop();
    expect(status()).toBe('');
    await vi.advanceTimersByTimeAsync(1000);
    expect(status()).toBe('');
    sockets[1].open();
    accept(sockets[1], { inbox: 'unavailable' });
    expect(status()).toBe('');
    sockets[1].receive(stateOf({}));
    sockets[1].receive(fixture('state.snapshot'));
    expect(status()).toBe('Catching up');
  } finally { dispose(); }
});

it.each(['method', 'callback'])('drops protected data immediately on lock during reconnect by %s', async mode => {
  const x = readySocket();
  try {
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
    establish(x.sockets[0]);
    vi.stubGlobal('fetch', vi.fn(async () => new Response(null)));
    for (let seconds = 0; seconds < 60; seconds += 5) {
      expect(x.status()).toBe('Up to date');
      x.sockets[0].receive(checkpoint({ view_revision: 42 }));
      await vi.advanceTimersByTimeAsync(5000);
    }
    await vi.advanceTimersByTimeAsync(1);
    expect(x.status()).toBe('Catching up');
    vi.unstubAllGlobals();
  } finally { x.dispose(); }
});

it.each(['recovers', 'stays offline', 'loses a second session before its snapshot', 'starts again', 'starts during reconnect'])('holds established status across a drop that %s', async outcome => {
  const x = readySocket();
  try {
    establish(x.sockets[0]);
    expect(x.status()).toBe('Up to date');
    const labels: string[] = [];
    const off = x.store.subscribe(() => labels.push(x.status()));
    x.sockets[0].drop();
    expect(x.store.getState().session).not.toBeNull();
    expect(x.status()).toBe('');
    await vi.advanceTimersByTimeAsync(1000);
    if (outcome === 'starts again') {
      x.sockets[1].open();
      accept(x.sockets[1], { inbox: 'starting' });
      await vi.advanceTimersByTimeAsync(9000);
      expect(x.sockets).toHaveLength(2);
      expect(x.status()).not.toBe('Status connection interrupted');
      expect(labels).not.toContain('Status connection interrupted');
    } else {
      expect(x.status()).toBe('');
      expect(x.sockets).toHaveLength(2);
      if (outcome === 'starts during reconnect') {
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
          accept(x.sockets[1]);
          expect(x.status()).toBe('Catching up');
        }
        x.sockets[1].drop();
        expect(x.store.getState().session).not.toBeNull();
        await vi.advanceTimersByTimeAsync(1999);
        expect(x.store.getState().reconnectGrace).toBe(true);
        expect(x.status()).toBe('');
        await vi.advanceTimersByTimeAsync(1);
        expect(x.status()).toMatch(/Updated |Some things couldn’t load/);
        expect(x.store.getState().reconnectGrace).toBeUndefined();
        x.sockets.at(-1)!.drop();
        await vi.advanceTimersByTimeAsync(1000);
        expect(x.status()).toMatch(/Updated |Some things couldn’t load/);
        expect(x.store.getState().reconnectGrace).toBeUndefined();
      }
    }
    off();
  } finally { x.dispose(); }
});

it('dropped same-revision rebind snapshot gets repaired while checkpoints arrive',async()=>{
  const {service,sockets,store}=harness();
  const baseline=fixture('state.snapshot');
  const { view_revision } = baseline.payload;
  service.connect();
  sockets[0].open();
  accept(sockets[0], {}, { connection_id: '10000000-0000-4000-8000-000000000001' });
  sockets[0].receive(baseline);
  sockets[0].receive(checkpoint({ view_revision }));
  sockets[0].drop();
  await vi.advanceTimersByTimeAsync(500);
  sockets[1].open();
  accept(sockets[1], {}, { connection_id: '10000000-0000-4000-8000-000000000002' });
  for(let n=0;n<4;n++){
    sockets[1].receive(checkpoint({ view_revision }));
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
  accept(socket);
  socket.receive(fixture('state.snapshot'));
  const conflicting=fixture('agent.state');
  conflicting.payload.creator_account_id='other-fixture';
  socket.receive(conflicting);
  expect(socket.closeCode).toBe(4008);
  expect(store.getState().conversations).toEqual([]);
  expect(store.getState().viewRevision).toBeNull();
  service.disconnect();
});

it('empties the page when the program stops', () => {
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

it('repairs a missed window replacement at the requested place without replaying search', async () => {
  const { sockets, service, store } = harness();
  const check = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(null));
  const stop = startReadiness(vi.fn(), 'boot.scope');
  try {
    service.setInboxWindow({ selected: 'outside', start: 'ff01' });
    service.connect();
    const socket = sockets[0];
    socket.open();
    const expected = { selected: 'outside', start: 'ff01' };
    const hello = JSON.parse(socket.sent[0]);
    expect(hello.payload.capabilities).toContain('inbox.window');
    expect(hello.payload.capabilities).toContain('text_analysis.heads');
    expect(hello.payload.window).toEqual(expected);
    accept(socket);
    const data = fixture('state.snapshot');
    // The page's first chat moved up, so its first row has another rank.
    data.payload.window = { total: 1000, unread: 92, next: 'ff09', previous: '00', selected: null,
      generation: 'first', revision: 42, start: 'ff01', rank: 'ff02' };
    socket.receive(data);
    expect(store.getState().window?.total).toBe(1000);
    socket.receive({ ...fixture('agent.state'), type: 'companion.state', payload: {
      creator_account_id: 'dev-creator-account', revision: 7,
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
  const stop = startReadiness(vi.fn(), 'boot.scope');
  try {
    service.setInboxWindow({ selected: null, shown: 'first' });
    service.connect();
    const [socket] = sockets;
    socket.open();
    const position = () => JSON.parse(socket.sent.at(-1)!).payload.window;
    expect(position()).toMatchObject({ shown: 'first' });
    accept(socket);
    const sent = socket.sent.length;
    service.setInboxWindow({ shown: 'first' });
    expect(socket.sent).toHaveLength(sent);
    service.setInboxWindow({ shown: null });
    expect(position()).toMatchObject({ selected: null, shown: null });
  } finally { service.disconnect(); stop(); }
});

it('keeps selection changes between the opening request and session acceptance', async () => {
  const { sockets, service } = harness();
  const stop = startReadiness(vi.fn(), 'boot.scope');
  try {
    service.connect();
    const socket = sockets[0];
    socket.open();
    service.setInboxWindow({ selected: 'deep' });
    accept(socket);
    expect(JSON.parse(socket.sent.at(-1)!).payload.window.selected).toBe('deep');
  } finally { service.disconnect(); stop(); }
});

it('rejects late samples and retires the report subscription with its last reader', () => {
  const { service, sockets } = harness();
  service.connect();
  const socket = sockets[0];
  socket.open();
  const session = accept(socket);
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
  const session = accept(socket);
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
  const session = accept(socket);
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
