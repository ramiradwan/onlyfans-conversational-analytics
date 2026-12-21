import type { ParameterContext } from '../transport/agent-runtime-core.mts';
import type { ParameterRequest } from 'local-authenticated-read-connector/browser-signing';
import type { CompanionSocket } from '../transport/read-only-agent-websocket.mts';
import type { ConfigOptions } from '../transport/read-only-agent-config-client.mts';
import type { CatchupCoordinatorOptions } from '../transport/catchup-coordinator.mts';
import {
  CompanionChannelError, safeCompanionCloseReason, safeCompanionChannelDiagnostic,
  type CallControls, type CompanionChannel,
} from '../transport/companion-channel.mts';
import { SIGNING_PARAMETER_METHOD, validateParameterRequest } from '../protocol/signing-parameters.mts';
import { exact } from '../../shared/browser-tasks/wire.mts';

export interface Connection {
  channel: CompanionChannel;
  accountId: string;
  openedAt: number;
  stableTimer: number | null;
  rotationPending?: boolean;
  authTicket: string;
  storageKey: string;
  storageBootstrap: string;
  agentInstallationId: string;
}

export type ConnectionOwner = (controller: AbortController) => void;

interface Credential {
  creatorAccountId: string;
  agentInstallationId: string;
  authTicket: string;
  configAuthTicket: string;
}

interface RotationFailure {
  phase: string;
  cause: string;
  errorName: string;
  signalAborted: boolean;
  channelClosed: boolean | null;
  bindingCurrent: boolean;
  channel: ReturnType<typeof safeCompanionChannelDiagnostic>;
}

interface Options {
  active: () => Connection | null;
  connect: (controls: CallControls, requestId?: string, onStart?: ConnectionOwner) => Promise<Connection>;
  allowsFull: () => boolean;
  record: (event: string, detail?: Record<string, unknown>) => void;
  recovery: { retryAfterMs(): Promise<number> };
  timers: Pick<typeof globalThis, 'setTimeout' | 'clearTimeout'>;
  scheduleStable: (bound: Connection) => void;
  now: () => number;
}

type Facade = Omit<CompanionSocket, 'readyState' | 'onclose' | 'close'> & {
  readyState: number;
  onclose: ((event?: { code: number }) => void) | null;
  close: (code?: number, reason?: string) => void;
};
type ParameterControls = { context: ParameterContext; signal?: AbortSignal };
type ConfigRequest = Parameters<ConfigOptions['http']['fetchConfig']>[0];
type ConfigResult = Awaited<ReturnType<ConfigOptions['http']['fetchConfig']>>;
type CatchupRequest = Parameters<CatchupCoordinatorOptions['rpc']>;

function configResult(value: unknown): value is ConfigResult {
  return typeof value === 'object' && value !== null && 'status' in value && typeof value.status === 'number'
    && 'etag' in value && (typeof value.etag === 'string' || value.etag === null);
}

const failure = () => new CompanionChannelError();
export const secret = (value: unknown): value is string => typeof value === 'string' && value.length > 0 && value.length <= 16_384
  && /^[\x21-\x7e]+$/u.test(value);

function diagnostic(error: unknown) {
  return typeof error === 'object' && error && 'diagnostic' in error ? error.diagnostic : undefined;
}

export function channelErrorCode(error: unknown) {
  return typeof error === 'object' && error && 'code' in error && typeof error.code === 'string' ? error.code : 'other';
}

