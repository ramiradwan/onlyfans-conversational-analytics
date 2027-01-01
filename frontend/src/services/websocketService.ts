import { onResultsRemoved, acceptList, acceptReadiness, connectionLost, currentBinding, readiness, verifyBinding } from './startupReadiness';
import {
  parseBrainToBridgeMessage,
  parseBridgeToBrainMessage,
  type BrainToBridgeMessage,
  type BridgeHeartbeatMessage,
  type BridgeSessionMessage,
  type BridgeSessionPayload,
  type CompanionStatePayload,
  type BridgeToBrainMessage, type InboxPosition, type InboxResult, type ReportSample,
  type PresenceStateMessage,
  type ProtocolVersion,
  type ProtocolErrorMessage,
  type StateDeltaMessage,
} from '../protocol';
import {
  bridgeTransportStore,
  type BridgeTransportStore,
} from '../store/transportStore';
import { nextConnection } from '../utils/connectionGrace';


const OPEN = 1;
const POLICY_REFUSED = 1008;
// The program closes a connection with this code only when it stops.
const PROGRAM_STOPS = 1012;
const DEFAULT_URL = 'ws://bridge.localhost:17871/ws/bridge';

interface MessageEventLike {
  data: unknown;
}

export interface WebSocketLike {
  readyState: number;
  onopen: (() => void) | null;
  onmessage: ((event: MessageEventLike) => void) | null;
  onerror: (() => void) | null;
  onclose: ((event?: { code: number }) => void) | null;
  send(data: string): void;
  close(code?: number, reason?: string): void;
}

interface Scheduler {
  setTimeout(handler: () => void, delay: number): ReturnType<typeof setTimeout>;
  clearTimeout(handle: ReturnType<typeof setTimeout>): void;
}

export interface BridgeWebSocketOptions {
  url?: string;
  creatorAccountId?: string;
  authTicket?: string;
  bridgeSessionId?: string;
  clientVersion?: string;
  webSocketFactory?: (url: string) => WebSocketLike;
  store?: BridgeTransportStore;
  scheduler?: Scheduler;
  random?: () => number;
  idFactory?: () => string;
  now?: () => number;
  reconnectBaseMs?: number;
  reconnectMaxMs?: number;
  protocolVersion?: ProtocolVersion;
}

const defaultScheduler: Scheduler = {
  setTimeout: (handler, delay) => setTimeout(handler, delay),
  clearTimeout: (handle) => clearTimeout(handle),
};

function defaultIdFactory(): string {
  return crypto.randomUUID();
}

function normalizeUrl(url: string): string {
  return url
    .replace(/\/api\/ws\/frontend\/[^/]+$/, '/ws/bridge')
    .replace(/\/api\/ws\/bridge$/, '/ws/bridge');
}

export class BridgeWebSocketService {
  private socket: WebSocketLike | null = null;
  // The session of this connection, and when it came. The store gets it when the inbox is open. Until then the
  // connection only brings the state of the start.
  private session: BridgeSessionPayload | null = null;
  private heardAt = 0;
  private opening = false;
  private get open() { return this.opening ? null : this.session; }
  /** Any frame shows that the connection lives. After three heartbeats without one the page tries a new connection. */
  private heard(socket: WebSocketLike) {
    const interval = this.session?.heartbeat_interval_seconds;
    if (this.socket !== socket || !interval) return;
    this.clearReconnectTimer();
    this.reconnectTimer = this.scheduler.setTimeout(() => {
      this.handleClose(socket);
      socket.close(4000, 'Silent');
    }, 3000 * interval);
  }

  // Ends the silence of the open connection, or the wait for the next one.
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private presenceTimer: ReturnType<typeof setTimeout> | null = null;
  private url: string;
  private creatorAccountId: string;
  private authTicket: string;
  private readonly bridgeSessionId: string;
  private readonly clientVersion: string;
  private readonly webSocketFactory: (url: string) => WebSocketLike;
  private readonly store: BridgeTransportStore;
  private readonly scheduler: Scheduler;
  private readonly random: () => number;
  private readonly idFactory: () => string;
  private readonly now: () => number;
  private readonly reconnectBaseMs: number;
  private readonly reconnectMaxMs: number;
  private readonly protocolVersion: ProtocolVersion;
  private reconnectAttempt = 0;
  private lastClose = 0;
  private manuallyStopped = true;
  private reconnectAllowed = true;

