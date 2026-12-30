import { type PreviewObservation, isPreviewObservation } from '../capture/envelopes.mts';
import { isRecord, oneOf } from '../contracts/values.mts';
import { PreviewStorage } from './preview-storage.mts';
import { SerialExecutor } from './operation-scope.mts';

export const PREVIEW_METRICS_STORAGE_KEY = 'ofca_preview_metrics_v2';
export const LEGACY_PREVIEW_METRICS_STORAGE_KEY = 'ofca_preview_metrics_v1';
export const PREVIEW_RETENTION_DAYS = 7;
export const PREVIEW_MAX_ENTRIES = 20_000;
const MAX_BATCH = 128;
// Keep at most one batch of warnings for accounts with no dated entries of their own.
const MAX_EMPTY_WARNINGS = MAX_BATCH;
const HEX = /^[a-f0-9]{64}$/;
const SCHEMA = 'ofca-preview-metrics/v2';
const DAY_MS = 86_400_000;
const encoder = new TextEncoder();
const DIRECTIONS = ['chat', 'inbound', 'outbound', 'unknown'] as const;
type Entry = { day: string; direction: typeof DIRECTIONS[number] };
type Account = { entries: Record<string, Entry>; limited: boolean; limited_day?: string };
type Metrics = { schema: typeof SCHEMA; key: string; active_account: string | null; accounts: Record<string, Account> };
type Storage = Pick<chrome.storage.StorageArea, 'get' | 'remove'> & Partial<Pick<chrome.storage.StorageArea, 'setAccessLevel'>>;
const hex = (bytes: Uint8Array) => [...bytes].map((byte) => byte.toString(16).padStart(2, '0')).join('');
const unhex = (value: string) => Uint8Array.from(value.match(/../g) ?? [], (byte) => Number.parseInt(byte, 16));
const dayNumber = (day: string) => Date.parse(`${day}T00:00:00Z`) / DAY_MS;

function emptyState(): Metrics {
  return { schema: SCHEMA, key: hex(crypto.getRandomValues(new Uint8Array(32))), active_account: null, accounts: {} };
}

function withinWindow(day: unknown, now: Date): day is string {
  if (typeof day !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(day)) return false;
  const today = Math.floor(now.getTime() / DAY_MS);
  const number = dayNumber(day);
  return number >= today - (PREVIEW_RETENTION_DAYS - 1) && number <= today;
}

function boundEmptyWarnings(metrics: Metrics): Metrics {
  if (Object.keys(metrics.accounts).length <= MAX_EMPTY_WARNINGS) return metrics;
  const empty = Object.entries(metrics.accounts)
    .filter(([, account]) => account.limited_day && !Object.keys(account.entries).length);
  let excess = empty.length - MAX_EMPTY_WARNINGS;
  if (excess <= 0) return metrics;
  // Keep the current warning even if the latest observation was older than the others.
  empty.sort(([, a], [, b]) => (a.limited_day ?? '').localeCompare(b.limited_day ?? ''));
  const accounts = { ...metrics.accounts };
  for (const [id] of empty) {
    if (id === metrics.active_account) continue;
    delete accounts[id];
    if (--excess === 0) break;
  }
  return { ...metrics, accounts };
}

function parse(value: unknown, now: Date) {
  let count = 0;
  if (!isRecord(value) || value.schema !== SCHEMA || typeof value.key !== 'string' || !HEX.test(value.key)) {
    return { metrics: null, dirty: false, count };
  }
  const active = typeof value.active_account === 'string' && HEX.test(value.active_account) ? value.active_account : null;
  const metrics: Metrics = { schema: SCHEMA, key: value.key, active_account: active, accounts: {} };
  let dirty = active !== value.active_account || Object.keys(value).length !== 4 || !isRecord(value.accounts);
  for (const [id, account] of Object.entries(isRecord(value.accounts) ? value.accounts : {})) {
    if (!HEX.test(id) || !isRecord(account) || !isRecord(account.entries)) {
      dirty = true;
      continue;
    }
    const before = count;
    const entries: Account['entries'] = {};
    for (const [token, entry] of Object.entries(account.entries)) {
      if (count >= PREVIEW_MAX_ENTRIES) { dirty = true; break; }
      if (!HEX.test(token) || !isRecord(entry) || !withinWindow(entry.day, now) || !oneOf(entry.direction, DIRECTIONS)) {
        dirty = true;
        continue;
      }
      if (Object.keys(entry).length !== 2) dirty = true;
      entries[token] = { day: entry.day, direction: entry.direction };
      count++;
    }
    // Older v2 warnings have no day and live only as long as their account's entries.
    const limitedDay = account.limited === true && withinWindow(account.limited_day, now) ? account.limited_day : null;
    const limited = limitedDay !== null || (account.limited === true && !Object.hasOwn(account, 'limited_day'));
    if (account.limited !== limited || Object.keys(account).length !== (limitedDay ? 3 : 2)) dirty = true;
    if (limitedDay) metrics.accounts[id] = { entries, limited, limited_day: limitedDay };
    else if (count > before) metrics.accounts[id] = { entries, limited };
    else dirty = true;
  }
  if (active && !metrics.accounts[active]) {
    metrics.active_account = null;
    dirty = true;
  }
  const bounded = boundEmptyWarnings(metrics);
  return { metrics: bounded, dirty: dirty || bounded !== metrics, count };
}

