import { prepareSigningDependency } from '../runtime/signing-parameters.mts';
import { abortError, awaitWithAbort, notifyHistoryStateChanged } from './acquisition-lifecycle.mts';
import { AcquisitionAllowance } from './acquisition-allowance.mts';
import { historyReadOptions, messagePageCursor } from './history-page.mts';
import { MAX_PAGE_LIMIT, MAX_CURSOR_LENGTH, SAFE_CURSOR, SIGNING_FAILURE_CODES,
  SIGNING_VALIDATION_CODES, publicSigningError } from 'local-authenticated-read-connector/browser-signing';
import {
  normalizeSignerConversation,
  normalizeSignerMessagePage,
} from './read-only-signer-normalization.mts';

import type { HistoryReadResult, ReadResult, PublicResponseSummary } from 'local-authenticated-read-connector/browser-signing';
import type { CoverageEvidence, RawChat } from '../protocol/read-only-validation.mts';
import type { DurableIngestOutbox } from './read-only-durable-outbox.mts';
import type { CommitPageOptions } from './ingestion-types.mts';
import type {
  AcquisitionConfig, AcquisitionRead, AcquisitionSession, AcquisitionSigner, ConversationJob, EnabledPolicy,
  HistoryStatus, InventoryJob, SigningDependencyJob,
} from './acquisition-types.mts';

export interface HistoryCoordinatorOptions {
  outbox: Pick<DurableIngestOutbox, 'commitPage' | 'saveHistoryJob' | 'historyJob' | 'historyJobsPage' | 'refusedVersion'
    | 'historyConversationJobsPage' | 'chatsOutsideHistoryGeneration' | 'identityState' | 'updateAcquisitionState'
    | 'removeReplacedReadings'>;
  signer: AcquisitionSigner;
  extensionVersion?: string;
  configuration: () => AcquisitionConfig | null;
  session: () => AcquisitionSession | null;
  idFactory?: () => string;
  now?: () => string;
  delay?: (ms: number, signal: AbortSignal) => Promise<void>;
  clock?: () => number;
  setTimeoutImpl?: (handler: () => void, delayMs: number) => number;
  clearTimeoutImpl?: (handle: number) => void;
  runDeadlineMs?: number;
  onStateChanged?: (() => unknown) | undefined;
  onPageCommitted?: () => unknown;
}

interface Authorization {
  document: AcquisitionConfig;
  policy: EnabledPolicy;
  session: AcquisitionSession;
}

type HistoryPageJob = InventoryJob | ConversationJob;
type AuthorizedJob = HistoryPageJob | SigningDependencyJob;
type Page = Pick<CommitPageOptions, 'changes' | 'evidence' | 'nextCursor' | 'boundary' | 'jobPatch' | 'spawnJobs'>;
type Failure = { authorization: string; code: HistoryStatus };
type WakeResult = {
  status: 'current' | 'deferred' | 'disabled' | 'dependency_wait' | 'paused' | 'progressed' | 'stopped';
  pages: number;
};

const CONTRADICTIONS = new Set(['identity_conflict', 'material_conflict', 'evidence_conflict', 'tombstone_revive', 'history_job_conflict']);
const MAX_RETRY_DELAY_MS = 3_600_000;
const HISTORY_JOB_PAGE_SIZE = 500;
// Consumer policy bounds the whole acquisition wake, including signer bootstrap
// and proof migration. It is shorter than the signer's full worst-case budget.
const HISTORY_RUN_DEADLINE_MS = 20_000;
const DEADLINE_ERRORS = new WeakSet<Error>();

function deadlineError() {
  const error = Object.assign(abortError('History acquisition run exceeded its signer deadline'), {
    code: 'history_run_deadline',
  });
  DEADLINE_ERRORS.add(error);
  return error;
}

function isAbort(error: unknown, signal: AbortSignal | undefined) {
  return signal?.aborted === true || publicSigningError(error).failure_code === 'aborted';
}

function isDeadlineAbort(signal: AbortSignal) {
  const reason: unknown = signal.reason;
  return reason instanceof Error && DEADLINE_ERRORS.has(reason);
}

class RateLimitedError extends Error {
  readonly code = 'rate_limited';
  readonly retryAfterMs: number | null;

  constructor(retryAfterMs: number | null) {
    super('Signer history read was rate limited');
    this.retryAfterMs = retryAfterMs !== null && Number.isSafeInteger(retryAfterMs) && retryAfterMs >= 0
      ? Math.min(MAX_RETRY_DELAY_MS, retryAfterMs) : null;
  }
}

const SIGNER_FAILURES = new Set(SIGNING_FAILURE_CODES);
const SIGNER_VALIDATIONS = new Set(SIGNING_VALIDATION_CODES);
const LOCAL_FAILURES = new Set(['invalid_signer_page', 'missing_head', 'cursor_repeated', 'invalid_entity',
  'invalid_change', 'identity_conflict', 'tombstone_revive', 'material_conflict', 'history_job_conflict', 'evidence_conflict', 'identity_required', 'history_authorization_unbound']);

// Failure codes that mean the creator must re-establish authority rather than
// wait. Unsupported revisions have one bounded update status; other failures stay generic.
const IDENTITY_FAILURE_CODES = new Set([
  'identity_required',
  'history_authorization_unbound',
  'account_mismatch',
]);

function publicHistoryFailure(code: string): HistoryStatus {
  return IDENTITY_FAILURE_CODES.has(code) ? 'identity_required'
    : code === 'operator_paused' ? 'operator_paused'
    : ['parameter_engine_unsupported', 'packaged_rule_invalid'].includes(code) ? 'software_update_required'
    : ['parameters_pending', 'parameters_unavailable', 'parameter_publication_rejected', 'parameter_publication_expired'].includes(code) ? 'history_dependency_wait'
    : code === 'unsupported_revision' ? 'unsupported_revision' : 'history_unavailable';
}

/**
 * Projects a durable history job onto the bounded failure states the extension can
 * explain to the creator. Internal failure codes stay internal.
 */