  constructor(options: BridgeWebSocketOptions = {}) {
    this.url = normalizeUrl(options.url ?? DEFAULT_URL);
    this.creatorAccountId = options.creatorAccountId ?? '';
    this.authTicket = options.authTicket ?? '';
    this.bridgeSessionId = options.bridgeSessionId ?? (options.idFactory ?? defaultIdFactory)();
    this.clientVersion = options.clientVersion ?? '0.7.1';
    this.webSocketFactory =
      options.webSocketFactory ?? ((url) => new WebSocket(url) as unknown as WebSocketLike);
    this.store = options.store ?? bridgeTransportStore;
    this.scheduler = options.scheduler ?? defaultScheduler;
    this.random = options.random ?? (() => Math.random());
    this.idFactory = options.idFactory ?? defaultIdFactory;
    this.now = options.now ?? Date.now;
    this.reconnectBaseMs = options.reconnectBaseMs ?? 100;
    this.reconnectMaxMs = options.reconnectMaxMs ?? 2000;
    this.protocolVersion = options.protocolVersion ?? '2';
  }

  connect(
    url = this.url,
    creatorAccountId = this.creatorAccountId,
    authTicket = this.authTicket,
  ): void {
    if (!creatorAccountId || !authTicket) {
      throw new Error('Bridge connection requires an account-bound authentication ticket');
    }
    const normalizedUrl = normalizeUrl(url);
    const bindingChanged =
      creatorAccountId !== this.creatorAccountId || authTicket !== this.authTicket;
    if (bindingChanged) {
      this.disconnect();
      if (this.creatorAccountId) this.position = { selected: null, start: '00' };
    }
    this.url = normalizedUrl;
    this.creatorAccountId = creatorAccountId;
    this.authTicket = authTicket;
    this.manuallyStopped = false;
    this.reconnectAllowed = true;
    // A retry owns its socket from creation, even while the page still says it is reconnecting.
    if (this.socket) return;
    this.openSocket();
    this.store.bindAccount(creatorAccountId);
  }

  disconnect(): void {
    this.manuallyStopped = true;
    this.reconnectAllowed = false;
    this.reconnectAttempt = 0;
    this.clearReconnectTimer();
    this.clearPresenceTimer();
    const socket = this.socket;
    this.socket = this.session = null;
    this.opening = false;
    this.pending = undefined;
    if (socket) socket.close(1000, 'Bridge stopped');
    this.store.markDisconnected();
  }

  private streams = { report: this.stream(), model: this.stream() };
  private stream(): { readers: Set<(sample: ReportSample) => void>; watch?: string; sample?: ReportSample } {
    return { readers: new Set() };
  }
  watchReport(receive: (sample: ReportSample) => void) {
    const stop = onResultsRemoved('findings', () => {
      this.streams.report.watch = this.streams.report.sample = undefined;
    });
    const close = this.subscribeProgress('report', receive);
    return () => { stop(); close(); };
  }
  refreshReport() { if (this.streams.report.readers.size) this.syncProgress('report'); }
  refreshModel() { if (this.streams.model.readers.size) this.syncProgress('model'); }
  watchModel(receive: (sample: ReportSample) => void) { return this.subscribeProgress('model', receive); }
  private subscribeProgress(key: 'report' | 'model', receive: (sample: ReportSample) => void) {
    const stream = this.streams[key];
    stream.readers.add(receive);
    if (stream.readers.size === 1) this.syncProgress(key);
    else if (stream.sample) receive(stream.sample);
    return () => {
      if (stream.readers.delete(receive) && !stream.readers.size) this.syncProgress(key);
    };
  }
  private syncProgress(key: 'report' | 'model') {
    const stream = this.streams[key];
    stream.watch = stream.sample = undefined;
    const session = this.open;
    if (key === 'report' && readiness()?.findings === 'starting') return;
    if (!session?.binding || this.socket?.readyState !== OPEN) return;
    const { connection_id, bridge_session_id, creator_account_id } = session;
    const id = defaultIdFactory();
    const active = stream.readers.size > 0;
    if (active) stream.watch = id;
    this.socket.send(JSON.stringify(parseBridgeToBrainMessage({ type: key + '.watch', protocol_version: '2', message_id: id,
      payload: { connection_id, bridge_session_id, creator_account_id, active } })));
  }