export function normalizePreviewMetrics(value: unknown, now = new Date()) {
  return parse(value, now).metrics;
}

function totals() {
  return { chat_observations: 0, message_observations: 0, inbound_observations: 0,
    outbound_observations: 0, unknown_direction_observations: 0 };
}
type Daily = ReturnType<typeof totals> & { day: string };
export type PreviewSummary = ReturnType<typeof totals> & { retention_days: number; limited: boolean; days: Daily[] };

function summarize(account?: Account): PreviewSummary {
  const summary: PreviewSummary = { ...totals(), retention_days: PREVIEW_RETENTION_DAYS, limited: account?.limited === true, days: [] };
  const days = new Map<string, Daily>();
  for (const entry of Object.values(account?.entries ?? {})) {
    const day = days.get(entry.day) ?? { ...totals(), day: entry.day };
    days.set(entry.day, day);
    const field = entry.direction === 'chat' ? 'chat_observations' : 'message_observations';
    day[field] += 1; summary[field] += 1;
    if (entry.direction !== 'chat') {
      const direction: keyof ReturnType<typeof totals> = entry.direction === 'unknown' ? 'unknown_direction_observations' : `${entry.direction}_observations`;
      day[direction] += 1; summary[direction] += 1;
    }
  }
  summary.days = [...days.values()].sort((a, b) => a.day.localeCompare(b.day));
  return summary;
}

function activeSummary(metrics: Metrics | null) {
  return summarize(metrics?.active_account ? metrics.accounts[metrics.active_account] : undefined);
}

export function summarizePreviewMetrics(metrics: unknown, now = new Date()) {
  return activeSummary(normalizePreviewMetrics(metrics, now));
}

async function token(key: CryptoKey, ...parts: string[]) {
  return hex(new Uint8Array(await crypto.subtle.sign('HMAC', key, encoder.encode(JSON.stringify(parts)))));
}

type Change = { account: string; day: string; entries: [string, Entry['direction']][] };

async function prepare(key: CryptoKey, observation: PreviewObservation, now: Date): Promise<Change> {
  const account = await token(key, 'account', observation.creator_id);
  const day = new Date(observation.activity_at).toISOString().slice(0, 10);
  const entries: Change['entries'] = [];
  if (withinWindow(day, now) && Date.parse(observation.activity_at) <= now.getTime()) {
    const chat = observation.kind === 'chat' ? observation.record_id : observation.chat_id;
    entries.push([await token(key, 'chat', observation.creator_id, chat), 'chat']);
    if (observation.kind === 'message') entries.push([
      await token(key, 'message', observation.creator_id, chat, observation.record_id), observation.direction,
    ]);
  }
  return { account, day, entries };
}

function apply(metrics: Metrics, change: Change, state: { dirty: boolean; count: number }) {
  const active = change.entries.length || metrics.accounts[change.account] ? change.account : null;
  if (metrics.active_account !== active) {
    metrics.active_account = active;
    state.dirty = true;
  }
  if (!change.entries.length) return;
  const account: Account = metrics.accounts[change.account] ??= { entries: {}, limited: false };
  for (const [id, direction] of change.entries) {
    const previous = account.entries[id];
    if (!previous && state.count >= PREVIEW_MAX_ENTRIES) {
      if (!account.limited_day || change.day > account.limited_day) {
        account.limited_day = change.day;
        state.dirty = account.limited = true;
      }
      continue;
    }
    const next = {
      day: direction === 'chat' && previous && previous.day > change.day ? previous.day : change.day,
      direction: direction === 'unknown' && previous ? previous.direction : direction,
    };
    if (previous?.day === next.day && previous.direction === next.direction) continue;
    if (!previous) state.count++;
    account.entries[id] = next;
    state.dirty = true;
  }
}

type Request = {
  observation: PreviewObservation;
  assertCurrent: () => void;
  resolve: (value: PreviewSummary) => void;
  reject: (error: unknown) => void;
};
const KEYS = [PREVIEW_METRICS_STORAGE_KEY, LEGACY_PREVIEW_METRICS_STORAGE_KEY];

