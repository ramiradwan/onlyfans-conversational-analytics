import { MAX_COMPANION_MESSAGE_BYTES } from './companion-fragments.mts';
import { agentHelloMessage } from '../contracts/hello.mts';
import { LOCAL_SERVICE_WS } from './local-service-endpoints.mts';
import { connectionFailureDelay } from '../runtime/recovery-backoff.mts';
import {
  READ_ONLY_CAPABILITIES,
  parseAgentToBrainMessage,
  parseBrainToAgentMessage,
} from '../protocol/read-only.mts';

import type {
  AgentSessionPayload, AgentToBrainMessage, BrainToAgentMessage, ConfigAvailablePayload, HealthSummary,
  IngestAckPayload, IngestRejectedPayload, PresenceObservedPayload, ProtocolErrorPayload, RawIngestChange, SyncRequiredPayload,
} from '../protocol/types.mts';
import type { ConfigIdentity, ConfigurationReport, ConfigOptions, ReadOnlyAgentConfigClient } from './read-only-agent-config-client.mts';
import type { DurableIngestOutbox } from './read-only-durable-outbox.mts';
import type { OutboxItem } from './ingestion-types.mts';

export interface AgentIdentity extends ConfigIdentity {
  agentStreamId: string;
  lastAcknowledgedSourceSeq: number;
  accountEpoch: number;
}

export type SessionMessage = Exclude<BrainToAgentMessage, { type: 'agent.session' | 'protocol.error' }>;
export interface CompanionSocket {
  readonly readyState: number;
  authTicket?: string | null;
  retryAfterMs?: number | null;
  send(data: string): void;
  close(code: number, reason: string): void;
  onopen: (() => void) | null;
  onerror: (() => void) | null;
  onclose: (() => void) | null;
  onmessage: ((event: { data: unknown }) => void) | null;
}
export interface SocketFactory {
  (url: string, expected: string): CompanionSocket;
  retryAfterMs?(expected: string): number | null | Promise<number | null>;
}

type Controls = { signal: AbortSignal; assertCurrent: () => void };
type Persistence = { saveAcknowledgedSourceSeq?(sequence: number, controls: Controls): Promise<unknown> };
export interface SocketOptions {
  url?: string;
  signal?: AbortSignal;
  sessionDeadlineMs?: number;
  identity: AgentIdentity;
  creatorAccountId: string;
  authTicket: string;
  reconnectAuthTicket?: string | null;
  persistReconnectAuthTicket?: (ticket: string, configAuthTicket: string, controls: Controls) => Promise<unknown>;
  extensionVersion: string;
  capabilities?: ConfigOptions['capabilities'];
  webSocketFactory: SocketFactory;
  scheduler?: ConfigOptions['scheduler'];
  idFactory?: () => string;
  monotonicNow?: () => number;
  persistence?: Persistence | DurableIngestOutbox;
  outbox?: DurableIngestOutbox;
  configClient?: ReadOnlyAgentConfigClient;
  onSession?: (payload: AgentSessionPayload) => void;
  onSessionLost?: (event: { reason: 'stopped' | 'disconnected' }) => void;
  onSyncRequired?: (payload: SyncRequiredPayload) => void;
  onIngestAcknowledged?: (payload: IngestAckPayload) => void;
  onIngestRejected?: (payload: IngestRejectedPayload) => void;
  onConfigAvailable?: (payload: ConfigAvailablePayload) => void;
  onProtocolError?: (payload: ProtocolErrorPayload) => void;
  onValidationError?: (error: unknown) => void;
  health?: () => HealthSummary;
}

function recoverableRotationFailure(error: unknown) {
  if (!error || typeof error !== 'object' || !('code' in error) || error.code !== 'companion_session_refused'
    || !('diagnostic' in error)) return false;
  const details = error.diagnostic;
  return !!details && typeof details === 'object' && 'cause' in details
    && (details.cause === 'rpc_capacity' || details.cause === 'rpc_backlog' || details.cause === 'wire_closed');
}

