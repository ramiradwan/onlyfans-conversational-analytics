import { READ_ONLY_CAPABILITIES, parseAgentConfigDocumentResponse } from '../protocol/read-only.mts';
import type { AgentConfigDocumentResponse as ConfigDocument, ConfigAppliedPayload, HealthSummary } from '../protocol/types.mts';
import type { AuthoringCapability } from '../protocol/authoring-capabilities.mts';

export interface ConfigIdentity {
  agentInstallationId: string;
  appliedConfigRevision: string | null;
}

type Controls = { signal: AbortSignal; assertCurrent: () => void };
type RequiredConfig = { revision: string; digest: string | null };
type Requirement = { required_config_revision: string; digest?: string | null };
type RefreshResult =
  | { status: 'current' | 'unauthorized' | 'cancelled' }
  | { status: 'reused' | 'applied'; document: ConfigDocument }
  | { status: 'failed'; error: ConfigActivationError };

export type ConfigurationReport = Omit<ConfigAppliedPayload, 'connection_id' | 'fencing_token' | 'creator_account_id'>;
interface ConfigPersistence {
  loadAppliedConfig?(): Promise<unknown>;
  saveAppliedConfig(document: ConfigDocument, controls: Controls): Promise<unknown>;
  clearAppliedConfig?(): Promise<unknown>;
}

export interface ConfigOptions {
  signal?: AbortSignal;
  identity: ConfigIdentity;
  creatorAccountId: string;
  configAuthTicket?: string;
  http: {
    fetchConfig(input: {
      signal: AbortSignal;
      authTicket: string;
      agentInstallationId: string;
      creatorAccountId: string;
      currentEtag: string | null;
      currentConfigRevision: string | null;
      supportedSchemaVersions: readonly ['2'];
    }): Promise<{ status: number; document?: unknown; etag: string | null }>;
  };
  persistence: ConfigPersistence;
  activator?: { activate(document: ConfigDocument): void | Promise<void> };
  reportApplied?: (report: ConfigurationReport) => boolean;
  onUnauthorized?: (error: ConfigActivationError) => void;
  scheduler?: { setTimeout(handler: () => void, delay: number): number; clearTimeout(handle: number): void };
  cryptoApi?: Crypto;
  capabilities?: readonly AuthoringCapability[];
  retryBaseMs?: number;
  retryMaxMs?: number;
}

export interface ConfigPolicy {
  parse(value: unknown): ConfigDocument;
  checkFeatures?(document: ConfigDocument, capabilities: readonly AuthoringCapability[]): void;
}

const readOnlyPolicy: ConfigPolicy = { parse: parseAgentConfigDocumentResponse };
const defaultScheduler = {
  setTimeout: (handler: () => void, delay: number) => setTimeout(handler, delay),
  clearTimeout: (handle: number) => clearTimeout(handle),
};

function canonicalValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonicalValue);
  if (value !== null && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0)
        .map(([key, item]) => [key, canonicalValue(item)]),
    );
  }
  return value;
}

function failureMessage(error: unknown, fallback: string): string {
  return typeof error === 'object' && error && 'message' in error && typeof error.message === 'string'
    ? error.message : fallback;
}

export async function calculateConfigDigest(document: ConfigDocument, cryptoApi = globalThis.crypto) {
  if (!cryptoApi?.subtle) throw new Error('Web Crypto digest support is unavailable');
  const content = Object.fromEntries(
    Object.entries(document).filter(([field]) => field !== 'digest' && field !== 'etag'),
  );
  const bytes = new TextEncoder().encode(JSON.stringify(canonicalValue(content)));
  const hash = await cryptoApi.subtle.digest('SHA-256', bytes);
  const hex = [...new Uint8Array(hash)]
    .map((value) => value.toString(16).padStart(2, '0'))
    .join('');
  return `sha256:${hex}`;
}

export class ConfigActivationError extends Error {
  readonly code;
  readonly outcome;

  constructor(code: string, detail: string, outcome: 'degraded' | 'rejected' = 'rejected') {
    super(detail);
    this.name = 'ConfigActivationError';
    this.code = code;
    this.outcome = outcome;
  }
}

export class AtomicConfigActivator {
  private document: ConfigDocument | null;

  constructor(initialDocument: ConfigDocument | null = null) {
    this.document = initialDocument === null ? null : structuredClone(initialDocument);
  }