export class PreviewMetricsStore {
  readonly storage;
  readonly encrypted;
  readonly now;
  #queue = new SerialExecutor();
  #pending: Request[] | null = null;

  constructor({ storage, indexedDb = globalThis.indexedDB, now = () => new Date() }: {
    storage: Storage; indexedDb?: IDBFactory; now?: () => Date;
  }) {
    this.storage = storage;
    this.encrypted = new PreviewStorage(indexedDb);
    this.now = now;
  }

  async #removeLegacy() {
    await this.storage.remove(KEYS);
    const saved = await this.storage.get(KEYS);
    if (KEYS.some(key => Object.hasOwn(saved, key))) throw new Error('preview_clear_failed');
  }

  async #load() {
    await this.storage.setAccessLevel?.({ accessLevel: 'TRUSTED_CONTEXTS' });
    const saved = await this.storage.get(KEYS);
    const encrypted = await this.encrypted.read();
    const now = this.now();
    const state = parse(encrypted === undefined ? saved[PREVIEW_METRICS_STORAGE_KEY] : encrypted, now);
    if (encrypted !== undefined && !state.metrics) throw new Error('Invalid Preview snapshot');
    const metrics = state.metrics && Object.keys(state.metrics.accounts).length ? state.metrics : null;
    // Commit before removing the old copy. After interruption the encrypted
    // snapshot wins, even when all of its entries have since expired.
    if (KEYS.some(key => Object.hasOwn(saved, key))) {
      if (encrypted === undefined && metrics) await this.encrypted.write(metrics);
      await this.#removeLegacy();
    }
    if (encrypted !== undefined && !metrics) await this.encrypted.clear();
    return { ...state, metrics, now, dirty: encrypted !== undefined && state.dirty };
  }

  record(observation: unknown, { assertCurrent = () => {} }: { assertCurrent?: () => void } = {}): Promise<PreviewSummary> {
    if (!isPreviewObservation(observation)) return Promise.reject(new Error('Invalid preview observation'));
    if (!this.#pending || this.#pending.length === MAX_BATCH) {
      const batch: Request[] = [];
      this.#pending = batch;
      void this.#queue.run(async () => {
        if (this.#pending === batch) this.#pending = null;
        try {
          await this.#commit(batch);
        } catch (error) {
          for (const request of batch) request.reject(error);
        }
      });
    }
    const batch = this.#pending;
    return new Promise((resolve, reject) => batch.push({ observation, assertCurrent, resolve, reject }));
  }

  async #commit(batch: Request[]) {
    const state = await this.#load();
    const metrics = state.metrics ?? emptyState();
    const key = await crypto.subtle.importKey('raw', unhex(metrics.key), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
    const changes = await Promise.all(batch.filter(current).map(async request => {
      return { request, change: await prepare(key, request.observation, state.now) };
    }));
    const accepted = changes.filter(({ request }) => current(request));
    function current(request: Request) {
      try { request.assertCurrent(); return true; }
      catch (error) { request.reject(error); return false; }
    }
    if (!accepted.length) return;
    for (const { change } of accepted) apply(metrics, change, state);
    if (state.dirty && Object.keys(metrics.accounts).length) {
      let remaining: Request[] = [];
      const written = await this.encrypted.write(boundEmptyWarnings(metrics), () => {
        remaining = accepted.map(item => item.request).filter(current);
        return remaining.length === accepted.length;
      });
      // Rebuild from committed data without any observations withdrawn while encrypting.
      if (!written) {
        if (remaining.length) await this.#commit(remaining);
        return;
      }
    }
    const summaries = new Map<string, PreviewSummary>();
    for (const { request, change } of accepted) {
      const result = summaries.get(change.account) ?? summarize(metrics.accounts[change.account]);
      summaries.set(change.account, result);
      request.resolve(structuredClone(result));
    }
  }

  // Reads and deletion are ordering barriers. Later records start a new batch.
  #barrier<T>(work: () => T | Promise<T>) {
    this.#pending = null;
    return this.#queue.run(work);
  }

  drain() { return this.#barrier(() => undefined); }
  summary() { return this.#barrier(async () => activeSummary((await this.#load()).metrics)); }
  clear() {
    return this.#barrier(async () => {
      await this.#removeLegacy();
      await this.encrypted.clear();
    });
  }

  prune() {
    return this.#barrier(async () => {
      const { metrics, dirty } = await this.#load();
      if (metrics && dirty) await this.encrypted.write(metrics);
      return activeSummary(metrics);
    });
  }
}
