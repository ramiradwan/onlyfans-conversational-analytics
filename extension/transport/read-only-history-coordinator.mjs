import { prepareSigningDependency } from '../runtime/signing-parameters.mjs';
import { AcquisitionAllowance } from './acquisition-allowance.mjs';
import { historyReadOptions } from './history-page.mjs';
import { MAX_PAGE_LIMIT, MAX_CURSOR_LENGTH, SAFE_CURSOR, SIGNING_FAILURE_CODES,
  SIGNING_VALIDATION_CODES, publicSigningError } from 'local-authenticated-read-connector/browser-signing';
import {
  normalizeSignerConversation,
  normalizeSignerMessagePage,
} from './read-only-signer-normalization.mjs';

const TERMINAL_CONVERSATION_PHASES = new Set(['complete', 'failed']);
const MAX_RETRY_DELAY_MS = 3_600_000;
const HISTORY_JOB_PAGE_SIZE = 500;
// Consumer policy bounds the whole acquisition wake, including signer bootstrap
// and proof migration. It is shorter than the signer's full worst-case budget.
const HISTORY_RUN_DEADLINE_MS = 20_000;
const DEADLINE_ERRORS = new WeakSet();

function abortError(reason = 'History acquisition was cancelled') {
  const error = new Error(typeof reason === 'string' ? reason : 'History acquisition was cancelled');
  error.name = 'AbortError';
  return error;
}

function deadlineError() {
  const error = Object.assign(abortError('History acquisition run exceeded its signer deadline'), {
    code: 'history_run_deadline',
  });
  DEADLINE_ERRORS.add(error);
  return error;
}

function throwIfAborted(signal) {
  signal?.throwIfAborted();
}

function isAbort(error, signal) {
  return signal?.aborted === true || publicSigningError(error).failure_code === 'aborted';
}

function isDeadlineAbort(error, signal) {
  return DEADLINE_ERRORS.has(signal?.reason);
}

function awaitWithAbort(value, signal) {
  throwIfAborted(signal);
  let listener;
  const aborted = new Promise((_, reject) => {
    listener = () => reject(signal.reason);
    signal.addEventListener('abort', listener, { once: true });
  });
  return Promise.race([Promise.resolve(value), aborted])
    .finally(() => signal.removeEventListener('abort', listener));
}

class RateLimitedError extends Error {
  constructor(retryAfterMs) {
    super('Signer history read was rate limited');
    this.code = 'rate_limited';
    this.retryAfterMs = Number.isSafeInteger(retryAfterMs) && retryAfterMs >= 0
      ? Math.min(MAX_RETRY_DELAY_MS, retryAfterMs) : null;
  }
}

const SIGNER_FAILURES = new Set(SIGNING_FAILURE_CODES);
const SIGNER_VALIDATIONS = new Set(SIGNING_VALIDATION_CODES);
const LOCAL_FAILURES = new Set(['invalid_signer_page', 'cursor_repeated', 'invalid_entity',
  'invalid_change', 'identity_conflict', 'tombstone_revive', 'material_conflict', 'history_job_conflict', 'evidence_conflict', 'identity_required', 'history_authorization_unbound']);

// Failure codes that mean the creator must re-establish authority rather than
// wait. Unsupported revisions have one bounded update status; other failures stay generic.
const IDENTITY_FAILURE_CODES = new Set([
  'identity_required',
  'history_authorization_unbound',
  'account_mismatch',
]);

