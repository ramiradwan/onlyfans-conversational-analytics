import type { ParameterResolution, ParameterResolver, ParameterState, VerifiedSigningParameterSource } from 'local-authenticated-read-connector/browser-signing';
import type { AcquisitionSigner, HistoryJob, ParameterWait } from '../transport/acquisition-types.mts';
import type { ParameterContext } from '../transport/agent-runtime-core.mts';
import { SerialExecutor } from './operation-scope.mts';
import { isRecord } from '../contracts/values.mts';
import { createVerifiedSigningParameterSource } from 'local-authenticated-read-connector/browser-signing';
import { signingPublicationTrust } from './signing-publication-trust.mts';
import { PARAMETER_FAILURES, parameterDependency, validateParameterWait } from '../protocol/signing-parameters.mts';

export const PARAMETER_STATE_KEY = 'signing_publication_authority_v1';
export const PARAMETER_INITIALIZED_KEY = 'signing_publication_initialized_v1';
export const PARAMETER_ALARM = 'ofca-signing-parameter-dependency';
const REFRESH_MS = 6 * 3600_000;

type Operation = { revision: string | null };
type BoundResolver = (request: Parameters<ParameterResolver>[0], controls: {
  signal: AbortSignal; context: ParameterContext;
}) => Promise<unknown>;

export function createParameterPersistence(storage: chrome.storage.StorageArea) {
  const queue = new SerialExecutor();
  const write = (state: ParameterState | null, marker: 'first_use' | 'checkpointed') =>
    queue.run(() => storage.set({ [PARAMETER_STATE_KEY]: structuredClone(state), [PARAMETER_INITIALIZED_KEY]: marker }));
  return Object.freeze({
    async load() {
      // Consent/preview already restrict this same area. This does not change
      // the storage policy of another consumer or touch encrypted credentials.
      await storage.setAccessLevel?.({ accessLevel: 'TRUSTED_CONTEXTS' });
      const saved: Record<string, unknown> = await storage.get([PARAMETER_STATE_KEY, PARAMETER_INITIALIZED_KEY]);
      if (!Object.hasOwn(saved, PARAMETER_STATE_KEY)) {
        if (saved[PARAMETER_INITIALIZED_KEY] !== undefined) throw new Error('Publication authority disappeared');
        await write(null, 'first_use');
        return null;
      }
      if ((saved[PARAMETER_INITIALIZED_KEY] !== 'first_use' && saved[PARAMETER_INITIALIZED_KEY] !== 'checkpointed')
        || (saved[PARAMETER_STATE_KEY] === null && saved[PARAMETER_INITIALIZED_KEY] !== 'first_use')) throw new Error('Publication authority marker is corrupt');
      return structuredClone(saved[PARAMETER_STATE_KEY]);
    },
    save(state: ParameterState) {
      return write(state, 'checkpointed');
    },
    drain: () => queue.run(() => undefined),
  });
}