export function createCompanionAdapters({
  active, connect, allowsFull, record, recovery, timers, scheduleStable, now,
}: Options) {
  const credentialRotation: { attempts: number; completed: number; failure: RotationFailure | null } = {
    attempts: 0, completed: 0, failure: null,
  };

  function webSocketFactory() {
    const facade: Facade = {
      readyState: 0, onopen: null, onmessage: null, onclose: null,
      onerror: null, authTicket: null, retryAfterMs: 0, close, send,
    };
    const controller = new AbortController();
    let channel: CompanionChannel | null = null, openingAbort: AbortController | null = null;
    let stopped = false, unsubscribe: (() => void) | undefined;
    function close(code?: number, reason?: string) {
      if (stopped) return;
      record('facade-close', { code: code !== undefined && Number.isInteger(code) && code >= 1000 && code <= 4999 ? code : null,
        reason: safeCompanionCloseReason(reason) });
      stopped = true; facade.readyState = 3;
      controller.abort();
      unsubscribe?.(); channel?.close();
      // A pending facade owns only the handshake it started. Another caller
      // may have established or begun the current shared connection meanwhile.
      openingAbort?.abort(); openingAbort = null;
      void recovery.retryAfterMs().then((delay) => { facade.retryAfterMs = delay; })
        .catch(() => { facade.retryAfterMs = 60_000; })
        .finally(() => facade.onclose?.({ code: 4008 }));
    }
    function send(text: string) {
      if (stopped || facade.readyState !== 1 || channel === null) throw failure();
      let message: unknown; try { message = JSON.parse(text); } catch { facade.close(); throw failure(); }
      void channel.send(message).catch(() => facade.close());
    }
    void connect({ signal: controller.signal }, undefined, owner => { openingAbort = owner; }).then((connected) => {
      if (stopped) return;
      channel = connected.channel;
      openingAbort = null;
      facade.authTicket = connected.authTicket;
      unsubscribe = channel.onMessage((message) => { if (!stopped) facade.onmessage?.({ data: JSON.stringify(message) }); });
      channel.onClose(() => facade.close());
      facade.readyState = 1;
      facade.onopen?.();
    }).catch(() => facade.close());
    return facade;
  }
  webSocketFactory.retryAfterMs = () => {
    const bound = active();
    return bound && !bound.channel.closed ? Promise.resolve(0) : recovery.retryAfterMs();
  };

  async function saveReconnectAuthTicket(credential: Credential, controls: CallControls = {}) {
    const bound = active();
    credentialRotation.attempts++;
    let phase = 'binding', cause: string | null = 'binding_unavailable';
    try {
      if (!bound) throw failure();
      cause = 'channel_closed';
      if (bound.channel.closed) throw failure();
      cause = 'account_mismatch';
      if (bound.accountId !== credential.creatorAccountId) throw failure();
      bound.rotationPending = true;
      if (bound.stableTimer !== null) timers.clearTimeout(bound.stableTimer);
      bound.stableTimer = null;
      phase = 'rpc'; cause = null;
      const params = {
        protocol_version: '2', creator_account_id: credential.creatorAccountId,
        agent_installation_id: credential.agentInstallationId, reconnect_auth_ticket: credential.authTicket,
        config_auth_ticket: credential.configAuthTicket, storage_bootstrap: bound.storageBootstrap,
      };
      const deadline = performance.now() + 10_000;
      let rotated;
      for (;;) {
        controls.signal?.throwIfAborted(); controls.assertCurrent?.();
        if (active() !== bound || bound.channel.closed) throw failure();
        try {
          rotated = await bound.channel.rpc('agent.storage.rotate', params, controls);
          break;
        } catch (error) {
          // Local capacity refusal happens before the request is sent.
          if (channelErrorCode(error) !== 'companion_session_refused'
            || safeCompanionChannelDiagnostic(diagnostic(error))?.cause !== 'rpc_capacity'
            || performance.now() >= deadline) throw error;
          await new Promise<void>(resolve => timers.setTimeout(resolve, 25));
          if (performance.now() >= deadline) throw error;
        }
      }
      phase = 'response'; cause = 'rotation_response_invalid';
      if (!exact(rotated, ['schema', 'storage_bootstrap'])
        || rotated.schema !== 'ofca-extension-storage-rotation/v1' || !secret(rotated.storage_bootstrap)) throw failure();
      phase = 'commit'; cause = 'binding_changed';
      if (active() !== bound) throw failure();
      bound.storageBootstrap = rotated.storage_bootstrap;
      bound.rotationPending = false;
      bound.openedAt = now();
      scheduleStable(bound);
      credentialRotation.completed++;
    } catch (error) {
      const code = channelErrorCode(error);
      const name = typeof error === 'object' && error && 'name' in error && typeof error.name === 'string' ? error.name : 'other';
      credentialRotation.failure = {
        phase,
        cause: cause ?? (['session_request_refused', 'companion_session_refused', 'companion_recovery_backoff',
          'unknown_method'].includes(code) ? code : 'other'),
        errorName: ['Error', 'TypeError', 'CompanionChannelError', 'AbortError', 'TimeoutError',
          'InvalidStateError', 'QuotaExceededError', 'TransactionInactiveError'].includes(name) ? name : 'other',
        signalAborted: controls.signal?.aborted === true,
        channelClosed: bound?.channel.closed ?? null,
        bindingCurrent: bound !== null && active() === bound,
        channel: safeCompanionChannelDiagnostic(diagnostic(error) ?? bound?.channel.closeDiagnostic),
      };
      record('credential-rotation-failed');
      throw error;
    }
  }

  const configAdapter = {
    async resolveSigningParameters(request: ParameterRequest, { signal, context }: ParameterControls): Promise<unknown> {
      validateParameterRequest(request);
      const bound = active();
      const guard = () => {
        signal?.throwIfAborted(); context.signal?.throwIfAborted(); context.assertCurrent();
        if (!allowsFull() || !bound || active() !== bound || bound.channel.closed
          || bound.accountId !== context.creatorAccountId || bound.channel.identity.installation_id !== context.installationId) throw failure();
      };
      guard();
      if (!bound) throw failure();
      try {
        const result = await bound.channel.rpc(SIGNING_PARAMETER_METHOD, {
          operation: SIGNING_PARAMETER_METHOD, protocol_version: '2', auth_ticket: context.configAuthTicket(),
          creator_account_id: context.creatorAccountId, agent_installation_id: context.agentInstallationId, request,
        }, { signal });
        guard();
        return result;
      } catch (error) {
        guard();
        if (channelErrorCode(error) === 'unknown_method') return { schema: 'signing-parameter-resolution/v1',
          status: 'unavailable', reason: 'verification', keyset: null, catalog: null, retry_after_ms: 300_000 };
        throw error;
      }
    },
    async catchupRpc(operation: CatchupRequest[0], payload: CatchupRequest[1], controls: CallControls = {}) {
      const bound = active();
      if (!bound || bound.channel.closed || bound.accountId !== payload.creator_account_id) throw failure();
      return bound.channel.rpc(operation, payload, controls);
    },
    async fetchConfig(context: ConfigRequest) {
      const bound = active();
      if (!bound || bound.channel.closed || bound.accountId !== context.creatorAccountId) throw failure();
      const response = await bound.channel.rpc('agent.config.get', {
        operation: 'agent.config.get', protocol_version: '2', auth_ticket: context.authTicket,
        agent_installation_id: context.agentInstallationId, creator_account_id: context.creatorAccountId,
        current_etag: context.currentEtag, current_config_revision: context.currentConfigRevision,
        supported_config_schema_versions: context.supportedSchemaVersions,
      }, context);
      if (!configResult(response)) throw failure();
      return response;
    },
  };

  return { webSocketFactory, configAdapter, saveReconnectAuthTicket,
    get credentialRotation() { return structuredClone(credentialRotation); } };
}