const CONNECTING = 0;
const OPEN = 1;
// Leave room in the companion channel's eight-record queue for control RPCs.
const frameEncoder = new TextEncoder();
const MAX_IN_FLIGHT_DELTAS = 4;
export const LEASE_EXPIRED_CLOSE_CODE = 4001;

// The WebSocket API accepts only close code 1000 or the 3000-4999 range; passing
// a reserved code (1002/1008/1011) throws InvalidAccessError and leaves the
// socket to flap. Map reserved codes into the application range.
function safeCloseCode(code: number) {
  return code === 1000 || (code >= 3000 && code <= 4999) ? code : 4000 + (code % 1000);
}

const defaultScheduler: NonNullable<ConfigOptions['scheduler']> = {
  setTimeout: (handler, delay) => setTimeout(handler, delay),
  clearTimeout: (handle) => clearTimeout(handle),
};

const noOp = () => {};
const asyncNoOp = () => Promise.resolve();

export class ReadOnlyAgentWebSocketClient {
  readonly url: string;
  readonly signal;
  connectionAbort: AbortController;
  readonly sessionDeadlineMs;
  sessionTimer: number | null;
  readonly identity;
  readonly creatorAccountId;
  authTicket: string;
  reconnectAuthTicket: string | null;
  readonly persistReconnectAuthTicket;
  bootstrapAuthTicketUsed: boolean;
  readonly extensionVersion;
  readonly capabilities;
  readonly webSocketFactory;
  readonly scheduler;
  readonly idFactory;
  readonly monotonicNow;
  readonly persistence;
  readonly outbox;
  readonly onSession;
  readonly onSessionLost;
  readonly onSyncRequired;
  readonly onIngestAcknowledged;
  readonly onIngestRejected;
  readonly onConfigAvailable;
  readonly configClient;
  readonly onProtocolError;
  readonly onValidationError;
  readonly health;
  socket: CompanionSocket | null;
  session: AgentSessionPayload | null;
  reconnectTimer: number | null;
  private admission = 0;
  heartbeatTimer: number | null;
  heartbeatIntervalMs: number | null;
  lastHeartbeatSentAt: number | null;
  stopped: boolean;
  reconnectAllowed: boolean;
  syncRequired: boolean;
  sentSourceSeqs: Set<number>;
  flushPromise: Promise<void> | null;
  delivery = Promise.resolve();
  private uploading: { snapshotId: string; next: number } | null = null;

  constructor(options: SocketOptions) {
    this.url = options.url ?? LOCAL_SERVICE_WS;
    if (this.url !== LOCAL_SERVICE_WS) throw new Error('invalid_agent_websocket_endpoint');
    this.signal = options.signal ?? null;
    this.connectionAbort = new AbortController();
    this.sessionDeadlineMs = options.sessionDeadlineMs ?? 10_000;
    this.sessionTimer = null;
    this.identity = options.identity;
    if (typeof options.creatorAccountId !== 'string' || options.creatorAccountId.length === 0) {
      throw new Error('A Brain-authorized creatorAccountId is required');
    }
    if (typeof options.authTicket !== 'string' || options.authTicket.length === 0) {
      throw new Error('A Brain authTicket is required');
    }
    this.creatorAccountId = options.creatorAccountId;
    this.authTicket = options.authTicket;
    if (
      options.reconnectAuthTicket !== undefined
      && options.reconnectAuthTicket !== null
      && (typeof options.reconnectAuthTicket !== 'string' || options.reconnectAuthTicket.length === 0)
    ) throw new Error('The Agent reconnect auth ticket is invalid');
    this.reconnectAuthTicket = options.reconnectAuthTicket ?? null;
    this.persistReconnectAuthTicket = options.persistReconnectAuthTicket ?? asyncNoOp;
    this.bootstrapAuthTicketUsed = false;
    if (typeof options.extensionVersion !== 'string' || !/^\d+(?:\.\d+){1,3}$/.test(options.extensionVersion)) {
      throw new TypeError('An explicit extension version is required');
    }
    this.extensionVersion = options.extensionVersion;
    this.capabilities = options.capabilities ?? READ_ONLY_CAPABILITIES;
    if (typeof options.webSocketFactory !== 'function') {
      throw new TypeError('An authenticated companion socket factory is required');
    }
    this.webSocketFactory = options.webSocketFactory;
    this.scheduler = options.scheduler ?? defaultScheduler;
    this.idFactory = options.idFactory ?? (() => crypto.randomUUID());
    this.monotonicNow = options.monotonicNow ?? (() => performance.now());
    this.persistence = options.persistence ?? {};
    this.outbox = options.outbox ?? null;
    this.onSession = options.onSession ?? noOp;
    this.onSessionLost = options.onSessionLost ?? noOp;
    this.onSyncRequired = options.onSyncRequired ?? noOp;
    this.onIngestAcknowledged = options.onIngestAcknowledged ?? noOp;
    this.onIngestRejected = options.onIngestRejected ?? noOp;
    this.onConfigAvailable = options.onConfigAvailable ?? noOp;
    this.configClient = options.configClient ?? null;
    this.onProtocolError = options.onProtocolError ?? noOp;
    this.onValidationError = options.onValidationError ?? noOp;
    this.health = options.health ?? ((): HealthSummary => ({ status: 'healthy', detail: null }));
    this.socket = null;
    this.session = null;
    this.reconnectTimer = null;
    this.heartbeatTimer = null;
    this.heartbeatIntervalMs = null;
    this.lastHeartbeatSentAt = null;
    this.stopped = true;
    this.reconnectAllowed = true;
    this.syncRequired = false;
    this.sentSourceSeqs = new Set();
    this.flushPromise = null;
    this.signal?.addEventListener('abort', () => this.stop(), { once: true });
  }