  private pending?: { id: string; frame: string; receive: (result: InboxResult) => void };
  search(query: string | null, unread: boolean, after: string | null, receive?: (result: InboxResult) => void) {
    this.pending = undefined;
    const session = this.open;
    if (!session?.binding || this.socket?.readyState !== OPEN) return;
    const { connection_id, bridge_session_id, creator_account_id } = session;
    const id = defaultIdFactory();
    const frame = JSON.stringify(parseBridgeToBrainMessage({ type: 'inbox.search', protocol_version: '2', message_id: id,
      payload: { connection_id, bridge_session_id, creator_account_id, query, unread, after } }));
    if (receive) this.pending = { id, frame, receive };
    this.socket.send(frame);
  }

  private openingPosition?: InboxPosition;
  private position: InboxPosition = { selected: null, start: '00' };

  setInboxWindow(change: Partial<InboxPosition>) {
    const next = { ...this.position, ...change };
    if (this.position.start === next.start && this.position.selected === next.selected && this.position.shown === next.shown) return;
    this.position = next;
    if (currentBinding()) this.requestResync('window');
  }

  requestResync(reason: 'revision_gap' | 'invalid_delta' | 'reconnect' | 'manual' | 'window', checkpoint?: CompanionStatePayload): boolean {
    const session = this.open;
    if (!session || !this.socket || this.socket.readyState !== OPEN) return false;
    const message: BridgeToBrainMessage = {
      type: 'state.resync',
      protocol_version: session.negotiated_protocol_version,
      message_id: this.idFactory(),
      payload: {
        connection_id: session.connection_id,
        bridge_session_id: session.bridge_session_id,
        creator_account_id: session.creator_account_id,
        ...(currentBinding() && { window: this.position }),
        last_applied_view_revision: this.store.getState().viewRevision ?? 0,
        reason,
      },
    };
    const validated = parseBridgeToBrainMessage(message);
    if (reason !== 'window') this.store.beginResync(checkpoint);
    this.socket.send(JSON.stringify(validated));
    return true;
  }

  private openSocket(): void {
    this.clearReconnectTimer();
    const socket = this.webSocketFactory(this.url);
    this.socket = socket;
    socket.onopen = () => {
      if (this.socket !== socket) return;
      this.openingPosition = this.position;
      const hello: BridgeToBrainMessage = {
        type: 'bridge.hello',
        protocol_version: this.protocolVersion,
        message_id: this.idFactory(),
        payload: {
          auth_ticket: this.authTicket,
          bridge_session_id: this.bridgeSessionId,
          requested_creator_account_id: this.creatorAccountId,
          capabilities: ['state.snapshot', 'state.delta', 'presence.state', 'message.page', 'state.catchup_freshness', 'state.catchup_freshness.v2', 'companion.checkpoint', 'bridge.heartbeat',
            ...(currentBinding() ? ['bridge.lifetime' as const, 'session.remaining' as const, 'startup.ready' as const, 'inbox.search' as const, 'inbox.window' as const, 'analytics.heads' as const, 'report.progress' as const, 'model.progress' as const, 'storage.heads' as const, 'text_analysis.heads' as const] : [])],
          ...(currentBinding() && { window: this.position }),
          client_version: this.clientVersion,
          last_view_revision: this.store.getState().viewRevision,
        },
      };
      socket.send(JSON.stringify(parseBridgeToBrainMessage(hello)));
    };
    socket.onmessage = (event) => { this.handleRawMessage(socket, event.data); this.heard(socket); };
    socket.onerror = () => {
      // Browsers report a refused upgrade as an opaque error followed by close.
      if (this.socket === socket && !readiness()) this.store.setConnection('error');
    };
    socket.onclose = event => this.handleClose(socket, event?.code);
  }