function jobFailureCode(job: InventoryJob | undefined) {
  if (job === undefined || job === null) return null;
  const terminal = job.phase === 'failed'
    || (job.phase === 'closed' && job.boundary !== 'inventory_end');
  if (!terminal || typeof job.last_error_code !== 'string') return null;
  return publicHistoryFailure(job.last_error_code);
}

/** Rediscovery continues the bounded delay of the failed page and doubles it for each unfinished list in a row. */
function rediscoveryDelayMs(job: InventoryJob, authorization: Authorization) {
  const retries = Math.max(1, job.retry_count ?? 1) + (job.unfinished_before ?? 0);
  return Math.min(
    MAX_RETRY_DELAY_MS,
    Math.max(1_000, authorization.policy.request_interval_ms) * 2 ** (retries - 1),
  );
}

function localCode(error: unknown) {
  try {
    const code = error && typeof error === 'object' && 'code' in error ? error.code : null;
    return typeof code === 'string' && LOCAL_FAILURES.has(code) ? code : null;
  } catch { return null; }
}

function localFailure(code: string) {
  return Object.assign(new Error('History acquisition rejected invalid page state'), { code });
}

class SignerReadFailure extends Error {
  readonly code: string;
  readonly gone: boolean;
  readonly validationError: string | null;

  constructor(response?: PublicResponseSummary) {
    super('Signer history read failed');
    this.gone = response?.status === 404 || response?.status === 410;
    this.code = response?.failure_code && SIGNER_FAILURES.has(response.failure_code) ? response.failure_code : 'signing_failed';
    this.validationError = response?.validation_error && SIGNER_VALIDATIONS.has(response.validation_error) ? response.validation_error : null;
  }
}

type ProviderResult = ReadResult | HistoryReadResult;

function assertSuccess(result: ProviderResult): asserts result is Extract<ProviderResult, { success: true }> {
  if (result?.response?.status === 429) throw new RateLimitedError(result.response.retry_after_ms);
  if (result?.success !== true) throw new SignerReadFailure(result?.response);
}

function assertPage(result: ProviderResult, operation: 'conversations' | 'message-page', pageSize: number) {
  assertSuccess(result);
  const terminalBoundary = operation === 'conversations' ? 'inventory_end' : 'history_start';
  if (result.operation !== operation || !result.data || Array.isArray(result.data)
    || !Array.isArray(result.data.items) || result.data.items.length > pageSize
    || (result.data.continuation !== null && (typeof result.data.continuation !== 'string'
      || result.data.continuation.length === 0 || result.data.continuation.length > MAX_CURSOR_LENGTH
      || !SAFE_CURSOR.test(result.data.continuation)))
    || Object.keys(result.data).length !== 3
    || Object.keys(result.data).some((key) => !['items', 'continuation', 'boundary'].includes(key))
    || (result.data.continuation === null ? result.data.boundary !== terminalBoundary : result.data.boundary !== null)
  ) throw localFailure('invalid_signer_page');
  // Sparse arrays are not pages, even when an injected provider bypasses the package parser.
  for (let index = 0; index < result.data.items.length; index += 1) {
    if (!Object.hasOwn(result.data.items, index)) throw localFailure('invalid_signer_page');
  }
  return result.data;
}

function authorizationIdentity({ document, session, policy }: Authorization) {
  return JSON.stringify({
    creator_account_id: document.creator_account_id,
    config_revision: document.config_revision,
    consent_revision: policy.consent_revision,
    authorized_platform_creator_id: policy.authorized_platform_creator_id,
    session_creator_account_id: session.creator_account_id,
    session_connection_id: session.connection_id ?? null,
    session_fencing_token: session.fencing_token ?? null,
    session_agent_stream_id: session.agent_stream_id ?? null,
    applied_config_revision: session.applied_config_revision,
  });
}

function newerInventory(current: InventoryJob | undefined, candidate: InventoryJob) {
  if (current === undefined) return candidate;
  const byAsOf = String(candidate.as_of ?? '').localeCompare(String(current.as_of ?? ''));
  if (byAsOf !== 0) return byAsOf > 0 ? candidate : current;
  return String(candidate.job_id).localeCompare(String(current.job_id)) > 0
    ? candidate
    : current;
}

function recentFirst(left: ConversationJob, right: ConversationJob) {
  if (Boolean(left.recent_priority) !== Boolean(right.recent_priority)) {
    return left.recent_priority ? -1 : 1;
  }
  const activity = String(right.last_activity_at ?? '').localeCompare(
    String(left.last_activity_at ?? ''),
  );
  if (activity !== 0) return activity;
  return String(left.conversation_id).localeCompare(String(right.conversation_id));
}

function earlier(left: string | null, right: string | null) {
  if (left === null) return right;
  if (right === null) return left;
  return Date.parse(left) <= Date.parse(right) ? left : right;
}

function assertPlatformBinding(job: AuthorizedJob, policy: EnabledPolicy) {
  if (typeof job.authorized_platform_creator_id !== 'string'
    || job.authorized_platform_creator_id.length === 0) {
    throw localFailure('history_authorization_unbound');
  }
  if (job.authorized_platform_creator_id !== policy.authorized_platform_creator_id) {
    throw Object.assign(new Error('Stored history belongs to another authorized platform creator'), { code: 'account_mismatch' });
  }
}

export async function latestInventories(
  outbox: Pick<DurableIngestOutbox, 'historyJobsPage' | 'identityState'>, policy: EnabledPolicy,
  assertCurrent: (job?: InventoryJob) => void,
) {
  let afterJobId: string | null = null;
  const lists: InventoryJob[] = [];
  let open: InventoryJob | undefined;
  let closed: InventoryJob | undefined;
  while (true) {
    const page = await outbox.historyJobsPage(afterJobId, HISTORY_JOB_PAGE_SIZE);
    assertCurrent();
    for (const job of page) {
      if (job.kind !== 'inventory') continue;
      // A prior partition must never silently adopt a new platform mapping.
      // Legacy jobs without this durable binding need an explicit migration.
      assertPlatformBinding(job, policy);
      lists.push(job);
      if (job.authorization_revision !== policy.consent_revision
        || job.account_epoch !== outbox.identityState().account_epoch) continue;
      assertCurrent(job);
      if (job.phase === 'closed') closed = newerInventory(closed, job);
      else open = newerInventory(open, job);
    }
    if (page.length < HISTORY_JOB_PAGE_SIZE) return { lists, open, closed };
    const nextAfter = page.at(-1)?.job_id;
    if (typeof nextAfter !== 'string' || nextAfter === afterJobId) {
      throw new Error('History job page cursor did not advance');
    }
    afterJobId = nextAfter;
  }
}