  connectionContext() {
    const socket = this.socket;
    const session = this.session;
    const signal = this.signal === null ? this.connectionAbort.signal
      : AbortSignal.any([this.signal, this.connectionAbort.signal]);
    return {
      signal,
      assertCurrent: () => {
        signal.throwIfAborted();
        if (this.stopped || this.socket !== socket || this.session !== session) {
          throw Object.assign(new Error('stale_agent_session'), { code: 'stale_agent_session' });
        }
      },
    };
  }

  clearSessionDeadline() {
    if (this.sessionTimer !== null) this.scheduler.clearTimeout(this.sessionTimer);
    this.sessionTimer = null;
  }

  start() {
    this.signal?.throwIfAborted();
    this.stopped = false;
    this.reconnectAllowed = true;
    this.ensureConnected();
  }

  ensureConnected() {
    this.signal?.throwIfAborted();
    if (this.stopped || !this.reconnectAllowed) return;
    if (this.socket && [CONNECTING, OPEN].includes(this.socket.readyState)) return;
    if (!this.webSocketFactory.retryAfterMs) {
      if (this.reconnectTimer === null) this.openSocket();
      return;
    }
    void this.checkConnection(++this.admission);
  }

  private async checkConnection(admission: number) {
    let delay;
    try { delay = await this.webSocketFactory.retryAfterMs?.(this.creatorAccountId); }
    catch { delay = connectionFailureDelay(); }
    if (this.admission !== admission || this.stopped || !this.reconnectAllowed) return;
    if (delay === null) { this.clearReconnect(); return; }
    if (delay !== 0) { this.scheduleReconnect(delay); return; }
    this.clearReconnect();
    this.openSocket();
  }

  replaceAuthTicket(authTicket: string) {
    if (typeof authTicket !== 'string' || authTicket.length === 0) {
      throw new Error('A Brain authTicket is required');
    }
    this.authTicket = authTicket;
  }

  reconcileConnection() {
    if (this.socket?.readyState === OPEN && this.session !== null) {
      return this.sendHeartbeatIfDue();
    }
    this.ensureConnected();
    return false;
  }

  stop() {
    this.admission++;
    this.connectionAbort.abort(new Error('agent_stopped'));
    this.clearSessionDeadline();
    this.stopped = true;
    this.reconnectAllowed = false;
    this.clearReconnect();
    this.clearHeartbeat();
    const socket = this.socket;
    this.socket = null;
    this.session = null;
    this.configClient?.clearSessionAuthorization?.();
    this.onSessionLost({ reason: 'stopped' });
    socket?.close(1000, 'Agent stopped');
  }

