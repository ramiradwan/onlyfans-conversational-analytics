import { onResultsRemoved, acceptReadiness, checkConnectionReadiness, currentBinding, forgetSteps, readiness, subscribeReadiness, verifyBinding } from './startupReadiness';
import {
  parseBrainToBridgeMessage,
  parseBridgeToBrainMessage,
  type BrainToBridgeMessage,
  type BridgeSessionMessage,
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


const OPEN = 1;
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
  private stopWaiting: (() => void) | null = null;
  private arm(socket: WebSocketLike | null, delay = 3000) {
    this.clearReconnectTimer();
    if (socket) this.reconnectTimer = this.scheduler.setTimeout(() => {
      if (this.socket !== socket) return;
      this.handleClose(socket);
      socket.close(4000, 'Reconnecting');
    }, delay);
  }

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
    this.random = options.random ?? Math.random;
    this.idFactory = options.idFactory ?? defaultIdFactory;
    this.now = options.now ?? Date.now;
    this.reconnectBaseMs = options.reconnectBaseMs ?? 500;
    this.reconnectMaxMs = options.reconnectMaxMs ?? 30_000;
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
    if (this.socket?.readyState === OPEN || this.store.getState().connection === 'connecting') return;
    this.store.bindAccount(creatorAccountId);
    this.openSocket(false);
  }

  disconnect(): void {
    this.manuallyStopped = true;
    this.reconnectAllowed = false;
    this.stopWaiting?.();
    this.stopWaiting = null;
    this.reconnectAttempt = 0;
    this.clearReconnectTimer();
    this.clearPresenceTimer();
    const socket = this.socket;
    this.socket = null;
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
    const session = this.store.getState().session;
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
    const session = this.store.getState().session;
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
    const session = this.store.getState().session;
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

  private watchReadiness(): void {
    if (this.stopWaiting || !readiness()) return;
    let waiting = readiness()?.inbox !== 'ready';
    this.stopWaiting = subscribeReadiness(() => {
      if (readiness()?.inbox !== 'ready') {
        waiting = true;
        this.store.setConnection('connecting');
      } else {
        this.clearReconnectTimer();
        if (waiting) this.reconnectAttempt = 0;
        this.openSocket(!waiting && this.store.getState().connection === 'reconnecting');
      }
    });
  }

  private openSocket(reconnecting: boolean): void {
    const startup = readiness();
    if (startup && startup.inbox !== 'ready') {
      this.watchReadiness();
      return;
    }
    this.stopWaiting?.();
    this.stopWaiting = null;
    this.store.setConnection(reconnecting ? 'reconnecting' : 'connecting');
    const socket = this.webSocketFactory(this.url);
    this.socket = socket;
    if (!startup || currentBinding()) this.arm(socket);
    socket.onopen = () => {
      if (this.socket !== socket) return;
      if (!startup || currentBinding()) this.arm(socket);
      this.store.setConnection('handshaking');
      this.openingPosition = this.position;
      const hello: BridgeToBrainMessage = {
        type: 'bridge.hello',
        protocol_version: this.protocolVersion,
        message_id: this.idFactory(),
        payload: {
          auth_ticket: this.authTicket,
          bridge_session_id: this.bridgeSessionId,
          requested_creator_account_id: this.creatorAccountId,
          capabilities: ['state.snapshot', 'state.delta', 'presence.state', 'message.page', 'state.catchup_freshness', 'companion.checkpoint',
            ...(currentBinding() ? ['bridge.lifetime' as const, 'startup.ready' as const, 'inbox.search' as const, 'inbox.window' as const, 'analytics.heads' as const, 'report.progress' as const, 'model.progress' as const, 'storage.heads' as const] : [])],
          ...(currentBinding() && { window: this.position }),
          client_version: this.clientVersion,
          last_view_revision: this.store.getState().viewRevision,
        },
      };
      socket.send(JSON.stringify(parseBridgeToBrainMessage(hello)));
    };
    socket.onmessage = (event) => this.handleRawMessage(socket, event.data);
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
      socket.close(1002, 'Malformed JSON from Brain');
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
        socket.close(1002, 'Invalid protocol frame from Brain');
      }
      return;
    }

    if (message.type === 'protocol.error') {
      this.handleProtocolError(message);
      return;
    }

    const session = this.store.getState().session;
    if (session === null) {
      if (message.type !== 'bridge.session') {
        this.reconnectAllowed = true;
        socket.close(1002, 'Expected bridge.session');
        return;
      }
      this.acceptSession(message);
      return;
    }

    if (message.type === 'bridge.session') {
      socket.close(1002, 'Duplicate bridge.session');
      return;
    }
    if (message.payload.creator_account_id !== session.creator_account_id) {
      this.rejectIdentity(socket);
      return;
    }
    this.dispatchBoundMessage(message);
  }

  private rejectIdentity(socket: WebSocketLike | null) {
    this.reconnectAllowed = false;
    this.store.setProtocolError({ code: 'identity_conflict', fatal: true, retryable: false, detail: '', related_message_id: null });
    socket?.close(1008, 'Identity conflict');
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
      this.store.setProtocolError({ code: 'unauthorized', fatal: true, retryable: false, detail: '', related_message_id: null });
      return;
    }
    this.arm(payload.binding ? this.socket : null);
    this.reconnectAttempt = 0;
    for (const stream of Object.values(this.streams)) stream.watch = stream.sample = undefined;
    this.store.acceptSession(payload);
    for (const key of ['report', 'model'] as const) {
      if (this.streams[key].readers.size && !this.streams[key].watch) this.syncProgress(key);
    }
    if (payload.binding) {
      void verifyBinding();
      if (this.openingPosition !== this.position) this.requestResync('window');
    }
  }

  private dispatchBoundMessage(
    message: Exclude<BrainToBridgeMessage<true>, BridgeSessionMessage | ProtocolErrorMessage>,
  ): void {
    switch (message.type) {
      case 'state.snapshot':
        if (!this.store.applySnapshot(message.payload)) this.requestResync('invalid_delta');
        // The first list can come later than the other first frames, and well before a checkpoint.
        else if (this.store.getState().session?.binding) this.arm(this.socket, 10000);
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
      case 'system.state':
        if (message.payload.startup && acceptReadiness(message.payload.startup, message.payload.publications)
          && message.payload.startup.inbox !== 'ready') this.arm(this.socket, 10000);
        this.store.setSystem(message.payload);
        return;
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
        const previous = this.store.getState().companion;
        if (message.payload.view_revision !== undefined || previous && message.payload.revision > previous.revision) {
          this.arm(this.socket, 10000);
        }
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
    this.store.setProtocolError(message.payload);
    if (message.payload.fatal) {
      this.reconnectAllowed = message.payload.retryable;
      this.socket?.close(1002, message.payload.code);
    } else if (message.payload.retryable && message.payload.code === 'validation_failed') {
      this.requestResync('invalid_delta');
    }
  }

  private handleClose(socket: WebSocketLike, code?: number): void {
    if (this.socket !== socket) return;
    this.clearReconnectTimer();
    if (code === 1012) { this.store.reset(); this.store.bindAccount(this.creatorAccountId); }
    this.socket = null;
    this.pending = undefined;
    // A close that ends the connection for good also leaves nothing known about the startup work.
    forgetSteps();
    if (this.manuallyStopped || !this.reconnectAllowed) {
      this.store.markDisconnected();
      return;
    }
    this.watchReadiness();
    const startup = readiness();
    const state = this.store.getState();
    this.store.markDisconnected(Boolean(state.reconnectGrace || state.session && state.readModelState === 'realtime'
      && !state.protocolError?.fatal));
    const quiet = Boolean(startup && (startup.inbox !== 'ready' || state.viewRevision === null));
    this.store.setConnection(quiet ? 'connecting' : 'reconnecting');
    if (startup) checkConnectionReadiness(state.publications);
    else this.scheduleReconnect();
  }

  private scheduleReconnect(): void {
    if (this.reconnectTimer !== null) return;
    const exponential = Math.min(
      this.reconnectMaxMs,
      this.reconnectBaseMs * 2 ** this.reconnectAttempt,
    );
    const jittered = Math.max(0, Math.round(exponential * (0.5 + this.random())));
    this.reconnectAttempt += 1;
    this.reconnectTimer = this.scheduler.setTimeout(() => {
      this.reconnectTimer = null;
      if (!this.manuallyStopped) this.openSocket(this.store.getState().connection === 'reconnecting');
    }, jittered);
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      this.scheduler.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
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
