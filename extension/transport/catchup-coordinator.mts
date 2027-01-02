import { prepareSigningDependency } from '../runtime/signing-parameters.mts';
import { MAX_CURSOR_LENGTH, SAFE_CURSOR } from 'local-authenticated-read-connector/browser-signing';
import { normalizeSignerConversation, normalizeSignerMessagePage } from './read-only-signer-normalization.mts';
import { historyReadOptions, messagePageCursor } from './history-page.mts';
import { awaitWithAbort, notifyHistoryStateChanged } from './acquisition-lifecycle.mts';
import { AcquisitionAllowance, emptyCounters, REQUEST_CATEGORIES } from './acquisition-allowance.mts';
import { parseCaptureStateReportResponse, parseHistoryCheckBeginResponse } from '../protocol/read-only.mts';

import type { CanonicalConversation } from 'local-authenticated-read-connector/browser-signing';
import type { CaptureStateReportRequest, HistoryCheckBeginRequest, CoverageEvidence } from '../protocol/read-only-validation.mts';
import type { DurableIngestOutbox } from './read-only-durable-outbox.mts';
import type { CommitPageOptions } from './ingestion-types.mts';
import { conversationJob, latestInventories, type HistoryAcquisitionCoordinator } from './read-only-history-coordinator.mts';
import type {
  AcquisitionConfig, AcquisitionSession, AcquisitionSigner, CaptureReport, CaptureState, CatchupJob,
  EnabledPolicy, WakeTrigger, InventoryJob, ConversationJob,
} from './acquisition-types.mts';

type CatchupSession = AcquisitionSession & { config_auth_ticket: string; agent_installation_id: string };
type RpcRequest = CaptureStateReportRequest | HistoryCheckBeginRequest;
type BeginRequest = Omit<HistoryCheckBeginRequest, 'operation' | 'protocol_version' | 'auth_ticket' | 'agent_installation_id' | 'creator_account_id'>;
export interface CatchupCoordinatorOptions {
  outbox: Pick<DurableIngestOutbox, 'commitPage' | 'saveHistoryJob' | 'historyJob' | 'identityState'
    | 'historyJobsPage' | 'conversationJobs' | 'chatIds' | 'updateAcquisitionState'>;
  signer: AcquisitionSigner;
  configuration: () => AcquisitionConfig | null;
  session: () => CatchupSession | null;
  rpc: (operation: RpcRequest['operation'], payload: RpcRequest, controls: { signal: AbortSignal }) => Promise<unknown>;
  captureState: () => Promise<CaptureState>;
  workerInstanceId?: string;
  clock?: () => number;
  delay?: (ms: number) => Promise<void>;
  dailyCap?: number;
  onStateChanged?: (() => unknown) | undefined;
}

const ACTIVE = 'catchup:active';
type CheckPage = Pick<CommitPageOptions, 'changes' | 'evidence' | 'repair' | 'spawnJobs'> & { patch?: Partial<CatchupJob>; cursor?: string | null };
type AbandonReason = Extract<CoverageEvidence, { type: 'check.abandoned' }>['reason'];
type TerminalJob = CatchupJob & { phase: 'completed' | 'abandoned' };

function terminal(job: CatchupJob | null): job is TerminalJob | null {
  return !job || job.phase === 'completed' || job.phase === 'abandoned';
}

function canUnref(handle: unknown): handle is { unref(): void } {
  return typeof handle === 'object' && handle !== null && 'unref' in handle && typeof handle.unref === 'function';
}

const DROP_CATEGORIES = ['expired', 'rejected'] as const;
const blocked = new Set(['capture_off', 'consent_needed', 'paused', 'account_mismatch',
  'storage_locked', 'no_onlyfans_tab', 'tab_frozen', 'tab_discarded']);
function errorCode(error: unknown) {
  return error && typeof error === 'object' && 'code' in error && typeof error.code === 'string' ? error.code : '';
}
const failure = (code: string) => Object.assign(new Error('Check cannot continue'), { code });
const head = (value: CanonicalConversation) => ({ ...(value.head_message_id ? { message_id: value.head_message_id } : {}),
  ...(value.head_sent_at ? { sent_at: value.head_sent_at } : {}) });
function pageTarget(job: CatchupJob) {
  if (job.phase === 'inventory') {
    return { operation: 'conversations' as const, cursor: job.cursor, seen: job.seen_cursors };
  }
  const chatId = job.queue[0];
  const chat = chatId ? job.frozen[chatId] : undefined;
  if (!chatId || !chat) throw failure('invalid_check_state');
  return { operation: 'message-page' as const, chatId, chat, cursor: chat.cursor, seen: chat.seen_cursors };
}

const hasHead = (value: CanonicalConversation) => Boolean(value.head_message_id || value.head_sent_at);
// A read still waiting for its first page covers the latest messages itself.
// Once it advances its cursor, a later catch-up must cover the newer interval.
const owed = (job: ConversationJob | undefined, canary: boolean) => !job || job.phase === 'failed'
  || (job.phase !== 'complete' && (canary || job.cursor === null));