  sendSnapshot(snapshot: object) {
    return this.sendBound('ingest.snapshot', {
      ...snapshot,
      agent_installation_id: this.identity.agentInstallationId,
      agent_stream_id: this.identity.agentStreamId,
    });
  }

  sendDelta(delta: OutboxItem | RawIngestChange) {
    if (this.outbox === null) {
      return this.sendBound('ingest.delta', {
        ...delta,
        agent_installation_id: this.identity.agentInstallationId,
        agent_stream_id: this.identity.agentStreamId,
      });
    }
    if (!('change' in delta)) return this.captureDelta(delta);
    if (delta.change.type === 'delivery.gap') throw new Error('Only the outbox may report a missing delivery');
    return this.captureDelta(delta.change, delta.event_id);
  }

  async captureDelta(change: RawIngestChange, eventId: string | null = null) {
    if (change?.type === 'message.upsert') {
      throw new Error('message.upsert capture requires captureMessageWithParent');
    }
    if (!this.outbox) throw new Error('Delta capture requires a durable outbox');
    const item = await this.outbox.enqueue(change, eventId ?? this.idFactory());
    await this.flushOutbox();
    return item;
  }

  async captureMessageWithParent(messageChange: RawIngestChange, parentChange: RawIngestChange) {
    if (this.outbox === null) {
      throw new Error('Dependency-closed capture requires a durable outbox');
    }
    const result = await this.outbox.enqueueMessageWithParent(messageChange, parentChange);
    await this.flushOutbox();
    return result.messageItem;
  }

  async flushOutbox(): Promise<boolean> {
    const outbox = this.outbox;
    if (
      outbox === null ||
      this.syncRequired ||
      !this.session ||
      !this.socket ||
      this.socket.readyState !== OPEN
    ) return false;
    if (this.flushPromise !== null) {
      await this.flushPromise;
      return this.flushOutbox();
    }
    const controls = this.connectionContext();
    const flush = (async () => {
      // Read only the open slots. An ACK freeing one slot should decrypt one event.
      // A deletion or a durable gap can invalidate an already loaded page.
      while (this.sentSourceSeqs.size < MAX_IN_FLIGHT_DELTAS) {
        controls.assertCurrent();
        const revision = outbox.deletionRevision;
        const after = Math.max(this.identity.lastAcknowledgedSourceSeq, ...this.sentSourceSeqs);
        const slots = MAX_IN_FLIGHT_DELTAS - this.sentSourceSeqs.size;
        const entries = typeof outbox.entriesPage === 'function'
          ? await outbox.entriesPage(after, slots)
          : await outbox.entries();
        controls.assertCurrent();
        if (revision !== outbox.deletionRevision) continue;
        let reload = false;
        for (const item of entries) {
          if (this.syncRequired || this.sentSourceSeqs.size >= MAX_IN_FLIGHT_DELTAS) return;
          if (item.source_seq <= this.identity.lastAcknowledgedSourceSeq || this.sentSourceSeqs.has(item.source_seq)) continue;
          const frame = this.encodeBound('ingest.delta', {
            event_id: item.event_id,
            source_seq: item.source_seq,
            acquisition_origin: item.acquisition_origin ?? 'passive',
            ...(item.check_id === undefined ? {} : { check_id: item.check_id }),
            change: item.change,
            agent_installation_id: this.identity.agentInstallationId,
            agent_stream_id: this.identity.agentStreamId,
          });
          if (frame === null || !this.socket) return;
          if (item.change.type === 'message.upsert') {
            const oversized = frameEncoder.encode(frame).byteLength > MAX_COMPANION_MESSAGE_BYTES;
            const expired = item.expires_at !== undefined && item.expires_at <= outbox.now();
            if (oversized || expired) {
              await outbox.replaceWithGap(item, expired ? 'expired' : 'too_large');
              controls.assertCurrent();
              reload = true;
              break;
            }
          }
          this.socket.send(frame);
          this.sentSourceSeqs.add(item.source_seq);
        }
        if (!reload) return;
      }
    })();
    this.flushPromise = flush;
    try {
      await flush;
      return true;
    } finally {
      if (this.flushPromise === flush) this.flushPromise = null;
    }
  }

