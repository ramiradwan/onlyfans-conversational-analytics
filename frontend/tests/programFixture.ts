import { vi } from 'vitest';

import agentFrame from '../../shared/fixtures/protocol/v2/agent.state.json';
import snapshotFrame from '../../shared/fixtures/protocol/v2/state.snapshot.json';
import { acceptReadiness, startReadiness } from '../src/services/startupReadiness';

export type Stores = { inbox: string; findings: string; analytics?: string; retrying?: true; removals?: number; removed_since?: number; removed?: Record<string, number>; steps?: Record<string, string> };

/** The requests that a page repeats at every checkpoint, each with the reason. */
export const checkpointReads: Record<string, string> = {
  'HEAD /api/v1/startup/readiness': 'Only a request carries the browser’s cookie, which can belong to another session by now.',
};

/** A browser accepts only these codes from a page. It throws on any other one and leaves the connection open. */
export function checkCloseCode(code = 1000) {
  if (code !== 1000 && (code < 3000 || code > 4999)) throw new DOMException(`The close code ${code} is not allowed.`, 'InvalidAccessError');
}

/** Start a session as a connection would have left it, for a component that is tested without one. */
export function startWith(stores: Partial<Parameters<typeof acceptReadiness>[0]> = {}) {
  const stop = startReadiness(vi.fn(), 'scope');
  const push = (changes: typeof stores = {}) =>
    acceptReadiness({ binding: 'scope', inbox: 'ready', findings: 'ready', analytics: 'ready', ...changes });
  push(stores);
  return Object.assign(stop, { push });
}

class ProgramSocket {
  readyState = 0;
  listed = false;
  removals?: number;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: ((event: { code?: number }) => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  send = vi.fn<(text: string) => void>();
  close = vi.fn((code?: number) => { checkCloseCode(code); this.readyState = 3; });
}

/**
 * The program at the other end of the page's connection. As the real one, it says the state of the start at once and on
 * every change, sends the list once the inbox is open, and repeats what holds every five seconds. A later opening and a
 * removal bring a new list after the state. Names in `removed` are complete unless `removed_since` says otherwise.
 */
export function programFixture(account: string, binding: string, stores: Stores) {
  const sockets: ProgramSocket[] = [];
  const opened: number[] = [];
  let sequence = 0;
  const program = {
    sockets, opened, stores,
    conversations: [] as typeof snapshotFrame.payload.conversations,
    /** What the list says besides the conversations. */
    listing: {} as Partial<typeof snapshotFrame.payload>,
    /** Whether the program can be reached, and whether it answers an attempt without `answer()`. */
    running: true, answers: true,
    /** How many seconds the sign-in lasts from now, if the program says so. */
    remaining: undefined as number | undefined,
    /** Whether the extension is connected, which the program then says after its first answers. */
    extension: false,
    publications: undefined as { metrics: string; findings: string } | undefined,
    /** The markers of what the page reads of the settings and of text analysis, which the program knows once the inbox is open. */
    storage: { history: 'fixture', vault: null, text_analysis: 'fixture' } as { history: string; vault: string | null; text_analysis?: string },
    socket: () => sockets.at(-1)!,
    receive(type: string, payload: object, correlation_id?: string) {
      program.socket().onmessage?.({ data: JSON.stringify({ type, message_id: crypto.randomUUID(), correlation_id, protocol_version: '2', payload }) });
    },
    /** Push a sample to a page that watches this stream. */
    progress(stream: 'model' | 'report', value: object) {
      const watch = program.sent().findLast(({ type }) => type === `${stream}.watch`);
      if (watch?.payload.active) program.receive(`${stream}.progress`, { creator_account_id: account, sequence: ++sequence,
        sampled_at: new Date().toISOString(), status: 'current', value }, watch.message_id);
    },
    state() {
      program.receive('system.state', { creator_account_id: account, processing_mode: 'realtime', readiness: 'ready',
        updated_at: new Date().toISOString(), detail: null, startup: { binding, ...program.stores, ...program.removals() },
        ...(program.stores.inbox === 'ready' && { storage: program.storage }),
        ...(program.socket().listed && program.publications && { publications: program.publications }) });
    },
    checkpoint() {
      program.receive('companion.state', { creator_account_id: account, revision: 1, changed_at: new Date().toISOString(),
        view_revision: program.listing.view_revision ?? snapshotFrame.payload.view_revision });
    },
    sent: () => (sockets.at(-1)?.send.mock.calls ?? []).map(([text]) => JSON.parse(text)),
    answer() {
      const socket = program.socket();
      socket.readyState = 1;
      socket.onopen?.();
      program.receive('bridge.session', { binding, creator_account_id: account, connection_id: crypto.randomUUID(),
        bridge_session_id: program.sent()[0].payload.bridge_session_id, negotiated_protocol_version: '2', server_version: 'example',
        ...(program.remaining !== undefined && { session_remaining_seconds: program.remaining }) });
      program.push();
      if (program.extension) program.receive('agent.state', { ...agentFrame.payload, creator_account_id: account });
    },
    removals() {
      const { removals, removed, removed_since = removed ? 0 : removals } = program.stores;
      return { removals, removed_since, removed };
    },
    list() {
      program.receive('state.snapshot', { ...snapshotFrame.payload, creator_account_id: account, conversations: program.conversations,
        ...program.removals(), ...program.listing });
      Object.assign(program.socket(), { listed: true, removals: program.stores.removals });
    },
    /** Change the state of the stores and say so, with the list when the inbox opens. */
    push(changes: Partial<Stores> = {}) {
      const opens = program.stores.inbox !== 'ready';
      Object.assign(program.stores, changes);
      const socket = sockets.at(-1);
      if (socket?.readyState !== 1) return;
      const first = !socket.listed;
      if (program.stores.inbox !== 'ready') return program.state();
      program.state();
      if (first || opens || socket.removals !== program.stores.removals) program.list();
      if (first && program.publications) program.state();
    },
    drop(code?: number) {
      const socket = program.socket();
      socket.readyState = 3;
      socket.onerror?.();
      socket.onclose?.({ code });
    },
  };
  const beat = setInterval(() => {
    const socket = sockets.at(-1);
    if (socket?.readyState !== 1) return;
    if (socket.listed) program.checkpoint();
    program.state();
  }, 5000);
  return Object.assign(program, {
    stop: () => clearInterval(beat),
    WebSocket: class extends ProgramSocket {
      constructor() {
        super();
        opened.push(Date.now());
        sockets.push(this);
        setTimeout(() => {
          if (program.socket() !== this || this.readyState) return;
          if (!program.running) program.drop();
          else if (program.answers) program.answer();
        });
      }
    },
  });
}