export function coordinateAcquisition(history: HistoryAcquisitionCoordinator, catchup: CatchupCoordinator) {
  let running: Promise<void> | null = null;
  const pending: (WakeTrigger | 'resume')[] = [];
  const queue = (trigger: WakeTrigger | 'resume') => {
    if (running && trigger === 'alarm') return running;
    if (!pending.includes(trigger)) pending.push(trigger);
    if (running) return running;
    running = (async () => {
      while (pending.length > 0) {
        const next = pending.shift();
        if (next === 'resume') {
          await catchup.onIngestAcknowledged();
          continue;
        }
        await catchup.wake(next);
        if (next !== 'renew') await history.wake();
      }
    })().finally(() => { running = null; });
    return running;
  };
  // Timer and acknowledgement continuations can also change a conversation
  // job. They must wait for the reading's in-flight page to finish first.
  catchup.scheduleWake = queue;
  return {
    catchup,
    initial: history,
    syncHistoryPolicy() {
      history.syncHistoryPolicy?.();
      if (history.signer?.paused) {
        pending.length = 0;
        catchup.pause();
      }
    },
    pause() {
      pending.length = 0;
      catchup.pause();
      history.stop();
    },
    wake(trigger: WakeTrigger = 'alarm') {
      return queue(trigger);
    },
    reportCaptureState() {
      void history.cancelCurrent?.('Capture state changed');
      return catchup.reportCaptureState();
    },
    requestCaptureStateReport(options?: { periodic?: boolean }) {
      return catchup.requestCaptureStateReport?.(options) ?? Promise.resolve();
    },
    onIngestAcknowledged() {
      const resume = () => catchup.pendingTriggers?.length ? queue('resume') : Promise.resolve();
      return running ? running.then(resume) : resume();
    },
    cancelCurrent(reason?: unknown) { catchup.cancelCurrent(); return history.cancelCurrent(reason); },
    stop() { catchup.stop(); history.stop(); },
    historyErrorCode: () => history.historyErrorCode(),
  };
}

export class CatchupCoordinator {
  readonly outbox: CatchupCoordinatorOptions['outbox'];
  readonly signer: AcquisitionSigner;
  readonly configuration: CatchupCoordinatorOptions['configuration'];
  readonly session: CatchupCoordinatorOptions['session'];
  readonly rpc: CatchupCoordinatorOptions['rpc'];
  readonly captureState: CatchupCoordinatorOptions['captureState'];
  readonly workerInstanceId: string;
  readonly clock: () => number;
  readonly delay: (ms: number) => Promise<void>;
  readonly onStateChanged: () => unknown;
  readonly allowance: AcquisitionAllowance;
  readonly leaseToken = crypto.randomUUID();
  running: Promise<void> | null = null;
  reporting: Promise<void> | null = null;
  notificationReporting: Promise<void> | null = null;
  notificationReportPending = false;
  // An unchanged state is sent once now and once after each alarm.
  periodicReportDue = true;
  reportLock: Promise<void> | null = null;
  controller = new AbortController();
  pendingTriggers: WakeTrigger[] = [];
  stopped = false;
  renewed: string | null = null;
  renewTimer?: number;
  scheduleWake: (trigger: 'resume' | 'renew') => Promise<void> = trigger =>
    trigger === 'resume' ? this.onIngestAcknowledged() : this.wake(trigger);

  constructor({ outbox, signer, configuration, session, rpc, captureState, workerInstanceId = crypto.randomUUID(),
    clock = Date.now, delay = ms => new Promise<void>(resolve => setTimeout(resolve, ms)), dailyCap = 1000,
    onStateChanged = () => {},
  }: CatchupCoordinatorOptions) {
    this.outbox = outbox;
    this.signer = signer;
    this.configuration = configuration;
    this.session = session;
    this.rpc = rpc;
    this.captureState = captureState;
    this.workerInstanceId = workerInstanceId;
    this.clock = clock;
    this.delay = delay;
    this.onStateChanged = onStateChanged;
    this.allowance = new AcquisitionAllowance({ outbox, clock, dailyCap });
  }