  sendPresenceObservation(observation: Omit<PresenceObservedPayload, 'connection_id' | 'fencing_token' | 'creator_account_id'>) {
    return this.sendBound('presence.observed', observation);
  }

  sendConfigApplied(report: ConfigurationReport) {
    return this.sendBound('config.applied', report);
  }

  sendHeartbeat() {
    const sent = this.sendBound('agent.heartbeat', {
      applied_config_revision: this.identity.appliedConfigRevision,
      health: this.health(),
    });
    if (sent) {
      this.lastHeartbeatSentAt = this.monotonicNow();
      this.scheduleHeartbeat();
      // History pages can commit without a passive capture event to trigger delivery.
      void this.flushOutbox().catch((error) => this.onValidationError(error));
    }
    return sent;
  }

  sendHeartbeatIfDue() {
    if (
      this.heartbeatIntervalMs === null
      || (
        this.lastHeartbeatSentAt !== null
        && this.monotonicNow() - this.lastHeartbeatSentAt < this.heartbeatIntervalMs
      )
    ) return false;
    return this.sendHeartbeat();
  }

  protected parseOutbound(value: unknown): AgentToBrainMessage {
    return parseAgentToBrainMessage(value);
  }

  protected parseInbound(value: unknown): BrainToAgentMessage {
    return parseBrainToAgentMessage(value);
  }

  protected sendBound(type: AgentToBrainMessage['type'], payload: object, correlationId: string | null = null) {
    const encoded = this.encodeBound(type, payload, correlationId);
    if (encoded === null || !this.socket) return false;
    this.socket.send(encoded);
    return true;
  }

  private encodeBound(type: AgentToBrainMessage['type'], payload: object, correlationId: string | null = null) {
    if (this.stopped || this.signal?.aborted || !this.session || !this.socket || this.socket.readyState !== OPEN) return null;
    const document = {
      type,
      protocol_version: '2',
      message_id: this.idFactory(),
      ...(correlationId ? { correlation_id: correlationId } : {}),
      payload: {
        ...payload,
        connection_id: this.session.connection_id,
        fencing_token: this.session.fencing_token,
        creator_account_id: this.session.creator_account_id,
      },
    };
    return JSON.stringify(this.parseOutbound(document));
  }

  openSocket() {
    this.signal?.throwIfAborted();
    this.connectionAbort.abort(new Error('agent_connection_changed'));
    this.connectionAbort = new AbortController();
    this.clearSessionDeadline();
    const socket = this.webSocketFactory(this.url, this.creatorAccountId);
    this.socket = socket;
    this.session = null;
    this.sessionTimer = this.scheduler.setTimeout(() => {
      if (this.socket === socket && this.session === null) {
        socket.close(4008, 'Session establishment timed out');
      }
    }, this.sessionDeadlineMs);
    socket.onopen = () => {
      if (this.socket !== socket) return;
      const authTicket = socket.authTicket ?? this.reconnectAuthTicket ?? (
        this.bootstrapAuthTicketUsed ? null : this.authTicket
      );
      if (authTicket === null) {
        this.reconnectAllowed = false;
        this.onValidationError(new Error('No reusable Agent reconnect credential is available'));
        socket.close(safeCloseCode(1008), 'Agent reconnect credential unavailable');
        return;
      }
      if (this.reconnectAuthTicket === null) this.bootstrapAuthTicketUsed = true;
      const hello = agentHelloMessage({
        messageId: this.idFactory(),
        authTicket,
        identity: this.identity,
        creatorAccountId: this.creatorAccountId,
        capabilities: this.capabilities,
        extensionVersion: this.extensionVersion,
      });
      socket.send(JSON.stringify(this.parseOutbound(hello)));
    };
    socket.onmessage = (event) => this.handleRawMessage(socket, event.data);
    socket.onerror = noOp;
    socket.onclose = () => this.handleClose(socket);
  }

