import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { getStatusPresentation } from '../src/layouts/AppAppBar';
import { recheck, startReadiness } from '../src/services/startupReadiness';
import { parseBridgeToBrainMessage } from '../src/protocol';
import {
  BridgeWebSocketService,
  type WebSocketLike,
} from '../src/services/websocketService';
import { createBridgeTransportStore } from '../src/store/transportStore';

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

function harness() {
  const sockets: MockSocket[] = [];
  const store = createBridgeTransportStore();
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
  vi.useFakeTimers();
  vi.setSystemTime(new Date('2026-07-19T10:04:01Z'));
});

afterEach(() => {
  vi.useRealTimers();
});

describe('Bridge WebSocket lifecycle', () => {
  it('negotiates, stores and fences catch-up freshness across reconnects', () => {
    const { service, sockets, store } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();
    expect(JSON.parse(socket.sent[0]).payload.capabilities).toContain('state.catchup_freshness');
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

    socket.receive(fixture('state.delta'));
    expect(store.getState().viewRevision).toBe(43);
    socket.receive(fixture('state.delta'));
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

  it('expires current presence to unknown locally at expires_at', () => {
    const { service, sockets, store } = harness();
    service.connect();
    const socket = sockets[0];
    socket.open();
    completeHandshake(socket);
    socket.receive(fixture('presence.state'));

    expect(store.getState().presence?.freshness).toBe('current');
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
  const checks = vi.fn(async () => Response.json({ inbox, analytics: 'ready' }));
  vi.stubGlobal('fetch', checks);
  const stop = startReadiness(vi.fn());
  const { service, sockets, store } = harness();
  service.connect();
  return { sockets, store, checks, setInbox(value: string) { inbox = value; },
    status: () => getStatusPresentation(store.getState()).label,
    dispose: () => { service.disconnect(); stop(); vi.unstubAllGlobals(); } };
}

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
    await vi.advanceTimersByTimeAsync(799);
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
      return Response.json({ inbox: 'ready', analytics: 'ready' });
    });
    x.sockets[0].drop();
    for (let second = 0; second < 16; second++) {
      await vi.advanceTimersByTimeAsync(1000);
      if (x.sockets.at(-1)!.readyState !== 3) x.sockets.at(-1)!.drop();
    }
    await vi.advanceTimersByTimeAsync(0);
    expect(checks.length).toBeGreaterThanOrEqual(17);
    const count = x.sockets.length;
    reachable = true;
    await vi.advanceTimersByTimeAsync(1000);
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
  socket.receive(snapshot);
}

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
    expect(x.status()).toBe('Up to date');
    await vi.advanceTimersByTimeAsync(1000);
    if (outcome === 'starts again') {
      await vi.advanceTimersByTimeAsync(9000);
      expect(x.sockets).toHaveLength(1);
      expect(x.status()).not.toBe('Status connection interrupted');
      expect(labels).not.toContain('Status connection interrupted');
    } else {
      expect(x.status()).toBe('Up to date');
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
          expect(x.status()).toBe('Up to date');
        }
        x.sockets[1].drop();
        expect(x.store.getState().session).toBeNull();
        await vi.advanceTimersByTimeAsync(1999);
        expect(x.status()).toBe('Up to date');
        await vi.advanceTimersByTimeAsync(1);
        expect(x.status()).toBe('Status connection interrupted');
        x.sockets.at(-1)!.drop();
        await vi.advanceTimersByTimeAsync(1000);
        expect(x.status()).toBe('Status connection interrupted');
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