  #enabled() {
    return this.configuration()?.history_acquisition?.enabled === true;
  }

  wake(trigger: WakeTrigger = 'alarm'): Promise<void> {
    if (this.stopped) return Promise.resolve();
    if (this.signer.paused || !this.#enabled()) { this.cancelCurrent(); return Promise.resolve(); }
    if (trigger === 'alarm') {
      if (this.reporting) return this.reporting;
      if (this.running) return this.running;
      if (this.pendingTriggers.length > 0) return this.#ensureRunning();
    }
    if (!this.pendingTriggers.includes(trigger)) this.pendingTriggers.push(trigger);
    if (this.reporting) return this.reporting.then(() => this.#ensureRunning());
    return this.#ensureRunning();
  }

  #ensureRunning(): Promise<void> {
    if (this.stopped) return Promise.resolve();
    if (this.running) return this.running;
    this.running = (async () => {
      while (!this.stopped && !this.signer.paused && this.pendingTriggers.length > 0) {
        const trigger = this.pendingTriggers.shift();
        if (!trigger) break;
        this.controller = new AbortController();
        try {
          const outcome = await this.#run(trigger);
          if (outcome?.wait_for_ack === true) {
            if (!this.pendingTriggers.includes(outcome.trigger)) this.pendingTriggers.unshift(outcome.trigger);
            break;
          }
        } catch {
          // A failed attempt leaves durable retry and backoff state for the next wake.
        }
      }
    })().finally(() => { this.running = null; });
    return this.running;
  }

  onIngestAcknowledged() {
    if (!this.#enabled()) return Promise.resolve();
    return this.pendingTriggers.length > 0 ? this.#ensureRunning() : Promise.resolve();
  }

  cancelCurrent() { this.controller?.abort(); this.renewed = null; clearTimeout(this.renewTimer); }
  pause() { this.pendingTriggers.length = 0; this.cancelCurrent(); }
  stop() { this.stopped = true; this.cancelCurrent(); }

  reportCaptureState() {
    if (!this.#enabled()) { this.cancelCurrent(); return Promise.resolve(); }
    if (this.reporting) return this.reporting;
    this.cancelCurrent();
    this.reporting = (async () => {
      await this.running;
      this.controller = new AbortController();
      await this.#report(await this.captureState());
    })().finally(() => { this.reporting = null; });
    return this.reporting.then(() => this.pendingTriggers.length ? this.scheduleWake('resume') : undefined);
  }

  // The program stops trusting an old report, so the alarm sends an unchanged state too.
  requestCaptureStateReport({ periodic = false } = {}) {
    if (periodic) this.periodicReportDue = true;
    if (!this.#enabled() || (periodic && this.signer.paused)) return Promise.resolve();
    if (this.notificationReporting) {
      this.notificationReportPending = true;
      return this.notificationReporting;
    }
    this.notificationReportPending = false;
    this.notificationReporting = (async () => {
      if (this.running) await this.running;
      if (this.reporting) await this.reporting;
      if (this.stopped) return;
      // A check that reached its time limit leaves an aborted controller behind.
      if (!this.running && !this.signer.paused && this.controller.signal.aborted) {
        this.controller = new AbortController();
      }
      do {
        this.notificationReportPending = false;
        await this.#report(await this.captureState());
      } while (this.notificationReportPending);
    })().finally(() => { this.notificationReporting = null; });
    return this.notificationReporting;
  }

  #identity() {
    const config = this.configuration();
    const session = this.session();
    return JSON.stringify([config?.creator_account_id, config?.config_revision,
      config?.history_acquisition?.consent_revision, config?.history_acquisition?.authorized_platform_creator_id,
      session?.creator_account_id, session?.connection_id, session?.fencing_token,
      this.outbox.identityState().account_epoch]);
  }

  async #assert(expected: string) {
    this.controller.signal.throwIfAborted();
    if (this.signer.paused) throw failure('operator_paused');
    if (expected !== this.#identity()) throw failure('authorization_changed');
    const config = this.configuration();
    const session = this.session();
    const state = await this.captureState();
    if (!session || !config || config.creator_account_id !== session.creator_account_id
      || config.config_revision !== session.applied_config_revision || !config.history_acquisition?.enabled
      || blocked.has(state.reason) || state.runnable === false) throw failure(state.reason === 'account_mismatch' ? 'account_changed'
        : state.reason === 'paused' ? 'paused' : 'authorization_changed');
    this.controller.signal.throwIfAborted();
  }

  async #rpc(...[operation, payload]: ['capture.state.report', CaptureReport] | ['history.check.begin', BeginRequest]) {
    const now = this.clock();
    let permitted = false;
    await this.allowance.update(state => {
      if (now < (state.rpc_not_before ?? 0)) return;
      state.rpc_failures = (state.rpc_failures ?? 0) + 1;
      state.rpc_not_before = now + Math.min(3_600_000, 60_000 * 2 ** Math.min(6, state.rpc_failures - 1));
      permitted = true;
    });
    if (!permitted) throw failure('rpc_backoff');
    const session = this.session();
    if (!session) throw failure('authorization_changed');
    const auth = {
      protocol_version: '2' as const, auth_ticket: session.config_auth_ticket,
      agent_installation_id: session.agent_installation_id, creator_account_id: session.creator_account_id,
    };
    const controls = { signal: this.controller.signal };
    let parsed;
    if (operation === 'capture.state.report') {
      parsed = parseCaptureStateReportResponse(await this.rpc(operation, { ...payload, operation, ...auth }, controls));
      if (parsed.acknowledged_seq !== payload.report_seq) throw failure('rpc_ack');
    } else {
      parsed = parseHistoryCheckBeginResponse(await this.rpc(operation, { ...payload, operation, ...auth }, controls));
    }
    await this.allowance.update(state => { state.rpc_failures = 0; state.rpc_not_before = 0; });
    return parsed;
  }

  async #report(state: CaptureState) {
    // Each caller observes only its own failure. Other reports wait for the
    // pending acknowledgement and may retry if the previous attempt failed.
    while (this.reportLock) await this.reportLock.catch(() => undefined);
    this.reportLock = (async () => {
      let next: CaptureState | null = state;
      while (next) next = await this.#reportOnce(next);
    })().finally(() => { this.reportLock = null; });
    return this.reportLock;
  }

  async #reportOnce(state: CaptureState) {
    const day = new Date(this.clock()).toISOString().slice(0, 10);
    const summary = { observing: state.observing === true, reason: state.reason,
      tabs: state.tabs, page_socket_open: state.page_socket_open === true };
    const control = await this.allowance.update(saved => {
      saved.days ??= {};
      saved.days[day] ??= { requests: emptyCounters(), automatic: 0 };
      saved.drop_total ??= { expired: 0, rejected: 0 };
      if (state.drop_sources) {
        saved.drop_documents ??= {};
        for (const [tab, counts] of Object.entries(state.drop_sources)) {
          const previous = saved.drop_documents[tab]?.document === counts.document
            ? saved.drop_documents[tab] : { expired: 0, rejected: 0 };
          for (const key of DROP_CATEGORIES) saved.drop_total[key] += Math.max(0, counts[key] - previous[key]);
          saved.drop_documents[tab] = structuredClone(counts);
        }
        for (const tab of Object.keys(saved.drop_documents)) {
          if (!state.drop_tabs?.includes(Number(tab))) delete saved.drop_documents[tab];
        }
      } else {
        if (saved.drop_worker !== this.workerInstanceId || !saved.drop_seen) {
          saved.drop_worker = this.workerInstanceId;
          saved.drop_seen = { expired: 0, rejected: 0 };
        }
        for (const key of DROP_CATEGORIES) {
          const count = state.drops?.[key] ?? 0;
          saved.drop_total[key] += Math.max(0, count - saved.drop_seen[key]);
          saved.drop_seen[key] = count;
        }
      }
      if (saved.pending_report) return;
      const fingerprint = JSON.stringify([summary, saved.drop_total,
        Object.fromEntries(Object.entries(saved.days).map(([day, entry]) => [day, entry.requests]))]);
      if (saved.report_worker === this.workerInstanceId && saved.report_signature === fingerprint
        && !this.periodicReportDue) return;
      if (saved.report_worker !== this.workerInstanceId) { saved.report_seq = 0; saved.report_worker = this.workerInstanceId; }
      const days = saved.days;
      const reportDay = Object.keys(days).sort().find(date => {
        const entry = days[date];
        return entry && REQUEST_CATEGORIES.some(k => entry.requests[k] > (entry.acked?.[k] ?? 0));
      }) ?? day;
      const daily = days[reportDay];
      if (!daily) throw failure('report_day_missing');
      const requests = emptyCounters();
      for (const key of REQUEST_CATEGORIES) requests[key] = daily.requests[key] - (daily.acked?.[key] ?? 0);
      const drops = { expired: 0, rejected: 0 };
      for (const key of DROP_CATEGORIES) drops[key] = saved.drop_total[key] - (saved.drop_acked?.[key] ?? 0);
      saved.report_seq = (saved.report_seq ?? 0) + 1;
      saved.pending_report = { worker_instance_id: this.workerInstanceId, report_seq: saved.report_seq,
        ...summary, utc_day: reportDay, automatic_pages_today: daily.automatic,
        drops_since_last: drops, requests_since_last: requests };
      saved.pending_totals = { requests: structuredClone(daily.requests), drops: structuredClone(saved.drop_total), signature: fingerprint };
    });
    if (!control.pending_report || !this.session()) return null;
    this.periodicReportDue = false;
    await this.#rpc('capture.state.report', control.pending_report);
    await this.allowance.update(saved => {
      if (!saved.pending_report || !saved.pending_totals || !saved.days) throw failure('report_missing');
      const daily = saved.days[saved.pending_report.utc_day];
      if (!daily) throw failure('report_day_missing');
      daily.acked = saved.pending_totals.requests;
      saved.drop_acked = saved.pending_totals.drops;
      saved.report_signature = saved.pending_totals.signature;
      saved.pending_report = null;
      saved.pending_totals = null;
      for (const [old, entry] of Object.entries(saved.days)) {
        if (old < new Date(this.clock()).toISOString().slice(0, 10)
          && REQUEST_CATEGORIES.every(k => entry.requests[k] === entry.acked?.[k])) delete saved.days[old];
      }
    });
    const pending = control.pending_report;
    if (pending.worker_instance_id !== this.workerInstanceId || pending.observing !== summary.observing
      || pending.reason !== summary.reason || pending.page_socket_open !== summary.page_socket_open
      || JSON.stringify(pending.tabs) !== JSON.stringify(summary.tabs)) return this.captureState();
    return null;
  }

  #policy(): EnabledPolicy {
    const policy = this.configuration()?.history_acquisition;
    if (!policy?.enabled || policy.consent_revision === null || policy.authorized_platform_creator_id === null) {
      throw failure('authorization_changed');
    }
    return { ...policy, enabled: true, consent_revision: policy.consent_revision,
      authorized_platform_creator_id: policy.authorized_platform_creator_id };
  }

  async #activeJob() {
    const job = await this.outbox.historyJob(ACTIVE);
    if (job && job.kind !== 'catchup') throw failure('invalid_check_state');
    return job;
  }

  async #begin(job: CatchupJob | null, trigger: WakeTrigger): Promise<CatchupJob | null> {
    const expected = this.#identity();
    const policy = this.#policy();
    const { open, closed } = await latestInventories(this.outbox, policy, inventory => {
      if (expected !== this.#identity() || (inventory && inventory.creator_account_id !== this.session()?.creator_account_id)) {
        throw failure('authorization_changed');
      }
    });
    if (open || closed?.boundary !== 'inventory_end') return null;
    const active = terminal(job) ? null : job.check_id;
    const control = await this.allowance.update(saved => { saved.begin_request_id ??= crypto.randomUUID(); });
    const requestId = active && job ? job.request_id : control.begin_request_id;
    const config = this.configuration();
    if (!requestId || !config) throw failure('authorization_changed');
    const response = await this.#rpc('history.check.begin', { request_id: requestId,
      worker_instance_id: this.workerInstanceId, trigger: active ? 'renew' : trigger,
      config_revision: config.config_revision, head_evidence: 'none', active_check_id: active,
      include_owed_chats: true, coverage_generation_id: closed.generation_id });
    await this.#assert(expected);
    if (!('result' in response)) throw failure('rpc_ack');
    if (response.result !== 'granted') {
      await this.allowance.update(state => { state.check_not_before = this.clock() + (response.result === 'deferred' ? response.retry_after_seconds : 60) * 1000;
        state.begin_request_id = null; });
      return null;
    }
    if (job?.check_id === response.check_id && terminal(job)) return null;
    const lease = { grant: response, gap_epoch: response.gap_epoch, lease_token: this.leaseToken,
      coverage_generation_id: closed.generation_id,
      grant_used: 0, renew_at: this.clock() + (Date.parse(response.lease_expires_at) - this.clock()) / 2 };
    if (job?.check_id !== response.check_id) {
      const session = this.session();
      if (!session) throw failure('authorization_changed');
      job = { ...lease, job_id: ACTIVE, kind: 'catchup', schema_version: 1, check_id: response.check_id,
        generation_id: response.check_id, request_id: requestId, phase: 'inventory',
        account_epoch: this.outbox.identityState().account_epoch, creator_account_id: session.creator_account_id,
        authorization_revision: policy.consent_revision,
        authorized_platform_creator_id: policy.authorized_platform_creator_id,
        cursor: null, boundary: null, seen_cursors: [], seen: [], queue: [], frozen: {},
        changed: 0, movers: 0, omitted_chat_count: 0, counts: { list: 0, messages: 0, probes: 0 },
        heads: [], strategies: [], final_source_seq: 0, retries: 0,
        B: Date.parse(response.uncertain_since ?? response.granted_at) - 900_000 };
    } else {
      job = { ...job, ...lease };
    }
    await this.outbox.saveHistoryJob(job, () => this.#assert(expected));
    if (response.owed_chats?.length) {
      job = await this.#addOwedChats(job, closed, expected);
    }
    await this.allowance.update(saved => { saved.begin_request_id = null; saved.check_not_before = 0; });
    this.renewed = job.check_id;
    clearTimeout(this.renewTimer);
    this.renewTimer = setTimeout(() => { void this.scheduleWake('renew').catch(() => undefined); }, Math.max(1, job.renew_at - this.clock()));
    // Node's test timers can be released without cancelling a browser alarm.
    if (canUnref(this.renewTimer)) this.renewTimer.unref();
    return job;
  }

  async #addOwedChats(job: CatchupJob, inventory: InventoryJob, expected: string) {
    const owedChats = job.grant.owed_chats ?? [];
    const existing = await this.outbox.conversationJobs(inventory.generation_id, owedChats.map(chat => chat.conversation_id));
    const missing = owedChats.filter(chat => !existing.has(chat.conversation_id));
    if (!missing.length) return job;
    return this.#commit(job, {
      changes: missing.map(chat => ({ type: 'chat.upsert', chat: { chat_id: chat.conversation_id, record_kind: 'placeholder',
        platform_user_id: null, display_name: null, updated_at: null } })),
      evidence: missing.map(chat => ({ type: 'inventory.member', generation_id: inventory.generation_id, conversation_id: chat.conversation_id })),
      spawnJobs: missing.map(chat => conversationJob(inventory, { chat_id: chat.conversation_id,
        platform_user_id: chat.platform_user_id, updated_at: null }, this.leaseToken)),
    }, expected);
  }

  async #commit(job: CatchupJob, { patch = {}, cursor = job.cursor, ...page }: CheckPage = {}, expected: string | null = null) {
    const result = await this.outbox.commitPage({ jobId: ACTIVE, expectedAccountEpoch: job.account_epoch,
      expectedLeaseToken: this.leaseToken, checkId: job.check_id, ...page,
      nextCursor: cursor, jobPatch: patch,
      ...(expected === null ? {} : { validateAuthorization: () => this.#assert(expected),
        signal: this.controller.signal, assertCurrent: () => this.controller.signal.throwIfAborted() }) });
    if (result.job.kind !== 'catchup') throw failure('invalid_check_state');
    if (terminal(result.job)) clearTimeout(this.renewTimer);
    return result.job;
  }

  async #abandon(job: CatchupJob | null, reason: AbandonReason) {
    if (terminal(job)) return;
    await this.#commit(job, { evidence: [{ type: 'check.abandoned', generation_id: job.check_id, reason }],
      patch: { phase: 'abandoned' } });
  }

  async #addOmitted(job: CatchupJob, generation: string) {
    const seen = new Set(job.seen);
    const omitted = (await this.outbox.chatIds()).filter(id => !seen.has(id));
    const jobs = await this.outbox.conversationJobs(generation, omitted);
    job.omitted_chat_count = jobs.size;
    job.omitted_deferred_count = jobs.size;
    for (const [id, chat] of jobs) {
      if (owed(chat, false)) continue;
      job.queue.push(id);
      job.frozen[id] = { target: {}, counterparty_id: chat.counterparty_id, cursor: null, seen_cursors: [], probe: true };
      job.omitted_deferred_count--;
    }
  }

  async #handoff(job: CatchupJob, id: string, generation: string, expected: string) {
    const conversation = (await this.outbox.conversationJobs(generation, [id])).get(id);
    if (!conversation || job.queue[0] !== id) throw failure('invalid_check_state');
    job.queue.shift();
    if (job.grant.kind === 'catch_up') {
      if (job.seen.includes(id)) job.changed--;
      else if (job.omitted_chat_count) job.omitted_deferred_count = (job.omitted_deferred_count ?? 0) + 1;
      else job.movers--;
    }
    const since = job.grant.uncertain_since === null ? Date.parse(conversation.as_of) : job.B;
    return this.#commit(job, {
      repair: { conversation, since },
      patch: { queue: job.queue, changed: job.changed, movers: job.movers, retries: 0, retry_at: null,
        ...(job.omitted_deferred_count !== undefined ? { omitted_deferred_count: job.omitted_deferred_count } : {}) },
    }, expected);
  }

  async #finish(job: CatchupJob, expected: string) {
    const evidence: NonNullable<CheckPage['evidence']> = [];
    if (job.grant.kind === 'catch_up') evidence.push({
      type: 'check.inventory_closed', generation_id: job.check_id,
      strategy: job.strategies.length > 1 ? 'mixed' : job.strategies[0] ?? 'probe',
      scanned: job.seen.length, changed: job.changed, movers: job.movers,
      ...(job.omitted_chat_count !== undefined ? { omitted_chat_count: job.omitted_chat_count } : {}),
      ...(job.omitted_deferred_count ? { omitted_deferred_count: job.omitted_deferred_count } : {}),
    });
    evidence.push(seq => ({
      type: 'check.completed', generation_id: job.check_id, kind: job.grant.kind,
      final_source_seq: seq, pages_read: Object.values(job.counts).reduce((a, b) => a + b, 0), counts: job.counts,
      ...(job.grant.kind === 'canary' ? { heads: job.heads } : {}),
    }));
    await this.#commit(job, { evidence, patch: { phase: 'completed' } }, expected);
  }

  async #run(trigger: WakeTrigger): Promise<{ wait_for_ack: true; trigger: WakeTrigger } | undefined> {
    if (!this.session()) return;
    const state = await this.captureState();
    await this.allowance.update(saved => {
      if (trigger === 'observing' && !state.observing) trigger = 'alarm';
      if (trigger === 'tab_runnable' && !state.runnable) trigger = 'alarm';
      if (trigger !== 'admission' && state.runnable && saved.was_runnable === false) trigger = 'tab_runnable';
      else if (trigger !== 'admission' && state.observing && saved.was_observing === false) trigger = 'observing';
      saved.was_runnable = state.runnable;
      saved.was_observing = state.observing;
    });
    await this.#report(state);
    let job = await this.#activeJob();
    const expected = this.#identity();
    const binding = this.#policy();
    if (!terminal(job) && (job.account_epoch !== this.outbox.identityState().account_epoch
      || job.creator_account_id !== this.session()?.creator_account_id
      || job.authorization_revision !== binding.consent_revision
      || job.authorized_platform_creator_id !== binding.authorized_platform_creator_id)) job = null;
    if (state.reason === 'account_mismatch' && job?.lease_token === this.leaseToken) {
      await this.#abandon(job, 'account_changed');
    }
    await this.#assert(expected);
    if (terminal(job) && job && this.outbox.identityState().acknowledged_source_seq < job.final_source_seq) {
      return ['admission', 'observing', 'tab_runnable'].includes(trigger)
        ? { wait_for_ack: true, trigger } : undefined;
    }
    const control = await this.allowance.update(() => {});
    if (terminal(job) || this.renewed !== job.check_id || this.clock() >= job.renew_at || job.grant_used >= job.grant.page_budget) {
      if (this.clock() < (control.check_not_before ?? 0)) return;
      job = await this.#begin(job, trigger);
      if (!job) return;
    }
    const deadline = this.clock() + 20_000;
    const timer = setTimeout(() => this.controller.abort(failure('check_timeout')), 20_000);
    try {
      while (!terminal(job) && this.clock() < deadline) {
        await this.#assert(expected);
        if (this.clock() >= job.renew_at) {
          await this.#report(await this.captureState());
          job = await this.#begin(job, 'renew');
          if (!job) break;
        }
        const generation = job.coverage_generation_id;
        if (!generation) throw failure('invalid_check_state');
        if (job.phase === 'messages' && job.queue.length === 0) {
          await this.#finish(job, expected);
          break;
        }
        if (this.clock() < (job.retry_at ?? 0)) break;
        if (job.grant_used >= job.grant.page_budget) break;
        const target = pageTarget(job);
        const inventory = target.operation === 'conversations';
        if (!inventory) {
          const current = (await this.outbox.conversationJobs(generation, [target.chatId])).get(target.chatId);
          if (current && owed(current, job.grant.kind === 'canary')) {
            job = await this.#handoff(job, target.chatId, generation, expected);
            continue;
          }
        }
        const probe = !inventory && target.chat.probe && target.cursor === null;
        const category = inventory ? job.grant.kind === 'canary' ? 'canary_list' : 'catchup_list' : 'catchup_messages';
        const policy = this.#policy();
        if (!await this.allowance.canReserve(category, policy.pages_per_wake, { automatic: true })) break;
        if (!await prepareSigningDependency({ signer: this.signer, job, signal: this.controller.signal,
          clock: this.clock, reserveProof: async () => { await this.#assert(expected); return this.allowance.reserve('identity', policy.pages_per_wake, { requirePageCapacity: true }); }, save: (next) => this.outbox.saveHistoryJob(next, () => this.#assert(expected),
            { signal: this.controller.signal, assertCurrent: () => this.controller.signal.throwIfAborted() }),
        })) break;
        await this.#assert(expected);
        if (!await this.allowance.reserve(category, policy.pages_per_wake, { automatic: true, retry: job.retries > 0 })) break;
        const count = inventory ? 'list' : probe ? 'probes' : 'messages';
        job.counts[count]++;
        job.grant_used++;
        await this.outbox.saveHistoryJob(job);
        try {
          const { cursor, seen } = target;
          const signal = this.controller.signal;
          const query = { limit: policy.page_size, cursor: inventory ? cursor : messagePageCursor(target.chatId, cursor) };
          const options = {
            refreshMode: 'allow' as const, signal,
            ...(this.signer.parameterOwner ? { reserveProof: async () => {
              await this.#assert(expected);
              return this.allowance.reserve('identity', policy.pages_per_wake);
            } } : {}),
          };
          const request = inventory
            ? { ...options, operation: 'conversations' as const, parameters: { query } }
            : { ...options, operation: 'message-page' as const, ...historyReadOptions(target.chat.counterparty_id),
              parameters: { conversationId: target.chatId, query } };
          const result = await awaitWithAbort(this.signer.read(request), signal);
          await this.#assert(expected);
          if (result?.response?.failure_code === 'operator_paused') throw failure('operator_paused');
          if (result?.success !== true) throw Object.assign(failure(result?.response?.status === 429 ? 'rate_limited' : 'read_failed'),
            { retryAfter: result?.response?.retry_after_ms });
          if (result.operation !== target.operation) throw failure('cursor_invalid');
          const data = result.data;
          if (!data || !Array.isArray(data.items) || data.items.length > policy.page_size
            || (data.continuation === null ? data.boundary !== (inventory ? 'inventory_end' : 'history_start')
              : data.boundary !== null || typeof data.continuation !== 'string' || !SAFE_CURSOR.test(data.continuation)
                || data.continuation.length > MAX_CURSOR_LENGTH || data.items.length === 0)) throw failure('cursor_invalid');
          if (data.continuation !== null && (data.continuation === cursor || seen.includes(data.continuation))) throw failure('cursor_invalid');
          let nextCursor = data.continuation;
          const pageJob = job;
          if (inventory && job.grant.kind === 'catch_up') {
            const offset = cursor === null ? 0 : Number(cursor);
            if (!Number.isSafeInteger(offset) || offset < 0
              || (cursor !== null && (!job.list_anchor || data.items[0]?.id !== job.list_anchor))) {
              throw failure('cursor_invalid');
            }
            const fresh = cursor === null ? data.items : data.items.slice(1);
            if (new Set(fresh.map(item => item.id)).size !== fresh.length
              || fresh.some(item => pageJob.seen.includes(item.id))) throw failure('cursor_invalid');
            if (nextCursor !== null) {
              if (!/^(0|[1-9][0-9]*)$/.test(nextCursor)
                || Number(nextCursor) !== offset + data.items.length || data.items.length < 2) {
                throw failure('cursor_invalid');
              }
              nextCursor = String(Number(nextCursor) - 1);
              const anchor = data.items.at(-1);
              if (!anchor) throw failure('cursor_invalid');
              job.list_anchor = anchor.id;
            }
          }
          if (data.continuation !== null) seen.push(data.continuation);
          const context = { observedAt: new Date(this.clock()).toISOString(), creatorPlatformId: policy.authorized_platform_creator_id };
          let changes;
          const evidence: NonNullable<CheckPage['evidence']> = [];
          const spawnJobs: ConversationJob[] = [];
          if (result.operation === 'conversations') {
            changes = result.data.items.map(item => normalizeSignerConversation(item, context));
            const jobs = await this.outbox.conversationJobs(generation, result.data.items.map(item => item.id));
            let reading;
            for (const [index, item] of result.data.items.entries()) {
              if (job.seen.includes(item.id)) continue;
              job.seen.push(item.id);
              const prior = jobs.get(item.id);
              if (owed(prior, job.grant.kind === 'canary')) {
                // Only catch-ups advance the interval a later repair must prove.
                // A canary can discover a chat, but adds no proof to an existing job.
                if (item.head_message_id && (!prior || job.grant.kind === 'catch_up')) {
                  reading ??= await this.outbox.historyJob(`${generation}:inventory`);
                  const chat = changes[index]?.chat;
                  if (reading?.kind !== 'inventory' || !chat) throw failure('invalid_check_state');
                  const spawned = conversationJob(reading, chat, this.leaseToken);
                  spawned.required_heads = [item.head_message_id];
                  spawnJobs.push(spawned);
                  if (!prior) evidence.push({ type: 'inventory.member', generation_id: generation, conversation_id: item.id });
                }
                continue;
              }
              const known = hasHead(item);
              if (job.grant.kind === 'canary') {
                if (known) {
                  if (!item.head_sent_at || Date.parse(item.head_sent_at) <= Date.parse(job.grant.granted_at) - 120_000)
                    job.heads.push({ chat_id: item.id, ...(item.head_message_id ? { head_message_id: item.head_message_id } : {}),
                      ...(item.head_sent_at ? { head_sent_at: item.head_sent_at } : {}) });
                } else if (job.queue.length < 3) {
                  job.queue.push(item.id);
                  job.frozen[item.id] = { target: {}, counterparty_id: item.platform_user_id, cursor: null, seen_cursors: [], probe: true };
                }
              } else if (!item.head_sent_at || Date.parse(item.head_sent_at) >= job.B) {
                job.queue.push(item.id);
                job.frozen[item.id] = { target: head(item), counterparty_id: item.platform_user_id, cursor: null, seen_cursors: [], probe: !known };
                job.changed++;
              }
              const strategy = known ? 'timestamp' : 'probe';
              if (!job.strategies.includes(strategy)) job.strategies.push(strategy);
            }
            if (data.continuation === null || job.grant.kind === 'canary') {
              job.phase = 'messages';
              if (job.grant.kind === 'catch_up' && job.omitted_chat_count !== undefined) await this.#addOmitted(job, generation);
            }
          } else {
            if (inventory) throw failure('invalid_check_state');
            const { chat, chatId } = target;
            const items = result.data.items;
            changes = normalizeSignerMessagePage(result, { ...context, conversationId: chatId, counterpartyId: chat.counterparty_id });
            if (!Object.keys(chat.target).length && items[0]) chat.target = { message_id: items[0].id, sent_at: items[0].sent_at };
            const reached = items.some(item => Date.parse(item.sent_at) < pageJob.B) ? 'boundary'
              : data.boundary === 'history_start' ? 'history_start' : null;
            if (job.grant.kind === 'canary') {
              if (chat.target.sent_at && Date.parse(chat.target.sent_at) <= Date.parse(job.grant.granted_at) - 120_000)
                job.heads.push({ chat_id: chatId, ...(chat.target.message_id ? { head_message_id: chat.target.message_id } : {}), head_sent_at: chat.target.sent_at });
              job.queue.shift();
            } else if (reached) {
              evidence.push(seq => ({ type: 'check.chat_reconciled', generation_id: pageJob.check_id, chat_id: chatId,
                target_head: chat.target, reached, final_source_seq: seq }));
              job.queue.shift();
            }
            chat.cursor = data.continuation;
          }
          job = await this.#commit(job, { changes, evidence, spawnJobs,
            cursor: inventory ? nextCursor : job.cursor, patch: { ...job, retries: 0, retry_at: null, parameter_wait: null } }, expected);
        } catch (error) {
          job = await this.#activeJob();
          if (terminal(job)) break;
          if (this.controller.signal.aborted) {
            if (!inventory && errorCode(this.controller.signal.reason) === 'check_timeout' && !this.stopped) {
              this.controller = new AbortController();
              await this.#handoff(job, target.chatId, generation, expected);
            }
            break;
          }
          const code = errorCode(error);
          if (code === 'operator_paused') {
            this.pause();
            this.signer.pause?.();
            // The paused signer makes the initial history wake return early.
            notifyHistoryStateChanged(this.onStateChanged);
            return;
          }
          if (code === 'paused' || code === 'authorization_changed') break;
          if (code === 'account_changed' || (inventory && code === 'cursor_invalid')) {
            await this.#abandon(job, code); break;
          }
          if (!inventory && code !== 'rate_limited') {
            job = await this.#handoff(job, target.chatId, generation, expected);
            if (policy.request_interval_ms > 0) await this.delay(policy.request_interval_ms);
            continue;
          }
          const invariant = ['material_conflict', 'identity_conflict', 'tombstone_revive', 'evidence_conflict'].includes(code);
          job.retries++;
          if (code !== 'rate_limited' && job.retries > (invariant ? 1 : policy.retry_limit)) {
            await this.#abandon(job, 'retry_exhausted'); break;
          }
          const retryAfter = error && typeof error === 'object' && 'retryAfter' in error && typeof error.retryAfter === 'number' ? error.retryAfter : 0;
          job.retry_at = this.clock() + Math.min(3_600_000, Math.max(1000 * 2 ** (job.retries - 1), retryAfter));
          await this.outbox.saveHistoryJob(job);
          break;
        }
        if (policy.request_interval_ms > 0) await this.delay(policy.request_interval_ms);
      }
    } finally { clearTimeout(timer); }
    job = await this.#activeJob();
    if (!terminal(job) && !this.controller.signal.aborted) {
      const saved = await this.allowance.update(() => {});
      const day = new Date(this.clock()).toISOString().slice(0, 10);
      if ((saved.days?.[day]?.automatic ?? 0) >= this.allowance.dailyCap || job.grant_used >= job.grant.page_budget) {
        await this.#report(await this.captureState());
        await this.#begin(job, 'renew');
      }
    }
    return undefined;
  }
}