  handleRawMessage(socket: CompanionSocket, raw: unknown) {
    if (socket !== this.socket) return;
    let decoded: unknown;
    try {
      decoded = JSON.parse(String(raw));
    } catch (error) {
      this.onValidationError(error);
      socket.close(safeCloseCode(1002), 'Malformed JSON from Brain');
      return;
    }
    let message: BrainToAgentMessage;
    try {
      message = this.parseInbound(decoded);
    } catch (error) {
      this.onValidationError(error);
      socket.close(safeCloseCode(1002), 'Invalid protocol frame from Brain');
      return;
    }

    if (message.type === 'protocol.error') {
      this.onProtocolError(message.payload);
      if (message.payload.fatal) {
        this.reconnectAllowed = message.payload.retryable;
        socket.close(safeCloseCode(1002), message.payload.code);
      }
      return;
    }
    if (!this.session) {
      if (message.type !== 'agent.session') {
        socket.close(safeCloseCode(1002), 'Expected agent.session');
        return;
      }
      this.acceptSession(message.payload);
      return;
    }
    const controls = this.connectionContext();
    if (message.type === 'agent.session') {
      socket.close(safeCloseCode(1002), 'Duplicate agent.session');
      return;
    }
    if (!this.matchesSession(message)) {
      this.reconnectAllowed = false;
      socket.close(safeCloseCode(1008), 'Session identity conflict');
      return;
    }
    if (message.type === 'sync.required' || message.type === 'ingest.ack' || message.type === 'ingest.rejected') {
      this.queueDelivery(controls, () => this.dispatch(message, controls));
    } else {
      this.dispatch(message, controls).catch(error => { if (!controls.signal.aborted) this.onValidationError(error); });
    }
  }

  private queueDelivery(controls: Controls, work: () => Promise<void>) {
    this.delivery = this.delivery.then(() => {
      controls.assertCurrent();
      return work();
    }).catch(error => {
      if (controls.signal.aborted) return;
      this.syncRequired = true;
      this.onValidationError(error);
      this.socket?.close(safeCloseCode(1011), 'Delivery state could not be reconciled');
    });
  }

  acceptSession(session: AgentSessionPayload) {
    if (
      session.creator_account_id !== this.creatorAccountId ||
      session.agent_installation_id !== this.identity.agentInstallationId ||
      session.agent_stream_id !== this.identity.agentStreamId
    ) {
      this.reconnectAllowed = false;
      this.socket?.close(safeCloseCode(1008), 'Session identity conflict');
      return;
    }
    this.clearSessionDeadline();
    this.session = session;
    const controls = this.connectionContext();
    this.reconnectAuthTicket = session.reconnect_auth_ticket;
    void Promise.resolve(this.persistReconnectAuthTicket(
      session.reconnect_auth_ticket,
      session.config_auth_ticket,
      controls,
    ))
      .catch((error) => {
        if (controls.signal.aborted) return;
        try { controls.assertCurrent(); } catch { return; }
        // Channel loss permits a fresh authenticated session, never rotation replay.
        this.reconnectAllowed = this.reconnectAllowed && recoverableRotationFailure(error);
        this.onValidationError(error);
        this.socket?.close(safeCloseCode(1011), 'Agent reconnect credential could not be stored');
      });
    this.configClient?.bindSessionAuthorization?.(session.config_auth_ticket, session.required_config_revision);
    this.sentSourceSeqs.clear();
    this.uploading = null;
    this.flushPromise = null;
    this.delivery = Promise.resolve();
    // Gate both capture and heartbeat flushes until local state agrees with
    // this lease. The app can immediately follow its session with sync.required.
    this.syncRequired = this.outbox !== null || session.resume_action === 'snapshot_required';
    this.startHeartbeat(session.lease.heartbeat_interval_seconds * 1000);
    if (this.outbox === null) this.onSession(session);
    else this.queueDelivery(controls, async () => {
      const admitted = await this.reconcileDelivery(session.committed_source_seq, session.resume_action === 'snapshot_required',
        session.pending_snapshot_id, session.next_expected_chunk_index, false, controls, this.identity.lastAcknowledgedSourceSeq);
      controls.assertCurrent();
      if (admitted) this.onSession(session);
    });
    if (
      this.configClient !== null
      && session.required_config_revision !== this.identity.appliedConfigRevision
    ) {
      void this.configClient.requireConfig({
        required_config_revision: session.required_config_revision,
        digest: null,
      });
    }
  }