  private handleRawMessage(socket: WebSocketLike, data: unknown): void {
    if (socket !== this.socket) return;
    let decoded: unknown;
    try {
      decoded = JSON.parse(String(data));
    } catch {
      this.store.setConnection('error');
      socket.close(4002, 'Malformed JSON from Brain');
      return;
    }

    let message: BrainToBridgeMessage<true>;
    try {
      message = parseBrainToBridgeMessage(decoded, { catchupFreshness: true });
    } catch {
      const invalidType =
        typeof decoded === 'object' &&
        decoded !== null &&
        (decoded as Record<string, unknown>).type;
      if (invalidType === 'state.delta' || invalidType === 'state.snapshot') {
        this.requestResync('invalid_delta');
      } else {
        this.store.setConnection('error');
        socket.close(4002, 'Invalid protocol frame from Brain');
      }
      return;
    }

    if (message.type === 'protocol.error') {
      this.handleProtocolError(message);
      return;
    }

    const { session } = this;
    if (session === null) {
      if (message.type !== 'bridge.session') {
        this.reconnectAllowed = true;
        socket.close(4002, 'Expected bridge.session');
        return;
      }
      this.acceptSession(message);
      return;
    }

    if (message.type === 'bridge.session') {
      socket.close(4002, 'Duplicate bridge.session');
      return;
    }
    if (message.type === 'bridge.heartbeat') return;
    if (message.payload.creator_account_id !== session.creator_account_id) {
      this.rejectIdentity(socket);
      return;
    }
    this.dispatchBoundMessage(message);
  }

  private rejectIdentity(socket: WebSocketLike | null) {
    this.reconnectAllowed = false;
    this.store.setProtocolError({ code: 'identity_conflict', fatal: true, retryable: false, detail: '', related_message_id: null });
    socket?.close(4008, 'Identity conflict');
  }

  private acceptSession(message: BridgeSessionMessage): void {
    const payload = message.payload;
    if (
      payload.bridge_session_id !== this.bridgeSessionId ||
      payload.creator_account_id !== this.creatorAccountId
    ) {
      this.rejectIdentity(this.socket);
      return;
    }
    if (currentBinding() && payload.binding !== currentBinding()) {
      // Another run of the program or a new sign-in. The page has to load again.
      this.store.setProtocolError({ code: 'unauthorized', fatal: true, retryable: true, detail: '', related_message_id: null });
      return;
    }
    this.session = payload;
    this.heardAt = Date.now();
    if (payload.binding) {
      this.opening = true;
      this.store.setConnection('handshaking');
    } else this.begin(payload);
  }

  private begin(payload: BridgeSessionPayload): void {
    this.opening = false;
    for (const stream of Object.values(this.streams)) stream.watch = stream.sample = undefined;
    this.store.acceptSession(payload, this.heardAt);
    for (const key of ['report', 'model'] as const) {
      if (this.streams[key].readers.size && !this.streams[key].watch) this.syncProgress(key);
    }
    if (payload.binding && this.openingPosition !== this.position) this.requestResync('window');
  }

  private dispatchBoundMessage(
    message: Exclude<BrainToBridgeMessage<true>, BridgeSessionMessage | BridgeHeartbeatMessage | ProtocolErrorMessage>,
  ): void {
    switch (message.type) {
      case 'state.snapshot':
        // The removals count even when the page cannot use the list.
        acceptList(message.payload);
        if (!this.store.applySnapshot(message.payload)) this.requestResync('invalid_delta');
        return;
      case 'state.delta':
        this.handleDelta(message);
        return;
      case 'presence.state':
        this.handlePresence(message);
        return;
      case 'agent.state':
        this.store.setAgent(message.payload);
        return;
      case 'system.state': {
        const { startup } = message.payload;
        if (startup) acceptReadiness(startup);
        if (!this.opening) this.store.setSystem(message.payload);
        else if (startup?.inbox === 'ready') this.begin(this.session!);
        return;
      }
      case 'report.progress':
      case 'model.progress': {
        const stream = message.type === 'model.progress' ? this.streams.model : this.streams.report;
        if (stream.watch && stream.watch === message.correlation_id
          && message.payload.sequence > (stream.sample?.sequence ?? 0)) {
          stream.sample = message.payload;
          stream.readers.forEach(receive => receive(message.payload));
        }
        return;
      }
      case 'inbox.result':
        if (this.pending && this.pending.id === message.correlation_id) {
          this.pending.receive(message.payload);
          this.pending = undefined;
        }
        return;
      case 'companion.state': {
        if (this.pending && this.socket?.readyState === OPEN) this.socket.send(this.pending.frame);
        if (message.payload.view_revision !== undefined) {
          void verifyBinding();
          const state = this.store.getState();
          if ((state.readModelState !== 'realtime' || state.viewRevision !== message.payload.view_revision)
            && this.requestResync('revision_gap', message.payload)) return;
        }
        this.store.setCompanion(message.payload);
        return;
      }
      default: {
        const exhaustive: never = message;
        return exhaustive;
      }
    }
  }