  activate(document: ConfigDocument) {
    this.document = structuredClone(document);
    return Promise.resolve();
  }

  current() {
    return this.document === null ? null : structuredClone(this.document);
  }
}

interface ValidationContext {
  creatorAccountId: string;
  expectedRevision: string | null;
  expectedDigest: string | null;
  responseEtag: string | null;
  capabilities: readonly AuthoringCapability[];
  cryptoApi: Crypto;
}

async function validateDocument(document: unknown, context: ValidationContext, policy: ConfigPolicy) {
  const schema = document && typeof document === 'object' && 'config_schema_version' in document
    ? document.config_schema_version : undefined;
  if (schema !== '2') {
    throw new ConfigActivationError(
      'unsupported_schema',
      `Unsupported configuration schema ${String(schema)}`,
    );
  }

  let parsed: ConfigDocument;
  try {
    parsed = policy.parse(structuredClone(document));
  } catch (error) {
    throw new ConfigActivationError(
      'invalid_document',
      failureMessage(error, 'Configuration document failed protocol validation'),
    );
  }
  if (parsed.creator_account_id !== context.creatorAccountId) {
    throw new ConfigActivationError(
      'identity_mismatch',
      'Configuration creator account does not match the Agent binding',
    );
  }
  if (
    context.expectedRevision !== null
    && parsed.config_revision !== context.expectedRevision
  ) {
    throw new ConfigActivationError(
      'revision_mismatch',
      'Configuration revision does not match the required revision',
    );
  }
  if (context.expectedDigest !== null && parsed.digest !== context.expectedDigest) {
    throw new ConfigActivationError(
      'signaled_digest_mismatch',
      'Configuration digest does not match config.available',
    );
  }
  if (
    context.responseEtag !== null
    && context.responseEtag.replace(/^W\//, '').replaceAll('"', '') !== parsed.etag
  ) {
    throw new ConfigActivationError(
      'etag_mismatch',
      'Configuration response ETag does not match the document',
    );
  }
  const digest = await calculateConfigDigest(parsed, context.cryptoApi);
  if (digest !== parsed.digest) {
    throw new ConfigActivationError(
      'digest_mismatch',
      'Configuration content digest verification failed',
    );
  }
  for (const rule of parsed.capture_policy.rules) {
    if (
      !rule.url_pattern.startsWith('/')
      || rule.url_pattern.includes('://')
      || /[\u0000-\u001f]/.test(rule.url_pattern)
    ) {
      throw new ConfigActivationError(
        'unsafe_capture_pattern',
        'Configuration contains an unsafe capture URL pattern',
      );
    }
  }
  const enabledCaptureResources = new Set(
    parsed.capture_policy.rules
      .filter((rule) => rule.enabled)
      .map((rule) => rule.resource),
  );
  if (
    parsed.history_acquisition.enabled
    && (
      parsed.history_acquisition.consent_revision === null
      || parsed.history_acquisition.authorized_platform_creator_id === null
    )
  ) {
    throw new ConfigActivationError(
      'history_authorization_missing',
      'Enabled history acquisition requires consent and an authorized platform creator identity',
    );
  }
  if (
    enabledCaptureResources.has('messages')
    && !enabledCaptureResources.has('chats')
  ) {
    throw new ConfigActivationError(
      'unsafe_capture_policy',
      'Enabled message capture requires enabled chat capture',
    );
  }
  const resourceCapabilities = {
    chats: 'capture.chats',
    messages: 'capture.messages',
    presence: 'capture.presence',
  } as const;
  for (const rule of parsed.capture_policy.rules) {
    if (
      rule.enabled
      && !context.capabilities.includes(resourceCapabilities[rule.resource])
    ) {
      throw new ConfigActivationError(
        'unsupported_capability',
        `Configuration requires unsupported capability ${resourceCapabilities[rule.resource]}`,
      );
    }
  }
  policy.checkFeatures?.(parsed, context.capabilities);
  if (parsed.history_acquisition.enabled && !context.capabilities.includes('history.sync')) {
    throw new ConfigActivationError(
      'unsupported_capability',
      'Configuration requires unsupported capability history.sync',
    );
  }
  return parsed;
}

async function bundledSafeDocument(creatorAccountId: string, cryptoApi: Crypto) {
  const document: ConfigDocument = {
    operation: 'agent.config.document',
    protocol_version: '2',
    creator_account_id: creatorAccountId,
    config_revision: 'bundled-safe-2',
    config_schema_version: '2',
    digest: `sha256:${'0'.repeat(64)}`,
    etag: 'bundled-safe-2',
    issued_at: '2026-07-18T00:00:00Z',
    capture_policy: {
      observation_interval_seconds: 30,
      rules: [
        {
          resource: 'messages',
          url_pattern: '/api2/v2/chats/*/messages',
          enabled: false,
        },
      ],
    },
    command_policy: {
      allowed_actions: [],
      max_text_length: 1,
      require_idempotency: true,
    },
    history_acquisition: {
      enabled: false,
      consent_revision: null,
      authorized_platform_creator_id: null,
      recent_window_days: 30,
      page_size: 50,
      pages_per_wake: 2,
      request_interval_ms: 1_000,
      retry_limit: 3,
    },
  };
  document.digest = await calculateConfigDigest(document, cryptoApi);
  return document;
}

export class ReadOnlyAgentConfigClient {
  readonly signal;
  sessionAbort: AbortController;
  readonly identity;
  readonly creatorAccountId;
  configAuthTicket: string | null;
  authorizationEpoch: number;
  readonly http;
  readonly persistence;
  readonly activator;
  readonly reportApplied;
  readonly onUnauthorized;
  readonly scheduler;
  readonly cryptoApi;
  readonly supportedSchemaVersions;
  readonly capabilities;
  readonly retryBaseMs;
  readonly retryMaxMs;
  activeDocument: ConfigDocument | null;
  lastFailure: ConfigActivationError | null;
  required: RequiredConfig | null;
  refreshPromise: Promise<RefreshResult> | null;
  retryTimer: number | null;
  retryAttempt: number;

  private readonly policy;

  constructor(options: ConfigOptions, policy: ConfigPolicy = readOnlyPolicy) {
    this.policy = policy;
    this.signal = options.signal ?? null;
    this.sessionAbort = new AbortController();
    this.signal?.addEventListener('abort', () => this.clearSessionAuthorization(), { once: true });
    this.identity = options.identity;
    this.creatorAccountId = options.creatorAccountId;
    this.configAuthTicket = options.configAuthTicket ?? null;
    this.authorizationEpoch = 0;
    this.http = options.http;
    this.persistence = options.persistence;
    this.activator = options.activator ?? new AtomicConfigActivator();
    this.reportApplied = options.reportApplied ?? (() => false);
    this.onUnauthorized = options.onUnauthorized ?? (() => {});
    this.scheduler = options.scheduler ?? defaultScheduler;
    this.cryptoApi = options.cryptoApi ?? globalThis.crypto;
    this.supportedSchemaVersions = ['2'] as const;
    this.capabilities = options.capabilities ?? READ_ONLY_CAPABILITIES;
    this.retryBaseMs = options.retryBaseMs ?? 1_000;
    this.retryMaxMs = options.retryMaxMs ?? 30_000;
    this.activeDocument = null;
    this.lastFailure = null;
    this.required = null;
    this.refreshPromise = null;
    this.retryTimer = null;
    this.retryAttempt = 0;
  }

  async initialize() {
    this.signal?.throwIfAborted();
    const saved = await this.persistence.loadAppliedConfig?.();
    if (saved !== null && saved !== undefined) {
      try {
        const validated = await validateDocument(saved, {
          creatorAccountId: this.creatorAccountId,
          expectedRevision: null,
          expectedDigest: null,
          responseEtag: null,
          capabilities: this.capabilities,
          cryptoApi: this.cryptoApi,
        }, this.policy);
        this.signal?.throwIfAborted();
        await this.activator.activate(validated);
        this.signal?.throwIfAborted();
        this.activeDocument = structuredClone(validated);
        this.identity.appliedConfigRevision = validated.config_revision;
        this.lastFailure = null;
        return { source: 'persisted', document: structuredClone(validated) };
      } catch (error) {
        this.lastFailure = error instanceof ConfigActivationError ? error
          : new ConfigActivationError('invalid_document', failureMessage(error, 'Invalid saved configuration'));
        this.identity.appliedConfigRevision = null;
      }
    }
    if (this.identity.appliedConfigRevision !== null) {
      this.lastFailure = new ConfigActivationError(
        'missing_persisted_config',
        'Applied configuration revision has no validated persisted document',
        'degraded',
      );
    }
    this.identity.appliedConfigRevision = null;
    await this.persistence.clearAppliedConfig?.();
    const bundled = await bundledSafeDocument(
      this.creatorAccountId,
      this.cryptoApi,
    );
    this.signal?.throwIfAborted();
    await this.activator.activate(bundled);
    this.signal?.throwIfAborted();
    this.activeDocument = structuredClone(bundled);
    return { source: 'bundled', document: structuredClone(bundled) };
  }

  healthSummary(): HealthSummary {
    return this.lastFailure === null
      ? { status: 'healthy', detail: null }
      : { status: 'degraded', detail: this.lastFailure.message };
  }

  bindSessionAuthorization(configAuthTicket: string, requiredRevision: string) {
    if (typeof configAuthTicket !== 'string' || configAuthTicket.length === 0) {
      throw new Error('A session-issued configuration authorization ticket is required');
    }
    this.sessionAbort.abort(new Error('session_authorization_changed'));
    this.sessionAbort = new AbortController();
    this.configAuthTicket = configAuthTicket;
    this.required = { revision: requiredRevision, digest: null };
    this.authorizationEpoch += 1;
    this.#clearRetry();
  }

  clearSessionAuthorization() {
    this.sessionAbort.abort(new Error('session_authorization_changed'));
    this.configAuthTicket = null;
    this.authorizationEpoch += 1;
    this.#clearRetry();
  }

  async requireConfig(requirement: Requirement, options: { force?: boolean } = {}): Promise<RefreshResult> {
    this.required = {
      revision: requirement.required_config_revision,
      digest: requirement.digest ?? null,
    };
    const force = options.force ?? false;
    if (
      !force
      && this.identity.appliedConfigRevision === this.required.revision
    ) {
      return { status: 'current' };
    }
    if (this.refreshPromise !== null) {
      const pendingResult = await this.refreshPromise;
      if (
        !['unauthorized', 'cancelled'].includes(pendingResult.status)
        && this.identity.appliedConfigRevision !== this.required.revision
      ) {
        return this.requireConfig(
          {
            required_config_revision: this.required.revision,
            digest: this.required.digest,
          },
          { force: true },
        );
      }
      return pendingResult;
    }

    const targetRevision = this.required.revision;
    this.refreshPromise = this.#refresh(this.required);
    let result;
    try {
      result = await this.refreshPromise;
    } finally {
      this.refreshPromise = null;
    }
    if (
      !['unauthorized', 'cancelled'].includes(result.status)
      && this.required.revision !== targetRevision
    ) {
      return this.requireConfig(
        {
          required_config_revision: this.required.revision,
          digest: this.required.digest,
        },
        { force: true },
      );
    }
    return result;
  }

  async #refresh(required: RequiredConfig): Promise<RefreshResult> {
    const authTicket = this.configAuthTicket;
    const authorizationEpoch = this.authorizationEpoch;
    const signal = this.signal === null ? this.sessionAbort.signal
      : AbortSignal.any([this.signal, this.sessionAbort.signal]);
    const assertCurrent = () => {
      signal.throwIfAborted();
      if (authorizationEpoch !== this.authorizationEpoch || authTicket !== this.configAuthTicket) {
        throw new Error('session_authorization_changed');
      }
    };
    try {
      assertCurrent();
      if (authTicket === null) {
        throw new ConfigActivationError(
          'missing_session_authorization',
          'Agent configuration requires a bound Brain session',
          'degraded',
        );
      }
      const result = await this.http.fetchConfig({
        signal,
        authTicket,
        agentInstallationId: this.identity.agentInstallationId,
        creatorAccountId: this.creatorAccountId,
        currentEtag: this.activeDocument?.etag ?? null,
        currentConfigRevision: this.identity.appliedConfigRevision,
        supportedSchemaVersions: this.supportedSchemaVersions,
      });
      if (
        authorizationEpoch !== this.authorizationEpoch
        || authTicket !== this.configAuthTicket
      ) {
        throw new ConfigActivationError(
          'session_authorization_changed',
          'Brain session changed while configuration was being fetched',
          'degraded',
        );
      }
      if (result.status === 401 || result.status === 403) {
        const error = new ConfigActivationError(
          'unauthorized',
          'Brain rejected Agent configuration authentication',
          'degraded',
        );
        this.lastFailure = error;
        this.onUnauthorized(error);
        this.#reportFailure(error);
        return { status: 'unauthorized' };
      }
      if (result.status >= 500) {
        throw new ConfigActivationError(
          'server_error',
          `Brain configuration fetch failed with HTTP ${result.status}`,
          'degraded',
        );
      }
      let candidate: unknown;
      if (result.status === 304) {
        if (this.activeDocument === null) {
          throw new ConfigActivationError(
            'invalid_304',
            'Brain returned 304 without a validated cached configuration',
          );
        }
        candidate = this.activeDocument;
      } else if (result.status === 200) {
        candidate = result.document;
      } else {
        throw new ConfigActivationError(
          'unexpected_status',
          `Unexpected configuration response status ${result.status}`,
          'degraded',
        );
      }
      const validated = await validateDocument(candidate, {
        creatorAccountId: this.creatorAccountId,
        expectedRevision: required.revision,
        expectedDigest: required.digest,
        responseEtag: result.etag,
        capabilities: this.capabilities,
        cryptoApi: this.cryptoApi,
      }, this.policy);
      assertCurrent();
      await this.#activate(validated, { signal, assertCurrent });
      return {
        status: result.status === 304 ? 'reused' : 'applied',
        document: structuredClone(validated),
      };
    } catch (error) {
      if (signal.aborted || authorizationEpoch !== this.authorizationEpoch) return { status: 'cancelled' };
      const failure =
        error instanceof ConfigActivationError
          ? error
          : new ConfigActivationError(
              error && typeof error === 'object' && 'code' in error && typeof error.code === 'string' ? error.code : 'fetch_failed',
              failureMessage(error, 'Configuration fetch failed'),
              'degraded',
            );
      this.lastFailure = failure;
      this.#reportFailure(failure);
      this.#scheduleRetry();
      return { status: 'failed', error: failure };
    }
  }

  async #activate(document: ConfigDocument, controls: Controls) {
    controls.assertCurrent();
    const previous = this.activeDocument === null
      ? null
      : structuredClone(this.activeDocument);
    await this.activator.activate(document);
    try {
      controls.assertCurrent();
      await this.persistence.saveAppliedConfig(document, controls);
      controls.assertCurrent();
    } catch (error) {
      if (previous !== null) await this.activator.activate(previous);
      throw new ConfigActivationError(
        'persistence_failed',
        failureMessage(error, 'Could not persist the activated configuration'),
        'degraded',
      );
    }
    controls.assertCurrent();
    this.activeDocument = structuredClone(document);
    this.identity.appliedConfigRevision = document.config_revision;
    this.lastFailure = null;
    this.retryAttempt = 0;
    this.#clearRetry();
    this.reportApplied({
      config_revision: document.config_revision,
      digest: document.digest,
      outcome: 'applied',
      capabilities: this.#capabilityStatus('active', null),
    });
  }

  #reportFailure(error: ConfigActivationError) {
    if (this.activeDocument === null) return;
    this.reportApplied({
      config_revision: this.activeDocument.config_revision,
      digest: this.activeDocument.digest,
      outcome: error.outcome,
      capabilities: this.#capabilityStatus('degraded', error.message),
    });
  }

  #capabilityStatus(status: 'active' | 'degraded', detail: string | null) {
    return this.capabilities.map((capability) => ({
      capability,
      status,
      detail,
    }));
  }

  #scheduleRetry() {
    if (
      this.signal?.aborted
      || this.retryTimer !== null
      || this.required === null
      || this.configAuthTicket === null
    ) return;
    const delay = Math.min(
      this.retryMaxMs,
      this.retryBaseMs * 2 ** this.retryAttempt,
    );
    this.retryAttempt += 1;
    this.retryTimer = this.scheduler.setTimeout(() => {
      this.retryTimer = null;
      if (!this.required) return;
      void this.requireConfig(
        {
          required_config_revision: this.required.revision,
          digest: this.required.digest,
        },
        { force: true },
      );
    }, delay);
  }

  #clearRetry() {
    if (this.retryTimer !== null) this.scheduler.clearTimeout(this.retryTimer);
    this.retryTimer = null;
  }
}