  private async reconcileDelivery(
    committed: number, required: boolean, stagedId: string | null, next: number,
    refusedCoverage: boolean, controls: Controls, advertised?: number,
  ) {
    if (!this.outbox || this.uploading) return false;
    this.syncRequired = true;
    const state = await this.outbox.reconcileCheckpoint(committed, {
      snapshotRequired: required, stagedId, refusedCoverage, ...(advertised !== undefined ? { advertised } : {}),
    }, controls);
    controls.assertCurrent();
    this.identity.lastAcknowledgedSourceSeq = state.acknowledged_source_seq;
    if (state.rebind) {
      this.connectionAbort.abort(new Error('Delivery checkpoint changed during admission'));
      this.forceReconnect('Renew the advertised delivery checkpoint');
      return false;
    }
    if (state.pending_snapshot?.discard_coverage_through_seq !== undefined) {
      this.identity.accountEpoch = state.account_epoch;
    }
    this.sentSourceSeqs.clear();
    if (!state.pending_snapshot) {
      this.syncRequired = false;
      await this.flushOutbox();
      return true;
    }
    const manifest = await this.outbox.prepareSnapshot(state.pending_snapshot.snapshot_id, controls);
    controls.assertCurrent();
    this.uploading = { snapshotId: manifest.snapshot_id, next: -1 };
    if (stagedId === manifest.snapshot_id) {
      await this.sendNextSnapshotFrame(next, controls);
    } else {
      const begin = await this.outbox.snapshotBeginFrame(stagedId);
      controls.assertCurrent();
      this.sendSnapshot(begin);
    }
    return true;
  }

  private async sendNextSnapshotFrame(next: number, controls: Controls) {
    if (!this.outbox || !this.uploading) throw new Error('No active snapshot');
    if (next <= this.uploading.next) return;
    const manifest = await this.outbox.currentSnapshotManifest();
    controls.assertCurrent();
    if (manifest?.state !== 'ready' || manifest.snapshot_id !== this.uploading.snapshotId
      || manifest.chunk_count === null || next > manifest.chunk_count) {
      throw new Error('Invalid snapshot resume position');
    }
    const frame = next === manifest.chunk_count
      ? await this.outbox.snapshotCommitFrame()
      : await this.outbox.snapshotChunkFrame(next);
    controls.assertCurrent();
    this.uploading.next = next;
    this.sendSnapshot(frame);
  }

  matchesSession(message: SessionMessage) {
    if (!this.session) return false;
    const payload = message.payload;
    if (payload.connection_id !== this.session.connection_id) return false;
    if (payload.creator_account_id !== this.session.creator_account_id) return false;
    if (message.type === 'ingest.ack' && message.payload.agent_stream_id !== this.identity.agentStreamId) {
      return false;
    }
    if (message.type === 'sync.required' && message.payload.expected_agent_stream_id !== null
      && message.payload.expected_agent_stream_id !== this.identity.agentStreamId) return false;
    return true;
  }