  private handleDelta(message: StateDeltaMessage<true>): void {
    const result = this.store.applyDelta(message.payload);
    if (result === 'gap') this.requestResync('revision_gap');
    else if (result === 'invalid') this.requestResync('invalid_delta');
  }

  private handlePresence(message: PresenceStateMessage): void {
    this.clearPresenceTimer();
    this.store.setPresence(message.payload);
    if (message.payload.freshness !== 'current' || message.payload.expires_at === null) return;
    const delay = Math.max(0, Date.parse(message.payload.expires_at) - this.now());
    const expectedExpiry = message.payload.expires_at;
    this.presenceTimer = this.scheduler.setTimeout(() => {
      this.presenceTimer = null;
      this.store.expirePresence(expectedExpiry);
    }, delay);
  }

  private handleProtocolError(message: ProtocolErrorMessage): void {
    if (message.payload.fatal) {
      this.reconnectAllowed = message.payload.retryable;
      // A refused hello cannot renew the authority for showing the previous connection's page.
      if (!this.session && this.store.getState().session?.binding) this.store.reset();
    }
    this.store.setProtocolError(message.payload);
    if (message.payload.fatal) {
      this.socket?.close(4002, message.payload.code);
    } else if (message.payload.retryable && message.payload.code === 'validation_failed') {
      this.requestResync('invalid_delta');
    }
  }

  private handleClose(socket: WebSocketLike, code?: number): void {
    if (this.socket !== socket) return;
    this.clearReconnectTimer();
    // A policy close can arrive without its error frame.
    if (code === POLICY_REFUSED && !this.store.getState().protocolError?.fatal) this.rejectIdentity(null);
    if (code === PROGRAM_STOPS) { this.store.reset(); this.store.bindAccount(this.creatorAccountId); }
    this.socket = this.session = null;
    this.opening = false;
    this.pending = undefined;
    const state = this.store.getState();
    connectionLost();
    if (this.manuallyStopped || !this.reconnectAllowed) {
      this.store.markDisconnected();
      return;
    }
    this.store.markDisconnected(Boolean(state.reconnectGrace || state.session && state.readModelState === 'realtime'
      && !state.protocolError?.fatal));
    this.store.setConnection('reconnecting');
    // Only a connection that lasted starts the delays again.
    if (this.now() - this.lastClose > 10_000) this.reconnectAttempt = 0;
    this.lastClose = this.now();
    this.scheduleReconnect();
  }

  private scheduleReconnect(): void {
    if (this.socket || this.reconnectTimer !== null) return;
    const exponential = this.reconnectBaseMs * 2 ** this.reconnectAttempt;
    const delay = Math.min(this.reconnectMaxMs, Math.round(exponential * (0.5 + this.random())));
    this.reconnectAttempt += 1;
    nextConnection.setState(Date.now() + delay, true);
    this.reconnectTimer = this.scheduler.setTimeout(() => {
      this.reconnectTimer = null;
      if (!this.manuallyStopped) this.openSocket();
    }, delay);
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      this.scheduler.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
      nextConnection.setState(null, true);
    }
  }

  private clearPresenceTimer(): void {
    if (this.presenceTimer !== null) {
      this.scheduler.clearTimeout(this.presenceTimer);
      this.presenceTimer = null;
    }
  }
}

export const websocketService = new BridgeWebSocketService();