function publicHistoryFailure(code) {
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
function jobFailureCode(job) {
  if (job === undefined || job === null) return null;
  const terminal = job.phase === 'failed'
    || (job.phase === 'closed' && job.boundary !== 'inventory_end');
  if (!terminal || typeof job.last_error_code !== 'string') return null;
  return publicHistoryFailure(job.last_error_code);
}

/** Rediscovery reuses the bounded exponential delay a failed page already earns. */
function rediscoveryDelayMs(job, authorization) {
  const retries = Math.max(1, job.retry_count ?? 1);
  return Math.min(
    MAX_RETRY_DELAY_MS,
    Math.max(1_000, authorization.policy.request_interval_ms) * 2 ** (retries - 1),
  );
}

function localCode(error) {
  try { const code = error?.code; return LOCAL_FAILURES.has(code) ? code : null; } catch { return null; }
}

function localFailure(code) {
  return Object.assign(new Error('History acquisition rejected invalid page state'), { code });
}

class SignerReadFailure extends Error {
  constructor(response) {
    super('Signer history read failed');
    this.code = SIGNER_FAILURES.has(response?.failure_code) ? response.failure_code : 'signing_failed';
    this.validationError = SIGNER_VALIDATIONS.has(response?.validation_error) ? response.validation_error : null;
  }
}

function assertSuccess(result) {
  if (result?.response?.status === 429) throw new RateLimitedError(result.response.retry_after_ms);
  if (result?.success !== true) throw new SignerReadFailure(result?.response);
}

function assertPage(result, operation, pageSize) {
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

function authorizationIdentity({ document, session, policy }) {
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

function newerInventory(current, candidate) {
  if (current === undefined) return candidate;
  const byAsOf = String(candidate.as_of ?? '').localeCompare(String(current.as_of ?? ''));
  if (byAsOf !== 0) return byAsOf > 0 ? candidate : current;
  return String(candidate.job_id).localeCompare(String(current.job_id)) > 0
    ? candidate
    : current;
}

function recentFirst(left, right) {
  if (Boolean(left.recent_priority) !== Boolean(right.recent_priority)) {
    return left.recent_priority ? -1 : 1;
  }
  const activity = String(right.last_activity_at ?? '').localeCompare(
    String(left.last_activity_at ?? ''),
  );
  if (activity !== 0) return activity;
  return String(left.conversation_id).localeCompare(String(right.conversation_id));
}

function earlier(left, right) {
  if (left === null) return right;
  if (right === null) return left;
  return Date.parse(left) <= Date.parse(right) ? left : right;
}

export class HistoryAcquisitionCoordinator {
  constructor({
    outbox,
    signer,
    configuration,
    session,
    idFactory = () => crypto.randomUUID(),
    now = () => new Date().toISOString(),
    delay = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds)),
    clock = () => Date.now(),
    // Wrapped rather than referenced: a bare global timer function invoked as a
    // property of this coordinator carries the wrong receiver and is rejected.
    setTimeoutImpl = (handler, delayMs) => setTimeout(handler, delayMs),
    clearTimeoutImpl = (handle) => clearTimeout(handle),
    runDeadlineMs = HISTORY_RUN_DEADLINE_MS,
    onStateChanged = () => {},
    onPageCommitted = () => {},
  }) {
    if (
      !outbox?.commitPage
      || !outbox?.saveHistoryJob
      || !outbox?.historyJob
      || !outbox?.historyJobsPage
      || !outbox?.historyConversationJobsPage
      || !outbox?.hasChatOutsideHistoryGeneration
    ) {
      throw new Error('History coordinator requires the account-partitioned durable outbox');
    }
    if (!signer?.read) throw new Error('History coordinator requires a one-page signer');
    this.outbox = outbox;
    this.allowance = new AcquisitionAllowance({ outbox, clock });
    this.signer = signer;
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
    this.running = null;
    this.runController = null;
    this.runAuthorizationIdentity = null;
    this.nextRunAttempt = 0;
    this.activeRunAttempt = null;
    this.activeDeadlineAt = null;
    this.stopped = false;
    // Bounded backoff so a persistent signer/refresh failure cannot re-run on
    // every wake and reload the platform tab in a tight loop.
    this.backoffUntil = 0;
    this.failureStreak = 0;
    // Projection of the newest durable inventory job, re-derived on every wake.
    this.lastFailureCode = null;
    this.lastFailureAuthorization = null;
    this.bootstrapFailure = null;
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
        this.cancelCurrent(Object.assign(abortError('History paused'), { code: 'operator_paused' }));
        this.signer.pause?.();
      }
    } else if (this.policyPaused && this.#authorization() !== null) {
      this.signer.resume?.();
      this.policyPaused = false;
    }
  }

  wake() {
    if (this.stopped) return Promise.resolve({ status: 'stopped', pages: 0 });
    this.syncHistoryPolicy();
    const authorization = this.#authorization();
    if (authorization !== null && this.signer.paused) return Promise.resolve({ status: 'paused', pages: 0 });
    if (authorization !== null && this.running === null && this.clock() < this.backoffUntil) {
      return Promise.resolve({ status: 'deferred', pages: 0 });
    }
    const nextIdentity = authorization === null ? null : authorizationIdentity(authorization);
    if (this.running !== null) {
      if (nextIdentity !== this.runAuthorizationIdentity || publicSigningError(this.runController.signal.reason).failure_code === 'operator_paused') {
        const staleRun = this.running;
        const staleSignal = this.runController?.signal;
        this.cancelCurrent(abortError('History acquisition authorization changed'));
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
      try { this.onStateChanged(); } catch { /* Presentation cannot change acquisition outcome. */ }
    });
    return this.running;
  }

  cancelCurrent(reason = abortError()) {
    if (this.runController !== null && !this.runController.signal.aborted) {
      this.runController.abort(reason);
    }
    return this.running;
  }

  stop() {
    if (this.stopped) return;
    this.stopped = true;
    this.cancelCurrent(abortError('History acquisition coordinator stopped'));
    this.signer.pause?.();
  }

  pause() { this.stop(); }

  #authorization() {
    const document = this.configuration();
    const boundSession = this.session();
    const policy = document?.history_acquisition;
    if (
      boundSession === null
      || boundSession === undefined
      || document?.creator_account_id !== boundSession.creator_account_id
      || document?.config_revision !== boundSession.applied_config_revision
      || policy?.enabled !== true
      || typeof policy.consent_revision !== 'string'
      || typeof policy.authorized_platform_creator_id !== 'string'
      || policy.authorized_platform_creator_id.length === 0
      || !Number.isSafeInteger(policy.page_size) || policy.page_size < 1 || policy.page_size > MAX_PAGE_LIMIT
    ) return null;
    return { document, session: boundSession, policy };
  }

  async #run(authorization, signal, attempt) {
    throwIfAborted(signal);
    if (authorization === null) return { status: 'disabled', pages: 0 };
    const inventories = await this.#latestInventories(authorization, signal);
    this.lastFailureCode = jobFailureCode(inventories.open ?? inventories.closed);
    this.lastFailureAuthorization = authorizationIdentity(authorization);
    let openInventory = inventories.open;
    if (openInventory === undefined) {
      if (this.signer.prepare) {
      const bootstrapId = 'signing:bootstrap';
      const savedBootstrap = await this.outbox.historyJob(bootstrapId);
      this.#assertActive(signal, authorization);
      const bootstrap = savedBootstrap?.authorization_revision === authorization.policy.consent_revision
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
      const closed = inventories.closed;
      if (
        closed === undefined
        || await this.#requiresNewGeneration(closed, authorization, signal)
      ) {
        try {
          openInventory = await this.#startGeneration(authorization, signal, attempt);
          this.bootstrapFailure = null;
        } catch (error) {
          const current = this.#authorization();
          if (current !== null && authorizationIdentity(current) === authorizationIdentity(authorization)
            && (!isAbort(error, signal) || isDeadlineAbort(error, signal))) {
            const projected = publicSigningError(error);
            const code = error instanceof SignerReadFailure ? error.code : localCode(error) ?? projected.failure_code;
            this.bootstrapFailure = {
              authorization: authorizationIdentity(authorization),
              code: publicHistoryFailure(code),
            };
          }
          throw error;
        }
      } else {
        await this.allowance.historyPending(false);
        return { status: 'current', pages: 0 };
      }
    }

    await this.allowance.historyPending(true);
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
      if (inventory.phase === 'inventory') {
        if (this.#deferred(inventory)) break;
        if (!await this.allowance.canReserve('history_list', budget)) break;
        if (!await this.#parameterReady(inventory, authorization, signal)) break;
        if (!await this.allowance.reserve('history_list', budget, { retry: (inventory.retry_count ?? 0) > 0 })) break;
        await this.#readInventoryPage(inventory, authorization, signal, attempt);
        pages += 1;
      } else {
        const conversations = await this.#conversationSummary(
          inventory.generation_id,
          authorization,
          signal,
        );
        if (conversations.next !== undefined) {
          if (!await this.allowance.canReserve('history_messages', budget)) break;
          if (!await this.#parameterReady(conversations.next, authorization, signal)) break;
          if (!await this.allowance.reserve('history_messages', budget, { retry: (conversations.next.retry_count ?? 0) > 0 })) break;
          await this.#readConversationPage(conversations.next, authorization, signal, attempt);
          pages += 1;
        } else if (conversations.hasPending) {
          break;
        } else {
          // A generation that never froze its inventory is still closed, so the
          // service records blocked coverage instead of an open discovery. Its
          // rediscovery waits out a bounded delay: without one, every wake
          // replaces that blocked coverage with a fresh discovering generation
          // and the desktop keeps reporting progress that is not happening.
          const frozen = inventory.boundary === 'inventory_end';
          await this.#claimAndCommit(inventory, {
            evidence: [{
              type: 'generation.closed',
              generation_id: inventory.generation_id,
              closed_at: this.now(),
            }],
            jobPatch: {
              phase: 'closed',
              retry_count: inventory.retry_count ?? 0,
              next_attempt_at: frozen ? null : new Date(
                this.clock() + rediscoveryDelayMs(inventory, authorization),
              ).toISOString(),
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

  async #parameterReady(job, authorization, signal) {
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
    let blocked = null;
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

  #deferred(job) {
    if (typeof job.next_attempt_at !== 'string') return false;
    const nextAttempt = Date.parse(job.next_attempt_at);
    return Number.isFinite(nextAttempt) && nextAttempt > this.clock();
  }

  async #latestInventories(authorization, signal) {
    let afterJobId = null;
    let open;
    let closed;
    while (true) {
      const page = await this.outbox.historyJobsPage(afterJobId, HISTORY_JOB_PAGE_SIZE);
      this.#assertActive(signal, authorization);
      for (const job of page) {
        if (job.kind !== 'inventory') continue;
        // A prior partition must never silently adopt a new platform mapping.
        // Legacy jobs without this durable binding need an explicit migration.
        this.#assertPlatformBinding(job, authorization);
        if (job.authorization_revision !== authorization.policy.consent_revision
          || job.account_epoch !== this.outbox.identityState().account_epoch) continue;
        this.#assertActive(signal, authorization, job);
        if (job.phase === 'closed') closed = newerInventory(closed, job);
        else open = newerInventory(open, job);
      }
      if (page.length < HISTORY_JOB_PAGE_SIZE) return { open, closed };
      const nextAfter = page.at(-1)?.job_id;
      if (typeof nextAfter !== 'string' || nextAfter === afterJobId) {
        throw new Error('History job page cursor did not advance');
      }
      afterJobId = nextAfter;
    }
  }

  async #conversationSummary(generationId, authorization, signal) {
    let afterJobId = null;
    let hasPending = false;
    let hasFailed = false;
    let next;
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
        if (job.phase === 'failed') hasFailed = true;
        if (TERMINAL_CONVERSATION_PHASES.has(job.phase)) continue;
        hasPending = true;
        if (!this.#deferred(job) && (next === undefined || recentFirst(job, next) < 0)) {
          next = job;
        }
      }
      if (page.next_after_job_id === null) return { hasPending, hasFailed, next };
      if (page.next_after_job_id === afterJobId) {
        throw new Error('Conversation job page cursor did not advance');
      }
      afterJobId = page.next_after_job_id;
    }
  }

  async #requiresNewGeneration(closedInventory, authorization, signal) {
    if (closedInventory.authorization_revision !== authorization.policy.consent_revision) return true;
    if (this.#deferred(closedInventory)) return false;
    const conversations = await this.#conversationSummary(
      closedInventory.generation_id,
      authorization,
      signal,
    );
    if (conversations.hasFailed) return true;
    const hasUnknownChat = await this.outbox.hasChatOutsideHistoryGeneration(
      closedInventory.generation_id,
    );
    this.#assertActive(signal, authorization);
    return hasUnknownChat;
  }

  #assertPlatformBinding(job, expected) {
    if (typeof job.authorized_platform_creator_id !== 'string'
      || job.authorized_platform_creator_id.length === 0) {
      throw localFailure('history_authorization_unbound');
    }
    if (job.authorized_platform_creator_id !== expected.policy.authorized_platform_creator_id) {
      throw Object.assign(new Error('Stored history belongs to another authorized platform creator'), { code: 'account_mismatch' });
    }
  }

  #assertAuthorization(expected, job = null) {
    const current = this.#authorization();
    if (current === null || authorizationIdentity(current) !== authorizationIdentity(expected)) {
      throw new Error('History acquisition authorization changed');
    }
    if (job !== null) {
      this.#assertPlatformBinding(job, current);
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

  #assertActive(signal, expected, job = null) {
    if (this.runController?.signal === signal && !signal.aborted
      && this.activeDeadlineAt !== null && this.clock() >= this.activeDeadlineAt) {
      this.runController.abort(deadlineError());
    }
    throwIfAborted(signal);
    return this.#assertAuthorization(expected, job);
  }

  async #readSigner(request, authorization, signal, attempt, job = null) {
    if (this.activeRunAttempt !== attempt) throw abortError('History acquisition attempt was superseded');
    this.#assertActive(signal, authorization, job);
    const result = await awaitWithAbort(this.signer.read({ ...request, ...(this.signer.parameterOwner ? { reservedIdentity: request.operation === 'identity', reserveProof: async () => { this.#assertActive(signal, authorization, job); return this.allowance.reserve('identity', authorization.policy.pages_per_wake); } } : {}) }), signal);
    this.#assertActive(signal, authorization, job);
    return result;
  }

  async #startGeneration({ policy, session }, signal, attempt) {
    const expected = this.#authorization();
    if (expected === null) throw new Error('History acquisition is not authorized');
    this.#assertActive(signal, expected);
    await this.allowance.reserve('identity', policy.pages_per_wake);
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
    const job = {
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
    };
    await this.outbox.saveHistoryJob(
      job,
      () => this.#assertActive(signal, expected),
      { signal, assertCurrent: () => this.#assertActive(signal, expected) },
    );
    return job;
  }

  async #claim(job, authorization, signal) {
    this.#assertActive(signal, authorization, job);
    const claimed = { ...job, lease_token: this.leaseToken };
    await this.outbox.saveHistoryJob(
      claimed,
      () => this.#assertActive(signal, authorization, claimed),
      { signal, assertCurrent: () => this.#assertActive(signal, authorization, claimed) },
    );
    return claimed;
  }

  async #claimAndCommit(job, page, authorization, signal) {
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
      nextCursor: Object.hasOwn(page, 'nextCursor') ? page.nextCursor : claimed.cursor,
      boundary: Object.hasOwn(page, 'boundary') ? page.boundary : claimed.boundary,
      jobPatch: { retry_count: 0, next_attempt_at: null, parameter_wait: null, ...(page.jobPatch ?? {}) },
      spawnJobs: page.spawnJobs ?? [],
      validateAuthorization: () => this.#assertActive(signal, authorization, claimed),
      signal, assertCurrent: () => this.#assertActive(signal, authorization, claimed),
    });
    // A failed delivery hint must never turn a committed page into a retry.
    // The transport retains its normal ACK, snapshot and heartbeat recovery.
    if (result.items.length > 0 && !signal.aborted) {
      void Promise.resolve().then(() => {
        if (!signal.aborted) return this.onPageCommitted();
      }).catch(() => undefined);
    }
    return result;
  }

  async #readInventoryPage(job, authorization, signal, attempt) {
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
      const conversationIds = changes.map((change) => change.chat.chat_id);
      const evidence = conversationIds.map((conversationId) => ({
        type: 'inventory.member',
        generation_id: job.generation_id,
        conversation_id: conversationId,
      }));
      const recentCutoff = Date.parse(job.as_of) - policy.recent_window_days * 86_400_000;
      const spawnJobs = changes.map((change) => ({
        conversation_id: change.chat.chat_id,
        counterparty_id: change.chat.platform_user_id,
        last_activity_at: change.chat.updated_at,
        recent_priority: Date.parse(change.chat.updated_at) >= recentCutoff,
      })).map(({ conversation_id: conversationId, counterparty_id, last_activity_at, recent_priority }) => ({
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
        lease_token: this.leaseToken,
        creator_account_id: job.creator_account_id,
        authorization_revision: job.authorization_revision,
        authorized_platform_creator_id: job.authorized_platform_creator_id,
        last_activity_at,
        recent_priority,
      }));
      const ended = data.boundary === 'inventory_end';
      if (ended) evidence.push({
        type: 'inventory.ended',
        generation_id: job.generation_id,
        observed_at: observedAt,
      });
      await this.#claimAndCommit(job, {
        changes,
        evidence,
        nextCursor: data.continuation,
        boundary: data.boundary,
        jobPatch: { phase: ended ? 'conversations' : 'inventory' },
        spawnJobs,
      }, authorization, signal);
      this.lastFailureCode = null;
    } catch (error) {
      if (isAbort(error, signal)) throw signal.aborted ? signal.reason : error;
      await this.#recordFailure(job, error, authorization, signal);
    }
  }

  async #readConversationPage(job, authorization, signal, attempt) {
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
          query: { limit: policy.page_size, cursor: job.cursor },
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
      const evidence = [];
      if (!job.head_reconciled) evidence.push({
        type: 'conversation.head_reconciled',
        generation_id: job.generation_id,
        conversation_id: job.conversation_id,
        reconciled_through: observedAt,
      });
      const completed = data.boundary === 'history_start';
      if (completed) evidence.push({
        type: 'conversation.history_started',
        generation_id: job.generation_id,
        conversation_id: job.conversation_id,
        earliest_observed_at: earliestObservedAt,
        observed_at: observedAt,
      });
      await this.#claimAndCommit(job, {
        changes,
        evidence,
        nextCursor: data.continuation,
        boundary: data.boundary,
        jobPatch: {
          phase: completed ? 'complete' : 'history',
          earliest_observed_at: earliestObservedAt,
          head_reconciled: true,
        },
      }, authorization, signal);
    } catch (error) {
      if (isAbort(error, signal)) throw signal.aborted ? signal.reason : error;
      await this.#recordFailure(job, error, authorization, signal);
    }
  }

  async #recordFailure(job, error, authorization, signal) {
    this.#assertActive(signal, authorization, job);
    if (publicSigningError(error).failure_code === 'operator_paused') throw error;
    const retries = (job.retry_count ?? 0) + 1;
    const claimed = job.lease_token === this.leaseToken
      ? job
      : await this.#claim(job, authorization, signal);
    this.#assertActive(signal, authorization, claimed);
    const projected = publicSigningError(error);
    const failureCode = error instanceof SignerReadFailure ? error.code
      : localCode(error) ?? projected.failure_code;
    const validationError = error instanceof SignerReadFailure ? error.validationError : projected.validation_error;
    const rateLimited = error instanceof RateLimitedError;
    const exponentialDelay = Math.max(1_000, authorization.policy.request_interval_ms)
      * 2 ** Math.max(0, retries - 1);
    const retryDelay = rateLimited
      ? Math.min(
          MAX_RETRY_DELAY_MS,
          Math.max(error.retryAfterMs ?? 0, exponentialDelay),
        )
      : 0;
    await this.outbox.commitPage({
      jobId: claimed.job_id,
      expectedAccountEpoch: claimed.account_epoch,
      expectedLeaseToken: this.leaseToken,
      nextCursor: claimed.cursor,
      boundary: claimed.boundary,
      jobPatch: {
        retry_count: retries,
        phase: retries > authorization.policy.retry_limit ? 'failed' : claimed.phase,
        last_error_code: failureCode,
        last_validation_error: validationError,
        next_attempt_at: rateLimited && retries <= authorization.policy.retry_limit
          ? new Date(this.clock() + retryDelay).toISOString()
          : null,
      },
      validateAuthorization: () => this.#assertActive(signal, authorization, claimed),
      signal, assertCurrent: () => this.#assertActive(signal, authorization, claimed),
    });
    if (!rateLimited && retries <= authorization.policy.retry_limit) throw error;
  }
}