  async dispatch(message: SessionMessage, controls = this.connectionContext()) {
    controls.assertCurrent();
    if (message.type === 'sync.required') {
      const payload = message.payload;
      this.syncRequired = true;
      this.onSyncRequired(payload);
      await this.reconcileDelivery(payload.expected_next_source_seq - 1, true, payload.pending_snapshot_id,
        payload.next_expected_chunk_index, payload.reason === 'invariant_failed', controls);
      return;
    }
    if (message.type === 'ingest.ack') {
      const progress = message.payload.snapshot_progress;
      let snapshotAcknowledged = false;
      if (this.outbox !== null) {
        const result = await this.outbox.acknowledge(
          message.payload.committed_source_seq,
          message.payload.snapshot_id,
          message.payload.snapshot_progress,
          controls,
        );
        controls.assertCurrent();
        snapshotAcknowledged = result.snapshotAcknowledged;
      }
      // A receipt for an uploaded chunk never confirms delivery.
      if (progress !== null && !snapshotAcknowledged) {
        if (this.outbox) await this.sendNextSnapshotFrame(progress.next_expected_chunk_index, controls);
        return;
      }
      const committed = Math.max(
        this.identity.lastAcknowledgedSourceSeq,
        message.payload.committed_source_seq,
      );
      this.identity.lastAcknowledgedSourceSeq = committed;
      controls.assertCurrent();
      if ('saveAcknowledgedSourceSeq' in this.persistence) {
        await this.persistence.saveAcknowledgedSourceSeq?.(committed, controls);
      }
      controls.assertCurrent();
      this.sentSourceSeqs = new Set(
        [...this.sentSourceSeqs].filter((sourceSeq) => sourceSeq > committed),
      );
      this.onIngestAcknowledged(message.payload);
      if (snapshotAcknowledged) {
        this.uploading = null;
        this.syncRequired = false;
      }
      await this.flushOutbox();
      return;
    }
    if (message.type === 'ingest.rejected') {
      this.onIngestRejected(message.payload);
      if (message.payload.code === 'stale_fence') {
        this.forceReconnect('Agent lease fencing token is stale');
        return;
      }
      if (!message.payload.retryable) this.syncRequired = true;
      // A rejection carries no authoritative checkpoint. Rebind before
      // deciding which prefix the app committed.
      if (message.payload.code === 'sequence_gap') this.forceReconnect('Reconcile delivery checkpoint');
      return;
    }
    if (message.type === 'config.available') {
      this.onConfigAvailable(message.payload);
      if (this.configClient !== null) {
        await this.configClient.requireConfig(message.payload, { force: true });
      }
      return;
    }
  }

  startHeartbeat(delay: number) {
    this.clearHeartbeat();
    this.heartbeatIntervalMs = Math.min(delay, 25_000);
    this.lastHeartbeatSentAt = this.monotonicNow();
    this.scheduleHeartbeat();
  }

  scheduleHeartbeat() {
    if (this.heartbeatTimer !== null) this.scheduler.clearTimeout(this.heartbeatTimer);
    if (this.heartbeatIntervalMs === null || this.lastHeartbeatSentAt === null) return;
    const remaining = this.lastHeartbeatSentAt + this.heartbeatIntervalMs - this.monotonicNow();
    this.heartbeatTimer = this.scheduler.setTimeout(() => {
      this.heartbeatTimer = null;
      if (!this.sendHeartbeatIfDue()) this.scheduleHeartbeat();
    }, Math.max(1, remaining));
  }

  forceReconnect(reason = 'Agent session must be renewed') {
    this.reconnectAllowed = true;
    const socket = this.socket;
    if (socket === null) {
      this.ensureConnected();
      return;
    }
    try {
      socket.close(LEASE_EXPIRED_CLOSE_CODE, reason);
    } catch {
      this.handleClose(socket);
    }
  }

  handleClose(socket: CompanionSocket) {
    if (this.socket !== socket) return;
    this.connectionAbort.abort(new Error('agent_disconnected'));
    this.clearSessionDeadline();
    this.socket = null;
    this.session = null;
    this.configClient?.clearSessionAuthorization?.();
    this.onSessionLost({ reason: 'disconnected' });
    this.clearHeartbeat();
    if (!this.stopped && this.reconnectAllowed && socket.retryAfterMs !== null) this.scheduleReconnect(socket.retryAfterMs);
  }

  scheduleReconnect(retryAfterMs?: number) {
    if (this.reconnectTimer !== null) return;
    this.reconnectTimer = this.scheduler.setTimeout(() => {
      this.reconnectTimer = null;
      if (!this.stopped && this.reconnectAllowed) this.ensureConnected();
    }, connectionFailureDelay(retryAfterMs));
  }

  clearReconnect() {
    if (this.reconnectTimer !== null) this.scheduler.clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
  }

  clearHeartbeat() {
    if (this.heartbeatTimer !== null) this.scheduler.clearTimeout(this.heartbeatTimer);
    this.heartbeatTimer = null;
    this.heartbeatIntervalMs = null;
    this.lastHeartbeatSentAt = null;
  }
}