/** Exactly one verified publication owner per worker, across account owners. */
export function createWorkerParameterOwner({ chromeApi, resolver, now = Date.now, trust = signingPublicationTrust }: {
  chromeApi: typeof chrome; resolver: BoundResolver; now?: () => number; trust?: typeof signingPublicationTrust;
}) {
  const persistence = createParameterPersistence(chromeApi.storage.local);
  let sourcePromise: Promise<VerifiedSigningParameterSource> | null = null;
  const queue = new SerialExecutor();
  let activeContext: ParameterContext | null = null;
  let activeOperation: Operation | null = null;
  let closed = false;
  const nextRefresh = new Map<string, number>();
  const deferRefresh = (revision: string, delay: number) => {
    // At most the connector's 128 volatile dependency hints, across accounts.
    nextRefresh.delete(revision);
    if (nextRefresh.size >= 128) {
      const first = nextRefresh.keys().next();
      if (!first.done) nextRefresh.delete(first.value);
    }
    nextRefresh.set(revision, now() + delay);
  };
  const waits = new Set<string>();
  const source = () => sourcePromise ??= createVerifiedSigningParameterSource({ trust, persistence, now,
    resolver: async (request, controls) => {
      const operation = activeOperation;
      const context = activeContext;
      if (!operation || !context || closed) throw Object.assign(new Error('Signing dependency unavailable'), { code: 'parameters_unavailable' });
      operation.revision = request.source_revision;
      context.signal?.throwIfAborted();
      context.assertCurrent();
      const result = await resolver(request, { ...controls, context });
      context.signal?.throwIfAborted();
      context.assertCurrent();
      if (activeContext !== context || activeOperation !== operation || closed) throw new Error('Signing parameter owner changed');
      // The connector validates the untrusted response before making a parameter lease available.
      return result as ParameterResolution;
    },
  });
  const exclusive = <T,>(context: ParameterContext, work: (
    source: VerifiedSigningParameterSource, operation: Operation,
  ) => Promise<T>) => {
    const operation: Operation = { revision: null };
    return queue.run(async () => {
      context.signal?.throwIfAborted(); context.assertCurrent();
      if (closed) throw new Error('Signing publication owner closed');
      activeContext = context; activeOperation = operation;
      try {
        const result = await work(await source(), operation);
        context.signal?.throwIfAborted(); context.assertCurrent();
        return result;
      } catch (error) {
        if (operation.revision && isRecord(error) && typeof error.code === 'string' && PARAMETER_FAILURES.has(error.code)) {
          error.neededRevision = operation.revision;
        }
        throw error;
      } finally { activeContext = null; activeOperation = null; }
    });
  };
  return Object.freeze({
    source,
    operation: exclusive,
    async refresh(context: ParameterContext, revision?: string, { force = false } = {}) {
      if (!revision) return;
      await exclusive(context, async (current, operation) => {
        // Only admitted work may arm a deadline. Recheck inside the owner queue
        // so ordinary concurrent callers coalesce after a completed refresh.
        if (!force && now() < (nextRefresh.get(revision) ?? 0)) {
          if (current.inspect(revision) === 'not_published') {
            throw Object.assign(new Error('Revision withdrawn'), { code: 'parameters_pending', neededRevision: revision });
          }
          return;
        }
        operation.revision = revision;
        try {
          const result = await current.resolve(revision, { signal: context.signal, refresh: true });
          context.signal?.throwIfAborted(); context.assertCurrent();
          deferRefresh(revision, REFRESH_MS);
          return result;
        } catch (error) {
          context.signal?.throwIfAborted(); context.assertCurrent();
          const dependency = parameterDependency({ ...(isRecord(error) ? error : {}), neededRevision: revision });
          if (dependency) deferRefresh(revision, dependency.retry_after_ms);
          throw error;
        }
      });
    },
    async prepareWait(context: ParameterContext, wait: ParameterWait, { providerPending = false } = {}) {
      validateParameterWait(wait);
      if (now() < wait.next_attempt_at) return false;
      // Only a live provider retains the document-bound observation. Let it
      // recheck that dependency once, including a possible document change.
      // After worker reconstruction the saved exact revision still applies.
      if (providerPending) return true;
      await exclusive(context, (current, operation) => {
        operation.revision = wait.needed_revision;
        return current.resolve(wait.needed_revision, { signal: context.signal, refresh: true });
      });
      return true;
    },
    async scheduleWait(wait: ParameterWait, jobId = wait.needed_revision) {
      validateParameterWait(wait);
      waits.add(jobId);
      // The caller must have persisted its account-bound job before this call.
      const existing = await chromeApi.alarms?.get?.(PARAMETER_ALARM);
      const deadline = Math.min(now() + 300_000, Math.max(now() + 1_000, wait.next_attempt_at));
      if (!existing || existing.scheduledTime > deadline) await chromeApi.alarms?.create?.(PARAMETER_ALARM, { when: deadline });
    },
    async clearWait(jobId: string) {
      waits.delete(jobId);
      if (waits.size === 0) await chromeApi.alarms?.clear?.(PARAMETER_ALARM);
    },
    async drain() { await queue.run(() => undefined); await persistence.drain(); },
    async suspend() { waits.clear(); await chromeApi.alarms?.clear?.(PARAMETER_ALARM); },
    async close() {
      closed = true;
      nextRefresh.clear();
      if (sourcePromise) await (await sourcePromise).close();
      await queue.run(() => undefined);
      await persistence.drain();
    },
  });
}

type Job = Exclude<HistoryJob, { kind: 'catchup_control' }>;
type Persistence<T> = { job: T; save: (next: T) => Promise<unknown>; clock?: () => number };

export async function persistParameterWait<T extends Job>({ error, job, save, owner, clock = Date.now }: Persistence<T> & {
  error: unknown; owner: AcquisitionSigner['parameterOwner'];
}) {
  const dependency = parameterDependency(error);
  if (!dependency) return false;
  const wait = { reason: dependency.reason, needed_revision: dependency.needed_revision,
    next_attempt_at: clock() + dependency.retry_after_ms };
  await save({ ...job, parameter_wait: wait });
  await owner?.scheduleWait(wait, job.job_id);
  return true;
}

export async function prepareSigningDependency<T extends Job>({
  signer, job, save, signal, clock = Date.now, reserveProof,
}: Persistence<T> & { signer: AcquisitionSigner; signal: AbortSignal; reserveProof: () => Promise<boolean> }) {
  if (!signer.prepare) return true;
  try {
    if (!await signer.prepare({ signal, parameterWait: job.parameter_wait ?? null, reserveProof })) {
      if (job.parameter_wait) await signer.parameterOwner?.scheduleWait(job.parameter_wait, job.job_id);
      return false;
    }
    signal?.throwIfAborted();
    if (job.parameter_wait) await save({ ...job, parameter_wait: null });
    await signer.parameterOwner?.clearWait(job.job_id);
    return true;
  } catch (error) {
    signal?.throwIfAborted();
    if (await persistParameterWait({ error, job, save, owner: signer.parameterOwner, clock })) return false;
    throw error;
  }
}