export function conversationJob(job: InventoryJob, chat: Pick<RawChat, 'chat_id' | 'platform_user_id' | 'updated_at'>, leaseToken: string): ConversationJob {
  const { chat_id: conversationId, platform_user_id: counterparty_id, updated_at: last_activity_at } = chat;
  const recent_priority = last_activity_at !== null && Date.parse(last_activity_at) >= Date.parse(job.as_of) - job.recent_window_days * 86_400_000;
  return {
    job_id: `${job.generation_id}:conversation:${conversationId}`,
    generation_id: job.generation_id,
    kind: 'conversation',
    conversation_id: conversationId,
    counterparty_id,
    phase: 'history',
    as_of: job.as_of,
    cursor: null,
    boundary: null,
    committed_pages: 0,
    retry_count: 0,
    earliest_observed_at: null,
    head_reconciled: false,
    account_epoch: job.account_epoch,
    lease_token: leaseToken,
    creator_account_id: job.creator_account_id,
    authorization_revision: job.authorization_revision,
    authorized_platform_creator_id: job.authorized_platform_creator_id,
    last_activity_at,
    recent_priority,
  };
}

export class HistoryAcquisitionCoordinator {
  readonly outbox: HistoryCoordinatorOptions['outbox'];
  readonly extensionVersion: string;
  readonly signer: AcquisitionSigner;
  readonly allowance: AcquisitionAllowance;
  readonly configuration: HistoryCoordinatorOptions['configuration'];
  readonly session: HistoryCoordinatorOptions['session'];
  readonly idFactory: () => string;
  readonly now: () => string;
  readonly delay: (ms: number, signal: AbortSignal) => Promise<void>;
  readonly clock: () => number;
  readonly setTimeoutImpl: (handler: () => void, delayMs: number) => number;
  readonly clearTimeoutImpl: (handle: number) => void;
  readonly runDeadlineMs: number;
  readonly onStateChanged: () => unknown;
  readonly onPageCommitted: () => unknown;
  readonly leaseToken: string;
  running: Promise<WakeResult> | null = null;
  runController: AbortController | null = null;
  runAuthorizationIdentity: string | null = null;
  nextRunAttempt = 0;
  activeRunAttempt: number | null = null;
  activeDeadlineAt: number | null = null;
  stopped = false;
  policyPaused = false;
  // Bound backoff so a persistent failure cannot refresh the tab on every wake.
  backoffUntil = 0;
  failureStreak = 0;
  // The newest durable inventory job is projected again on every wake.
  lastFailureCode: HistoryStatus | null = null;
  lastFailureAuthorization: string | null = null;
  bootstrapFailure: Failure | null = null;
  lastParameterFailure: Failure | null = null;

  constructor({
    outbox,
    signer,
    extensionVersion = 'development',
    configuration,
    session,
    idFactory = () => crypto.randomUUID(),
    now = () => new Date().toISOString(),
    delay = (milliseconds) => new Promise<void>((resolve) => setTimeout(resolve, milliseconds)),
    clock = () => Date.now(),
    // Wrapped rather than referenced: a bare global timer function invoked as a
    // property of this coordinator carries the wrong receiver and is rejected.
    setTimeoutImpl = (handler, delayMs) => setTimeout(handler, delayMs),
    clearTimeoutImpl = (handle) => clearTimeout(handle),
    runDeadlineMs = HISTORY_RUN_DEADLINE_MS,
    onStateChanged = () => {},
    onPageCommitted = () => {},
  }: HistoryCoordinatorOptions) {
    if (
      !outbox?.commitPage
      || !outbox?.saveHistoryJob
      || !outbox?.historyJob
      || !outbox?.historyJobsPage
      || !outbox?.historyConversationJobsPage
      || !outbox?.chatsOutsideHistoryGeneration
      || !outbox?.removeReplacedReadings
    ) {
      throw new Error('History coordinator requires the account-partitioned durable outbox');
    }
    if (!signer?.read) throw new Error('History coordinator requires a one-page signer');
    this.outbox = outbox;
    this.allowance = new AcquisitionAllowance({ outbox, clock });
    this.signer = signer;
    this.extensionVersion = extensionVersion;
    this.configuration = configuration;
    this.session = session;
    this.idFactory = idFactory;
    this.now = now;
    this.delay = delay;
    this.clock = clock;
    this.setTimeoutImpl = setTimeoutImpl;
    this.clearTimeoutImpl = clearTimeoutImpl;
    this.runDeadlineMs = runDeadlineMs;
    this.onStateChanged = onStateChanged;
    this.onPageCommitted = onPageCommitted;
    this.leaseToken = idFactory();
  }

  /** Current bootstrap or durable job failure, without signing diagnostics. */
  historyErrorCode() {
    const authorization = this.#authorization();
    if (authorization !== null && this.signer.paused) return 'operator_paused';
    if (authorization !== null && this.lastParameterFailure?.authorization === authorizationIdentity(authorization)) {
      return this.lastParameterFailure.code;
    }
    if (authorization !== null
      && this.bootstrapFailure?.authorization === authorizationIdentity(authorization)) {
      return this.bootstrapFailure.code;
    }
    return authorization !== null && this.lastFailureAuthorization === authorizationIdentity(authorization)
      ? this.lastFailureCode : null;
  }

  // Only an explicit policy transition can reopen an existing provider.
  // Consent suspension retires this coordinator and requires a fresh runtime.
  syncHistoryPolicy() {
    if (this.stopped) return;
    if (this.configuration()?.history_acquisition?.enabled === false) {
      if (!this.policyPaused) {
        this.policyPaused = true;
        void this.cancelCurrent(Object.assign(abortError('History paused'), { code: 'operator_paused' }));
        this.signer.pause?.();
      }
    } else if (this.policyPaused && this.#authorization() !== null) {
      this.signer.resume?.();
      this.policyPaused = false;
    }
  }

  wake(): Promise<WakeResult> {
    if (this.stopped) return Promise.resolve({ status: 'stopped', pages: 0 });
    this.syncHistoryPolicy();
    const authorization = this.#authorization();
    if (authorization !== null && this.signer.paused) return Promise.resolve({ status: 'paused', pages: 0 });
    if (authorization !== null && this.running === null && this.clock() < this.backoffUntil) {
      return Promise.resolve({ status: 'deferred', pages: 0 });
    }
    const nextIdentity = authorization === null ? null : authorizationIdentity(authorization);
    if (this.running !== null) {
      if (nextIdentity !== this.runAuthorizationIdentity || publicSigningError(this.runController?.signal.reason).failure_code === 'operator_paused') {
        const staleRun = this.running;
        const staleSignal = this.runController?.signal;
        void this.cancelCurrent(abortError('History acquisition authorization changed'));
        return staleRun
          .catch((error) => {
            if (!isAbort(error, staleSignal)) throw error;
          })
          .then(() => this.wake());
      }
      return this.running;
    }
    const controller = new AbortController();
    const attempt = ++this.nextRunAttempt;
    this.runController = controller;
    this.activeRunAttempt = attempt;
    this.activeDeadlineAt = this.clock() + this.runDeadlineMs;
    this.runAuthorizationIdentity = nextIdentity;
    const deadline = this.setTimeoutImpl(() => {
      if (this.activeRunAttempt === attempt && this.runController === controller) {
        controller.abort(deadlineError());
      }
    }, this.runDeadlineMs);
    const run = this.#run(authorization, controller.signal, attempt).then(
      (result) => {
        if (result.pages > 0 || result.status === 'current') {
          this.failureStreak = 0;
          this.backoffUntil = 0;
        }
        return result;
      },
      (error) => {
        // Session loss during bootstrap is a failed attempt too. Otherwise the
        // next session can immediately repeat the same disruptive refresh.
        const code = publicSigningError(error).failure_code;
        if (code === 'operator_paused'
          || publicSigningError(controller.signal.reason).failure_code === 'operator_paused') {
          if (!controller.signal.aborted) this.signer.pause?.();
        } else if (authorization !== null && !this.stopped) {
          if (!controller.signal.aborted && ['packaged_rule_invalid', 'parameter_engine_unsupported', 'parameter_publication_expired'].includes(code)) {
            this.lastParameterFailure = { authorization: authorizationIdentity(authorization), code: publicHistoryFailure(code) };
          }
          this.failureStreak += 1;
          const ordinaryBackoff = Math.min(60_000, 3_000 * 2 ** (this.failureStreak - 1));
          this.backoffUntil = this.clock() + (error instanceof RateLimitedError
            ? Math.max(ordinaryBackoff, error.retryAfterMs ?? 0) : ordinaryBackoff);
        }
        throw error;
      },
    );
    this.running = run.finally(() => {
      this.clearTimeoutImpl(deadline);
      if (this.activeRunAttempt === attempt && this.runController === controller) {
        this.running = null;
        this.runController = null;
        this.runAuthorizationIdentity = null;
        this.activeRunAttempt = null;
        this.activeDeadlineAt = null;
      }
      notifyHistoryStateChanged(this.onStateChanged);
    });
    return this.running;
  }

  cancelCurrent(reason: unknown = abortError()) {
    if (this.runController !== null && !this.runController.signal.aborted) {
      this.runController.abort(reason);
    }
    return this.running;
  }

  stop() {
    if (this.stopped) return;
    this.stopped = true;
    void this.cancelCurrent(abortError('History acquisition coordinator stopped'));
    this.signer.pause?.();
  }

  pause() { this.stop(); }

  #authorization(): Authorization | null {
    const document = this.configuration();
    const boundSession = this.session();
    const policy = document?.history_acquisition;
    if (
      boundSession === null
      || boundSession === undefined
      || !document || document.creator_account_id !== boundSession.creator_account_id
      || document?.config_revision !== boundSession.applied_config_revision
      || policy?.enabled !== true
      || typeof policy.consent_revision !== 'string'
      || typeof policy.authorized_platform_creator_id !== 'string'
      || policy.authorized_platform_creator_id.length === 0
      || !Number.isSafeInteger(policy.page_size) || policy.page_size < 1 || policy.page_size > MAX_PAGE_LIMIT
    ) return null;
    return { document, session: boundSession, policy: { ...policy, enabled: true,
      consent_revision: policy.consent_revision, authorized_platform_creator_id: policy.authorized_platform_creator_id } };
  }

  async #run(authorization: Authorization | null, signal: AbortSignal, attempt: number): Promise<WakeResult> {
    signal.throwIfAborted();
    if (authorization === null) return { status: 'disabled', pages: 0 };
    const inventories = await latestInventories(this.outbox, authorization.policy, job => this.#assertActive(signal, authorization, job));
    this.lastFailureCode = jobFailureCode(inventories.open ?? inventories.closed);
    this.lastFailureAuthorization = authorizationIdentity(authorization);
    const closed = inventories.closed;
    let openInventory = inventories.open ?? (closed?.boundary === 'inventory_end' ? closed : undefined);
    if (!openInventory && closed && this.#deferred(closed)) {
      await this.allowance.historyPending(false);
      return { status: 'deferred', pages: 0 };
    }
    await this.outbox.removeReplacedReadings(inventories.lists, openInventory ?? closed,
      { signal, assertCurrent: () => this.#assertActive(signal, authorization) });
    if (openInventory === undefined) {
      if (this.signer.prepare) {
        const bootstrapId = 'signing:bootstrap';
        const savedBootstrap = await this.outbox.historyJob(bootstrapId);
        this.#assertActive(signal, authorization);
        const bootstrap: SigningDependencyJob = savedBootstrap?.kind === 'signing_dependency'
          && savedBootstrap.authorization_revision === authorization.policy.consent_revision
          && savedBootstrap?.account_epoch === this.outbox.identityState().account_epoch ? savedBootstrap : {
            job_id: bootstrapId, kind: 'signing_dependency',
            creator_account_id: authorization.session.creator_account_id,
            authorization_revision: authorization.policy.consent_revision,
            authorized_platform_creator_id: authorization.policy.authorized_platform_creator_id,
            account_epoch: this.outbox.identityState().account_epoch,
          };
        if (!await this.allowance.canReserve('history_list', authorization.policy.pages_per_wake)) return { status: 'deferred', pages: 0 };
        if (!await this.#parameterReady(bootstrap, authorization, signal)) return { status: 'dependency_wait', pages: 0 };
      }
      try {
        if (!await this.allowance.reserve('identity', authorization.policy.pages_per_wake)) {
          return { status: 'deferred', pages: 0 };
        }
        openInventory = await this.#startGeneration(authorization, signal, attempt, closed);
        this.bootstrapFailure = null;
      } catch (error) {
        const current = this.#authorization();
        if (current !== null && authorizationIdentity(current) === authorizationIdentity(authorization)
          && (!isAbort(error, signal) || isDeadlineAbort(signal))) {
          const projected = publicSigningError(error);
          const code = error instanceof SignerReadFailure ? error.code : localCode(error) ?? projected.failure_code;
          this.bootstrapFailure = {
            authorization: authorizationIdentity(authorization),
            code: publicHistoryFailure(code),
          };
        }
        throw error;
      }
    }

    await this.allowance.historyPending(true);
    let inspectChats = true;
    const budget = authorization.policy.pages_per_wake;
    let pages = 0;
    while (pages < budget) {
      this.#assertActive(signal, authorization);
      const inventory = await this.outbox.historyJob(openInventory.job_id);
      this.#assertActive(signal, authorization);
      if (
        inventory === null
        || inventory.kind !== 'inventory'
        || inventory.generation_id !== openInventory.generation_id
      ) throw new Error('Open history inventory job is missing or invalid');
      if (inventory.phase === 'start') {
        await this.#claimAndCommit(inventory, {
          evidence: [{
            type: 'generation.started',
            generation_id: inventory.generation_id,
            as_of: inventory.as_of,
            authorization_revision: authorization.policy.consent_revision,
          }],
          jobPatch: { phase: 'inventory' },
        }, authorization, signal);
        continue;
      }
      let lookup = false;
      if (inspectChats && inventory.boundary === 'inventory_end') {
        const missing = await this.outbox.chatsOutsideHistoryGeneration(inventory.generation_id);
        this.#assertActive(signal, authorization, inventory);
        const direct = missing.filter(chat => inventory.lookup_exhausted || chat.platform_user_id !== null);
        lookup = direct.length !== missing.length;
        if (direct.length || (!lookup && (inventory.cursor !== null || inventory.lookup_exhausted || inventory.retry_count))) {
          await this.#claimAndCommit(inventory, {
            evidence: direct.map(chat => ({ type: 'inventory.member', generation_id: inventory.generation_id, conversation_id: chat.chat_id })),
            spawnJobs: direct.map(chat => conversationJob(inventory, chat, this.leaseToken)),
            nextCursor: lookup ? inventory.cursor : null,
            jobPatch: { lookup_exhausted: false, ...(lookup ? { retry_count: inventory.retry_count, next_attempt_at: inventory.next_attempt_at ?? null } : {}) },
          }, authorization, signal);
          continue;
        }
        inspectChats = lookup;
      }
      if (inventory.phase === 'inventory' || lookup) {
        if (this.#deferred(inventory)) break;
        if (!await this.allowance.canReserve('history_list', budget)) break;
        if (!await this.#parameterReady(inventory, authorization, signal)) break;
        if (!await this.allowance.reserve('history_list', budget, { retry: (inventory.retry_count ?? 0) > 0 })) break;
        await this.#readInventoryPage(inventory, authorization, signal, attempt);
        pages += 1;
      } else {
        // The service refuses conversation evidence before the inventory has
        // ended, so a list that failed on any page closes without reading a chat.
        const frozen = inventory.boundary === 'inventory_end';
        const conversations = frozen ? await this.#conversationSummary(
          inventory.generation_id,
          authorization,
          signal,
        ) : { hasPending: false, next: undefined };
        if (conversations.next !== undefined) {
          if (await this.outbox.refusedVersion(conversations.next.conversation_id) === this.extensionVersion) {
            // Each reading reports the refusal. Only another version asks for the chat again.
            const refused = await this.#claim(conversations.next, authorization, signal);
            await this.#recordFailure(refused, localFailure('material_conflict'), authorization, signal);
            continue;
          }
          if (!await this.allowance.canReserve('history_messages', budget)) break;
          if (!await this.#parameterReady(conversations.next, authorization, signal)) break;
          if (!await this.allowance.reserve('history_messages', budget, { retry: (conversations.next.retry_count ?? 0) > 0 })) break;
          await this.#readConversationPage(conversations.next, authorization, signal, attempt);
          pages += 1;
        } else if (inventory.phase === 'closed') {
          await this.allowance.historyPending(false);
          return { status: pages ? 'progressed' : 'current', pages };
        } else if (conversations.hasPending) {
          break;
        } else {
          // A generation that never froze its inventory is still closed, so the
          // service records blocked coverage instead of an open discovery. Its
          // rediscovery waits out a bounded delay: without one, every wake
          // replaces that blocked coverage with a fresh discovering generation
          // and the desktop keeps reporting progress that is not happening.
          await this.#claimAndCommit(inventory, {
            evidence: [{
              type: 'generation.closed',
              generation_id: inventory.generation_id,
              closed_at: this.now(),
            }],
            jobPatch: {
              phase: 'closed',
              retry_count: inventory.retry_count ?? 0,
              next_attempt_at: frozen ? null : new Date(Math.max(
                this.clock() + rediscoveryDelayMs(inventory, authorization),
                Date.parse(inventory.next_attempt_at ?? '') || 0,
              )).toISOString(),
            },
          }, authorization, signal);
          if (!frozen) this.lastFailureCode = jobFailureCode({ ...inventory, phase: 'closed' });
          break;
        }
      }
      if (pages < budget && authorization.policy.request_interval_ms > 0) {
        await awaitWithAbort(
          this.delay(authorization.policy.request_interval_ms, signal),
          signal,
        );
      }
    }
    return { status: 'progressed', pages };
  }

  async #parameterReady(job: AuthorizedJob, authorization: Authorization, signal: AbortSignal) {
    this.#assertActive(signal, authorization, job);
    let wait = job.parameter_wait;
    const ready = await prepareSigningDependency({ signer: this.signer, job, signal, clock: this.clock,
      reserveProof: async () => { this.#assertActive(signal, authorization, job); return this.allowance.reserve('identity', authorization.policy.pages_per_wake, { requirePageCapacity: true }); },
      save: (next) => {
        wait = next.parameter_wait;
        return this.outbox.saveHistoryJob(next, () => this.#assertActive(signal, authorization, next),
          { signal, assertCurrent: () => this.#assertActive(signal, authorization, next) });
      },
    });
    let blocked: HistoryStatus | null = null;
    if (!ready && this.signer.blockedReason && wait !== job.parameter_wait) {
      try { blocked = await awaitWithAbort(this.signer.blockedReason(), signal); }
      catch { /* Optional status cannot override an existing dependency. */ }
      this.#assertActive(signal, authorization, job);
    }
    this.lastParameterFailure = ready ? null : {
      authorization: authorizationIdentity(authorization),
      code: blocked ?? (wait?.reason === 'parameter_engine_unsupported' ? 'software_update_required' : 'history_dependency_wait'),
    };
    return ready;
  }

  #deferred(job: HistoryPageJob) {
    if (typeof job.next_attempt_at !== 'string') return false;
    const nextAttempt = Date.parse(job.next_attempt_at);
    return Number.isFinite(nextAttempt) && nextAttempt > this.clock();
  }

  async #conversationSummary(generationId: string, authorization: Authorization, signal: AbortSignal) {
    let afterJobId: string | null = null;
    let hasPending = false;
    let next: ConversationJob | undefined;
    while (true) {
      const page = await this.outbox.historyConversationJobsPage(generationId, {
        afterJobId,
        limit: HISTORY_JOB_PAGE_SIZE,
      });
      this.#assertActive(signal, authorization);
      for (const job of page.jobs) {
        if (job.kind !== 'conversation' || job.generation_id !== generationId) {
          throw new Error('History conversation job is stored under the wrong generation');
        }
        this.#assertActive(signal, authorization, job);
        if (job.phase === 'complete' || job.refused_version === this.extensionVersion) continue;
        if (job.phase !== 'failed') hasPending = true;
        // Earlier versions stopped at the failed cursor. A delayed or upgraded
        // read has to include the newest messages missed in the meantime.
        if (job.phase === 'failed') job.cursor = null;
        if (!this.#deferred(job) && (next === undefined || recentFirst(job, next) < 0)) {
          next = job;
        }
      }
      if (page.next_after_job_id === null) return { hasPending, next };
      if (page.next_after_job_id === afterJobId) {
        throw new Error('Conversation job page cursor did not advance');
      }
      afterJobId = page.next_after_job_id;
    }
  }

  #assertAuthorization(expected: Authorization, job: AuthorizedJob | null = null) {
    const current = this.#authorization();
    if (current === null || authorizationIdentity(current) !== authorizationIdentity(expected)) {
      throw new Error('History acquisition authorization changed');
    }
    if (job !== null) {
      assertPlatformBinding(job, current.policy);
      if (this.outbox.identityState().account_epoch !== job.account_epoch) {
        throw new Error('History acquisition account epoch changed');
      }
      if (job.creator_account_id !== current.session.creator_account_id
        || job.authorization_revision !== current.policy.consent_revision) {
        throw localFailure('history_job_conflict');
      }
    }
    return current;
  }

  #assertActive(signal: AbortSignal, expected: Authorization, job: AuthorizedJob | null = null) {
    if (this.runController?.signal === signal && !signal.aborted
      && this.activeDeadlineAt !== null && this.clock() >= this.activeDeadlineAt) {
      this.runController.abort(deadlineError());
    }
    signal.throwIfAborted();
    return this.#assertAuthorization(expected, job);
  }

  async #readSigner(request: AcquisitionRead, authorization: Authorization, signal: AbortSignal, attempt: number, job: AuthorizedJob | null = null) {
    if (this.activeRunAttempt !== attempt) throw abortError('History acquisition attempt was superseded');
    this.#assertActive(signal, authorization, job);
    const result = await awaitWithAbort(this.signer.read({ ...request, ...(this.signer.parameterOwner ? { reservedIdentity: request.operation === 'identity', reserveProof: async () => { this.#assertActive(signal, authorization, job); return this.allowance.reserve('identity', authorization.policy.pages_per_wake); } } : {}) }), signal);
    this.#assertActive(signal, authorization, job);
    return result;
  }

  async #startGeneration({ policy, session }: Authorization, signal: AbortSignal, attempt: number, unfinished?: InventoryJob) {
    const expected = this.#authorization();
    if (expected === null) throw new Error('History acquisition is not authorized');
    this.#assertActive(signal, expected);
    const identity = await this.#readSigner({
      operation: 'identity',
      parameters: {},
      // The signer refreshes only when no generation exists or a validated read reports
      // unsupported state or successful revision drift. Its Chrome host requires an inactive,
      // draft-free tab before reloading, so an ordinary healthy wake never reloads.
      refreshMode: 'allow',
      signal,
    }, expected, signal, attempt);
    assertSuccess(identity);
    if (
      identity?.success !== true
      || identity.operation !== 'identity'
      || identity.data?.id !== policy.authorized_platform_creator_id
    ) throw Object.assign(new Error('Signer identity does not match the authorized platform creator'), { code: 'account_mismatch' });
    this.#assertActive(signal, expected);
    const generationId = this.idFactory();
    const state = this.outbox.identityState();
    const job: InventoryJob = {
      job_id: `${generationId}:inventory`,
      generation_id: generationId,
      kind: 'inventory',
      phase: 'start',
      as_of: this.now(),
      cursor: null,
      boundary: null,
      committed_pages: 0,
      retry_count: 0,
      account_epoch: state.account_epoch,
      lease_token: this.leaseToken,
      creator_account_id: session.creator_account_id,
      authorization_revision: policy.consent_revision,
      authorized_platform_creator_id: policy.authorized_platform_creator_id,
      recent_window_days: policy.recent_window_days,
      unfinished_before: unfinished ? (unfinished.unfinished_before ?? 0) + 1 : 0,
    };
    await this.outbox.saveHistoryJob(
      job,
      () => this.#assertActive(signal, expected),
      { signal, assertCurrent: () => this.#assertActive(signal, expected) },
    );
    return job;
  }

  async #claim<T extends HistoryPageJob>(job: T, authorization: Authorization, signal: AbortSignal) {
    this.#assertActive(signal, authorization, job);
    const claimed = { ...job, lease_token: this.leaseToken };
    await this.outbox.saveHistoryJob(
      claimed,
      () => this.#assertActive(signal, authorization, claimed),
      { signal, assertCurrent: () => this.#assertActive(signal, authorization, claimed) },
    );
    return claimed;
  }

  async #claimAndCommit(job: HistoryPageJob, page: Page, authorization: Authorization, signal: AbortSignal) {
    this.#assertActive(signal, authorization, job);
    const claimed = job.lease_token === this.leaseToken
      ? job
      : await this.#claim(job, authorization, signal);
    this.#assertActive(signal, authorization, claimed);
    const result = await this.outbox.commitPage({
      jobId: claimed.job_id,
      expectedAccountEpoch: claimed.account_epoch,
      expectedLeaseToken: this.leaseToken,
      changes: page.changes ?? [],
      evidence: page.evidence ?? [],
      nextCursor: page.nextCursor === undefined ? claimed.cursor : page.nextCursor,
      boundary: page.boundary === undefined ? claimed.boundary : page.boundary,
      jobPatch: { retry_count: 0, next_attempt_at: null, parameter_wait: null, ...(page.jobPatch ?? {}) },
      spawnJobs: page.spawnJobs ?? [],
      validateAuthorization: () => this.#assertActive(signal, authorization, claimed),
      signal, assertCurrent: () => this.#assertActive(signal, authorization, claimed),
    });
    // A failed delivery hint must never turn a committed page into a retry.
    // The transport retains its normal ACK, snapshot and heartbeat recovery.
    if (result.items.length > 0 && !signal.aborted) {
      void Promise.resolve().then(() => {
        return signal.aborted ? undefined : this.onPageCommitted();
      }).catch(() => undefined);
    }
    return result;
  }

  async #readInventoryPage(job: InventoryJob, authorization: Authorization, signal: AbortSignal, attempt: number) {
    const { policy } = authorization;
    try {
      job = job.lease_token === this.leaseToken
        ? job
        : await this.#claim(job, authorization, signal);
      this.#assertActive(signal, authorization, job);
      const observedAt = this.now();
      const data = assertPage(await this.#readSigner({
        operation: 'conversations',
        parameters: {
          query: { limit: policy.page_size, cursor: job.cursor },
        },
        refreshMode: 'allow',
        signal,
      }, authorization, signal, attempt, job), 'conversations', policy.page_size);
      this.#assertActive(signal, authorization, job);
      if (data.boundary !== null && data.boundary !== 'inventory_end') {
        throw new Error('Conversation inventory returned the wrong boundary');
      }
      if (data.continuation !== null && data.continuation === job.cursor) {
        throw localFailure('cursor_repeated');
      }
      const changes = data.items.map((item) => normalizeSignerConversation(item, {
        observedAt,
        creatorPlatformId: policy.authorized_platform_creator_id,
      }));
      const ended = data.boundary === 'inventory_end';
      const lookup = job.boundary === 'inventory_end';
      const members: RawChat[] = changes.map(change => change.chat);
      if (ended) {
        const listed = new Set(members.map(chat => chat.chat_id));
        const missing = await this.outbox.chatsOutsideHistoryGeneration(job.generation_id);
        for (const chat of missing) if (!listed.has(chat.chat_id)) members.push(chat);
      }
      const evidence: CoverageEvidence[] = members.map(chat => ({
        type: 'inventory.member',
        generation_id: job.generation_id,
        conversation_id: chat.chat_id,
      }));
      const spawnJobs = members.map(chat => conversationJob(job, chat, this.leaseToken));
      for (const [index, item] of data.items.entries()) {
        const spawned = spawnJobs[index];
        if (spawned && 'head_message_id' in item && item.head_message_id) spawned.required_heads = [item.head_message_id];
      }
      if (ended && !lookup) evidence.push({
        type: 'inventory.ended',
        generation_id: job.generation_id,
        observed_at: observedAt,
      });
      await this.#claimAndCommit(job, {
        changes,
        evidence,
        nextCursor: data.continuation,
        boundary: lookup ? 'inventory_end' : data.boundary,
        jobPatch: { phase: lookup ? job.phase : ended ? 'conversations' : 'inventory' },
        spawnJobs,
      }, authorization, signal);
      this.lastFailureCode = null;
    } catch (error) {
      if (job.boundary === 'inventory_end' && isDeadlineAbort(signal)) {
        await this.#recordFailure(job, signal.reason, authorization, signal);
        throw signal.reason;
      }
      if (isAbort(error, signal)) throw signal.aborted ? signal.reason : error;
      await this.#recordFailure(job, error, authorization, signal);
    }
  }

  async #readConversationPage(job: ConversationJob, authorization: Authorization, signal: AbortSignal, attempt: number) {
    const { policy } = authorization;
    try {
      job = job.lease_token === this.leaseToken
        ? job
        : await this.#claim(job, authorization, signal);
      this.#assertActive(signal, authorization, job);
      const observedAt = this.now();
      const read = await this.#readSigner({
        operation: 'message-page',
        ...historyReadOptions(job.counterparty_id),
        parameters: {
          conversationId: job.conversation_id,
          query: { limit: policy.page_size, cursor: messagePageCursor(job.conversation_id, job.cursor) },
        },
        refreshMode: 'allow',
        signal,
      }, authorization, signal, attempt, job);
      const data = assertPage(read, 'message-page', policy.page_size);
      this.#assertActive(signal, authorization, job);
      if (data.boundary !== null && data.boundary !== 'history_start') {
        throw new Error('Message page returned the wrong boundary');
      }
      if (data.continuation !== null && data.continuation === job.cursor) {
        throw localFailure('cursor_repeated');
      }
      const changes = normalizeSignerMessagePage(read, {
        observedAt,
        creatorPlatformId: policy.authorized_platform_creator_id,
        conversationId: job.conversation_id,
        counterpartyId: job.counterparty_id,
      });
      let earliestObservedAt = job.earliest_observed_at;
      for (const change of changes) earliestObservedAt = earlier(
        earliestObservedAt,
        change.message.sent_at,
      );
      const evidence: CoverageEvidence[] = [];
      const repair = job.repair_since;
      const completed = data.boundary === 'history_start'
        || (repair != null && changes.some(change => Date.parse(change.message.sent_at) < repair));
      // Restoring proof before reaching the gap would expose an incomplete interval.
      const needsBoundary = repair != null || Boolean(job.required_heads?.length);
      const reconcile = !job.head_reconciled && (!needsBoundary || completed);
      if (reconcile) evidence.push({
        type: 'conversation.head_reconciled',
        generation_id: job.generation_id,
        conversation_id: job.conversation_id,
        reconciled_through: job.cursor !== null ? job.repair_head_at ?? observedAt : observedAt,
      });
      if (completed && repair == null) evidence.push({
        type: 'conversation.history_started',
        generation_id: job.generation_id,
        conversation_id: job.conversation_id,
        earliest_observed_at: earliestObservedAt,
        observed_at: observedAt,
      });
      await this.#claimAndCommit(job, {
        changes,
        evidence,
        nextCursor: completed ? null : data.continuation,
        boundary: data.boundary,
        jobPatch: {
          phase: completed ? 'complete' : 'history',
          earliest_observed_at: earliestObservedAt,
          head_reconciled: reconcile || job.head_reconciled,
          repair_since: completed ? null : repair ?? null,
          repair_head_at: needsBoundary && !completed ? (job.cursor === null ? observedAt : job.repair_head_at ?? null) : null,
          ...(completed && job.required_heads ? { required_heads: [] } : {}),
          refused_version: null,
          gone_only: false,
          retry_count: !completed && (job.retry_count > policy.retry_limit || job.last_error_code === 'missing_head') ? job.retry_count : 0,
        },
      }, authorization, signal);
    } catch (error) {
      if (isDeadlineAbort(signal)) {
        await this.#recordFailure(job, signal.reason, authorization, signal);
        throw signal.reason;
      }
      if (isAbort(error, signal)) throw signal.aborted ? signal.reason : error;
      await this.#recordFailure(job, error, authorization, signal);
    }
  }

  async #recordFailure(job: HistoryPageJob, error: unknown, authorization: Authorization, signal: AbortSignal) {
    const timeout = isDeadlineAbort(signal);
    const assertCurrent = () => {
      if (!timeout) return this.#assertActive(signal, authorization, job);
      if (this.stopped || this.policyPaused || this.runController?.signal !== signal) throw signal.reason;
      return this.#assertAuthorization(authorization, job);
    };
    assertCurrent();
    const projected = publicSigningError(error);
    if (projected.failure_code === 'operator_paused') throw error;
    const failureCode = error instanceof SignerReadFailure ? error.code
      : localCode(error) ?? projected.failure_code;
    const retries = job.retry_count + 1;
    const contradiction = job.kind === 'conversation' && CONTRADICTIONS.has(failureCode);
    const exhausted = retries > authorization.policy.retry_limit || contradiction;
    const lookup = job.kind === 'inventory' && job.boundary === 'inventory_end';
    const rateLimited = error instanceof RateLimitedError;
    const gone = error instanceof SignerReadFailure && error.gone && job.kind === 'conversation'
      && (retries === 1 || job.gone_only === true);
    let delay = rateLimited ? Math.min(MAX_RETRY_DELAY_MS, Math.max(error.retryAfterMs ?? 0,
      Math.max(1000, authorization.policy.request_interval_ms) * 2 ** (retries - 1))) : 0;
    if (exhausted && job.kind === 'conversation' && !contradiction) {
      delay = Math.max(delay, Math.min(86_400_000, 240_000 * 2 ** (retries - authorization.policy.retry_limit - 1)));
    }
    const withdraw = exhausted && job.kind === 'conversation';
    await this.outbox.commitPage({
      jobId: job.job_id,
      expectedAccountEpoch: job.account_epoch,
      expectedLeaseToken: this.leaseToken,
      nextCursor: withdraw || (lookup && exhausted) || failureCode === 'missing_head' ? null : job.cursor,
      boundary: job.boundary,
      evidence: withdraw ? [{
        type: 'conversation.head_reconciled', generation_id: job.generation_id,
        conversation_id: job.conversation_id, reconciled_through: null, unread_reason: gone ? 'gone' : 'refused',
      }] : [],
      jobPatch: {
        retry_count: retries,
        phase: exhausted && !lookup ? 'failed' : job.phase,
        last_error_code: failureCode,
        last_validation_error: error instanceof SignerReadFailure ? error.validationError : projected.validation_error,
        next_attempt_at: delay ? new Date(this.clock() + delay).toISOString() : null,
        ...(lookup ? { lookup_exhausted: exhausted } : {}),
        ...(job.kind === 'conversation' ? { gone_only: gone, ...(contradiction ? { refused_version: this.extensionVersion } : {}),
          head_reconciled: withdraw ? false : job.head_reconciled } : {}),
      },
      validateAuthorization: assertCurrent,
      signal: timeout ? null : signal, assertCurrent,
    });
    if (!rateLimited && !exhausted) throw error;
  }
}
