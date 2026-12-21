import { SerialExecutor } from './operation-scope.mts';
import { isRecord, oneOf } from '../contracts/values.mts';
import { type Authentication, type Payload, type Task, type Ceremony, exact, isPayload, UUID } from '../../shared/browser-tasks/wire.mts';

export const BROWSER_AUTH_KEY = 'browser_auth_attempts_v2';
// The popup's window id lives only in session storage, apart from the journal, so a restarted
// worker can still remove it. It is cleared with the browser session.
export const BROWSER_AUTH_POPUP_KEY = 'browser_auth_popup_v1';
const ALARM = 'browser-auth-expiry';
const PATH = 'browser-ceremony/v1/complete';
const TOKEN = /^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$/u;
const CEREMONY = /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/u;
const NOTIFICATIONS = ['changed', 'retired', 'unavailable'] as const;
const POPUP_SIZE = Object.freeze({ width: 500, height: 720 });
// The hosted ceremony ends on its own page in this presentation and never navigates to the return URI.
const PRESENTATION = '#system-browser';
// A local page shown in the sign-in popup until its ceremony is dispatched.
export const WAITING_PAGE = 'sign-in-waiting.html';
// Waiting windows live only in session storage, so a restarted worker removes them.
export const BROWSER_AUTH_WAITING_KEY = 'browser_auth_waiting_v1';
const WAITING_LIMIT_MS = 60000;

type Binding = { task_id: string; ceremony_id: string; attempt_id: string; expires_at: number; fingerprint: string };
type JournalEntry = Binding & {
  sequence: string; phase: 'opening' | 'unknown' | 'returned' | 'closed';
  notification: typeof NOTIFICATIONS[number] | null; closed_generation?: string;
};
type SavedPopup = { admission_generation: string; sequence: string; window_id: number };
type LivePopup = {
  task_id: string; admission_generation: string; sequence: string; expires_at: number;
  windowId: number | null; retired: boolean; stop: (() => void) | null; retirementPhase?: string;
};
type Waiting = { windowId: number | null; tabId: number | null; closed: boolean; timer?: ReturnType<typeof setTimeout> };
type Guard = () => Promise<void> | void;
export type BrowserAuth = ReturnType<typeof createBrowserAuth>;
export type AuthView = Pick<Authentication, 'state' | 'notification'>;
const integer = (value: unknown): value is number => Number.isSafeInteger(value);
const matches = (pattern: RegExp, value: unknown): value is string => typeof value === 'string' && pattern.test(value);

/** An exact correlation callback never establishes the domain outcome. */
export function parseBrowserAuthReturn(value: unknown, ceremony: Pick<Ceremony, 'ceremony_id' | 'attempt_id'> & { completion: { return_uri: string } }) {
  for (const notification of NOTIFICATIONS) {
    if (typeof value === 'string' && value === `${ceremony.completion.return_uri}?ceremony_id=${ceremony.ceremony_id}&attempt_id=${ceremony.attempt_id}&notification=${notification}`) {
      return { ceremony_id: ceremony.ceremony_id, attempt_id: ceremony.attempt_id, notification };
    }
  }
  throw Error('authentication_unconfirmed');
}

function validRecord(value: unknown): value is JournalEntry {
  return exact(value, ['task_id', 'ceremony_id', 'attempt_id', 'fingerprint', 'expires_at', 'sequence', 'phase', 'notification',
    ...(isRecord(value) && value.phase === 'closed' ? ['closed_generation'] : [])])
    && matches(UUID, value.task_id) && matches(CEREMONY, value.ceremony_id) && matches(TOKEN, value.attempt_id) && matches(/^[a-f0-9]{64}$/u, value.fingerprint)
    && integer(value.expires_at) && value.expires_at > 0 && matches(UUID, value.sequence)
    && oneOf(value.phase, ['opening', 'unknown', 'returned', 'closed'])
    && (value.phase !== 'closed' || matches(UUID, value.closed_generation))
    && (value.phase === 'returned' ? oneOf(value.notification, NOTIFICATIONS) : value.notification === null);
}

/** Journal only bounded correlation. Entry URLs, returned URLs and API errors are never stored. */
export function createBrowserAuth({ chromeApi, hostedOrigin, now = Date.now, onRemoved = () => {}, onCreated = () => {}, onStage = () => {}, onLifecycle = () => {} }: {
  chromeApi: typeof chrome; hostedOrigin: string | null; now?: () => number;
  onRemoved?: (elapsed: number) => void; onCreated?: (elapsed: number) => void;
  onStage?: (taskId: string, phase: string) => void; onLifecycle?: (phase: string) => void;
}) {
  const active = new Map<string, LivePopup>(), listeners = new Set<() => void>();
  const launching = new Map<symbol, number>(), watchers = new Set<() => void>();
  let disposed = false;
  const executor = new SerialExecutor();
  const serial = executor.run.bind(executor);
  const changed = () => { for (const listener of listeners) listener(); };
  async function save(records: JournalEntry[]) {
    await chromeApi.storage.local.set({ [BROWSER_AUTH_KEY]: records });
    if (records.length) await chromeApi.alarms.create(ALARM, { when: Math.min(...records.map(value => value.expires_at)) });
    else await chromeApi.alarms.clear(ALARM);
  }
  async function load() {
    const saved: unknown = (await chromeApi.storage.local.get(BROWSER_AUTH_KEY))[BROWSER_AUTH_KEY] ?? [];
    if (!Array.isArray(saved) || saved.length > 8 || JSON.stringify(saved).length > 8192
      || !saved.every(validRecord) || new Set(saved.map(value => value.task_id)).size !== saved.length) throw Error('authentication_unavailable');
    const records = saved.filter(value => value.expires_at > now());
    for (const [key, value] of active) if (value.expires_at <= now()) { active.delete(key); retire(value, 'popup-expiry-requested'); }
    if (records.length !== saved.length) await save(records);
    return records;
  }
  async function binding(payload: Payload) {
    if (disposed || !isPayload(payload) || payload.task.purpose !== 'browser.authentication'
      || payload.extension_id !== chromeApi.runtime.id || typeof hostedOrigin !== 'string'
      || !payload.ceremony || payload.creator_account_id === null) throw Error('authentication_unavailable');
    const ceremony = payload.ceremony, origin = new URL(hostedOrigin);
    const entryPrefix = hostedOrigin + '/onboarding/browser-ceremonies/';
    const entryReference = ceremony.entry_url.slice(entryPrefix.length).replace(/\/passkey-enrollment$/u, '');
    if (origin.protocol !== 'https:' || origin.origin !== hostedOrigin || origin.username || origin.password
      || ceremony.completion.mode !== 'extension-auth-flow'
      || ceremony.completion.return_uri !== `https://${chromeApi.runtime.id}.chromiumapp.org/${PATH}`
      || chromeApi.identity?.getRedirectURL(PATH) !== ceremony.completion.return_uri
      || !ceremony.entry_url.startsWith(entryPrefix)
      || !TOKEN.test(entryReference)
      || !TOKEN.test(ceremony.attempt_id)) throw Error('authentication_unavailable');
    const expires_at = Math.floor(Math.min(payload.task.expires_at * 1000, Date.parse(ceremony.expires_at)));
    if (expires_at <= now() || expires_at - now() > 1800000) throw Error('task_expired');
    // Keep insertion order stable for fingerprints recorded by earlier workers.
    const task: Partial<Task> = { ...payload.task };
    delete task.admission_generation;
    delete task.state;
    const immutableCeremony = { ...ceremony };
    delete immutableCeremony.preparation_recovery;
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(JSON.stringify({ task,
      extension_id: payload.extension_id, entry_source: payload.entry_source, participant: payload.participant,
      creator_account_id: payload.creator_account_id, ceremony: immutableCeremony })));
    return { task_id: payload.task.task_id, ceremony_id: ceremony.ceremony_id, attempt_id: ceremony.attempt_id, expires_at,
      fingerprint: Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('') };
  }
  async function popups(): Promise<Record<string, SavedPopup>> {
    const saved = (await chromeApi.storage.session?.get(BROWSER_AUTH_POPUP_KEY))?.[BROWSER_AUTH_POPUP_KEY] ?? {};
    const valid = (saved: unknown): saved is Record<string, SavedPopup> => saved !== null && typeof saved === 'object' && !Array.isArray(saved) && Object.keys(saved).length <= 8
      && Object.entries(saved).every(([taskId, value]) => UUID.test(taskId)
        && exact(value, ['admission_generation', 'sequence', 'window_id']) && matches(UUID, value.admission_generation)
        && matches(UUID, value.sequence) && integer(value.window_id));
    return valid(saved) ? saved : {};
  }
  async function rememberPopup(taskId: string, value: SavedPopup | null) {
    const saved = await popups();
    if (value === null) delete saved[taskId]; else saved[taskId] = value;
    await chromeApi.storage.session?.set({ [BROWSER_AUTH_POPUP_KEY]: saved });
  }
  /** After a worker restart: remove only the window saved for this exact task, generation and sequence. */
  async function retireSaved(record: JournalEntry, generation: string) {
    const saved = (await popups())[record.task_id];
    if (!saved || saved.admission_generation !== generation || saved.sequence !== record.sequence) return false;
    const started = now();
    await rememberPopup(record.task_id, null);
    onLifecycle('popup-saved-end-requested');
    await Promise.resolve().then(() => chromeApi.windows.remove(saved.window_id)).then(() => onRemoved(now() - started))
      .catch(() => undefined);
    return true;
  }
  function find(records: JournalEntry[], expected: Binding) {
    const record = records.find(value => value.task_id === expected.task_id);
    if (record && (record.fingerprint !== expected.fingerprint || record.ceremony_id !== expected.ceremony_id || record.attempt_id !== expected.attempt_id
      || record.expires_at !== expected.expires_at)) throw Error('task_changed');
    return record;
  }
  function recoverClosed(record: JournalEntry, payload: Payload) {
    return record?.phase === 'closed' && payload.ceremony?.preparation_recovery === true
      && record.closed_generation !== payload.task.admission_generation;
  }
  function view(record: JournalEntry | undefined, payload: Payload): AuthView {
    if (!record) return { state: 'idle', notification: null };
    if (record.phase === 'closed') return { state: recoverClosed(record, payload) ? 'idle' : 'closed', notification: null };
    if (record.phase === 'opening' && active.get(record.task_id)?.sequence === record.sequence) return { state: 'opening', notification: null };
    return { state: 'checking', notification: { ceremony_id: record.ceremony_id, attempt_id: record.attempt_id,
      notification: record.phase === 'returned' ? record.notification ?? 'unavailable' : 'unavailable' } };
  }
  async function finish(expected: Binding, sequence: string, closed: boolean, generation: string) {
    if (disposed) return;
    const records = await load(), record = find(records, expected);
    if (!record || record.sequence !== sequence || active.get(record.task_id)?.sequence !== sequence) return;
    record.phase = closed ? 'closed' : 'unknown';
    if (closed) record.closed_generation = generation;
    record.notification = null;
    active.delete(record.task_id);
    await save(records); changed();
  }
  /** Watches one popup window. Only its removal by the customer, or a failed creation, settles it. */
  function watch(entry: LivePopup, settle: (closed: boolean) => void) {
    let done = false;
    const stop = () => { done = true; watchers.delete(stop); chromeApi.windows.onRemoved.removeListener(removed); };
    const outcome = (closed: boolean) => { if (!done) { stop(); settle(closed); } };
    const removed = (windowId: number) => {
      if (entry.windowId !== null && windowId === entry.windowId) {
        onLifecycle('popup-close-observed');
        void rememberPopup(entry.task_id, null).catch(() => undefined);
        outcome(true);
      }
    };
    entry.stop = stop;
    watchers.add(stop);
    chromeApi.windows.onRemoved.addListener(removed);
    return { fail: () => outcome(false) };
  }
  /** Removes a popup whose sign-in is over. The extension's own removal is never closure. */
  function retire(entry: LivePopup, phase = 'popup-end-requested') {
    entry.retired = true; entry.stop?.();
    entry.retirementPhase = phase;
    const { windowId } = entry;
    if (integer(windowId)) {
      const started = now();
      onLifecycle(phase);
      void rememberPopup(entry.task_id, null).catch(() => undefined);
      void Promise.resolve().then(() => chromeApi.windows.remove(windowId)).then(() => onRemoved(now() - started))
        .catch(() => undefined);
    }
  }
  // Waiting windows by accepted operation. A customer's removal is kept until
  // the deadline, so the ceremony dispatched for it records closure instead of opening.
  const waiting = new Map<string, Waiting>();
  const saveWaiting = () => Promise.resolve(chromeApi.storage.session?.set({ [BROWSER_AUTH_WAITING_KEY]:
    Object.fromEntries([...waiting].filter(([, value]) => integer(value.windowId) && !value.closed)
      .map(([key, value]) => [key, value.windowId])) })).catch(() => undefined);
  function dropWaiting(operationId: string, entry: Waiting) {
    if (waiting.get(operationId) !== entry) return;
    waiting.delete(operationId); clearTimeout(entry.timer); syncWaiting();
    const { windowId } = entry;
    if (!entry.closed && integer(windowId)) {
      onLifecycle('popup-waiting-end-requested');
      void Promise.resolve().then(() => chromeApi.windows.remove(windowId)).catch(() => undefined);
    }
    void saveWaiting();
  }
  function takeWaiting(operationId: string) {
    const entry = waiting.get(operationId);
    if (!entry) return null;
    waiting.delete(operationId); clearTimeout(entry.timer); syncWaiting();
    void saveWaiting();
    return entry;
  }
  const waitingRemoved = (windowId: number) => {
    for (const entry of waiting.values()) if (entry.windowId === windowId && !entry.closed) {
      onLifecycle('popup-close-observed'); entry.closed = true; void saveWaiting();
    }
  };
  let listening = false;
  // Listens for removals only while a waiting window exists.
  function syncWaiting() {
    if (waiting.size > 0 && !listening) { listening = true; chromeApi.windows.onRemoved.addListener(waitingRemoved); }
    else if (waiting.size === 0 && listening) { listening = false; chromeApi.windows.onRemoved.removeListener(waitingRemoved); }
  }
  const alarm = (value: chrome.alarms.Alarm) => {
    if (value.name === ALARM) void serial(async () => { await load(); changed(); }).catch(() => undefined);
  };
  chromeApi.alarms.onAlarm.addListener(alarm);
  void serial(async () => {
    // Waiting windows from an earlier worker can no longer be adopted.
    const saved = (await chromeApi.storage.session?.get(BROWSER_AUTH_WAITING_KEY))?.[BROWSER_AUTH_WAITING_KEY];
    if (saved !== null && typeof saved === 'object' && !Array.isArray(saved) && Object.keys(saved).length <= 8) {
      for (const [key, windowId] of Object.entries(saved)) {
        if (UUID.test(key) && integer(windowId)) {
          onLifecycle('popup-waiting-restart-requested');
          await Promise.resolve().then(() => chromeApi.windows.remove(windowId)).catch(() => undefined);
        }
      }
    }
    if (saved !== undefined) await chromeApi.storage.session?.set({ [BROWSER_AUTH_WAITING_KEY]: {} });
  }).catch(() => undefined);
  void serial(async () => {
    const records = await load();
    if (records.length) await chromeApi.alarms.create(ALARM, { when: Math.min(...records.map(value => value.expires_at)) });
  }).catch(() => undefined);
  /** Opens one attempt's popup, adopting its waiting window when there is one. */
  async function open(payload: Payload, guard: Guard) {
    if (!payload?.ceremony) throw Error('authentication_unavailable');
    const started = now();
    const expected = await binding(payload), records = await load();
    let record = find(records, expected);
    await guard();
    if (disposed || expected.expires_at <= now()) throw Error('task_expired');
    // Reuse a live flow or a callback journaled by an earlier build. A lost worker can only
    // reopen this same ceremony after another explicit customer action.
    if (record && (active.has(record.task_id) || record.phase === 'returned'
      || record.phase === 'closed' && !recoverClosed(record, payload))) {
      const windowId = active.get(record.task_id)?.windowId;
      const extra = waiting.get(payload.task.operation_id);
      if (extra) dropWaiting(payload.task.operation_id, extra);
      if (integer(windowId)) await Promise.resolve().then(() => chromeApi.windows.update(windowId, { focused: true })).catch(() => undefined);
      return view(record, payload);
    }
    if (!record) {
      if (records.length >= 8) throw Error('authentication_unavailable');
      record = { ...expected, sequence: crypto.randomUUID(), phase: 'opening', notification: null }; records.push(record);
    }
    const operationId = payload.task.operation_id;
    // The customer closed this attempt's waiting window: the attempt is closed without opening.
    const closedWaiting = async () => {
      takeWaiting(operationId);
      Object.assign(record, { sequence: crypto.randomUUID(), phase: 'closed', notification: null,
        closed_generation: payload.task.admission_generation });
      await save(records); changed();
      return view(record, payload);
    };
    if (waiting.get(operationId)?.closed) return closedWaiting();
    Object.assign(record, { sequence: crypto.randomUUID(), phase: 'opening', notification: null });
    delete record.closed_generation;
    await save(records);
    await guard();
    if (disposed || expected.expires_at <= now()) throw Error('task_expired');
    if (waiting.get(operationId)?.closed) return closedWaiting();
    onStage(payload.task.task_id, 'open-guarded');
    const placeholder = takeWaiting(operationId);
    const sequence = record.sequence;
    const entry: LivePopup = { task_id: record.task_id, admission_generation: payload.task.admission_generation, sequence, expires_at: record.expires_at, windowId: null, retired: false, stop: null };
    active.set(record.task_id, entry);
    const popup = watch(entry, closed => {
      void serial(() => finish(expected, sequence, closed, payload.task.admission_generation)).catch(() => changed());
    });
    const url = payload.ceremony.entry_url + PRESENTATION;
    if (placeholder !== null && integer(placeholder.windowId) && integer(placeholder.tabId)) {
      // The waiting window becomes this attempt's popup. Its removal from here on is closure.
      const { windowId, tabId } = placeholder;
      entry.windowId = windowId;
      onStage(payload.task.task_id, 'navigate-sent');
      void Promise.resolve()
        .then(() => chromeApi.tabs.update(tabId, { url, active: true }))
        .then(() => {
          onCreated(now() - started);
          if (entry.retired) { retire(entry, entry.retirementPhase); return; }
          return rememberPopup(record.task_id, { admission_generation: payload.task.admission_generation,
            sequence, window_id: windowId }).catch(() => undefined);
        })
        .catch(() => {
          popup.fail();
          onLifecycle('popup-navigation-failed');
          void Promise.resolve().then(() => chromeApi.windows.remove(windowId)).catch(() => undefined);
        });
      changed(); return view(record, payload);
    }
    onStage(payload.task.task_id, 'navigate-sent');
    void Promise.resolve()
      .then(() => chromeApi.windows.create({ type: 'popup', url, focused: true, ...POPUP_SIZE }))
      .then(created => {
        if (!integer(created?.id)) throw Error('authentication_unconfirmed');
        onCreated(now() - started);
        entry.windowId = created.id;
        if (entry.retired) { retire(entry, entry.retirementPhase); return; }
        return rememberPopup(record.task_id, { admission_generation: payload.task.admission_generation,
          sequence, window_id: created.id }).catch(() => undefined);
      })
      .catch(() => popup.fail());
    changed(); return view(record, payload);
  }
  return Object.freeze({
    hasLiveFlow() { return [...launching.values(), ...[...active.values()].map(value => value.expires_at)]
      .some(deadline => deadline > now()); },
    subscribe(listener: () => void) { listeners.add(listener); return () => listeners.delete(listener); },
    read(payload: Payload) { return serial(async () => view(find(await load(), await binding(payload)), payload)); },
    /** Opens, or ends, the waiting window of one accepted sign-in operation. It opens no ceremony. */
    waiting(kind: 'open' | 'end', value: unknown) {
      return serial(async () => {
        if (disposed || !exact(value, kind === 'open' ? ['operation_id', 'expires_at'] : ['operation_id'])
          || !matches(UUID, value.operation_id)) return;
        const operationId = value.operation_id;
        if (kind === 'end') {
          const entry = waiting.get(operationId);
          if (entry) dropWaiting(operationId, entry);
          return;
        }
        if (kind !== 'open' || !integer(value.expires_at)) return;
        const deadline = Math.min(value.expires_at * 1000, now() + WAITING_LIMIT_MS);
        if (deadline <= now() || waiting.has(operationId) || waiting.size >= 8) return;
        const entry: Waiting = { windowId: null, tabId: null, closed: false };
        waiting.set(operationId, entry); syncWaiting();
        entry.timer = setTimeout(() => dropWaiting(operationId, entry), deadline - now());
        try {
          const created = await chromeApi.windows.create({ type: 'popup', url: chromeApi.runtime.getURL(WAITING_PAGE),
            focused: true, ...POPUP_SIZE });
          const tabId = created?.tabs?.[0]?.id;
          if (!integer(created?.id) || !integer(tabId)) throw Error('authentication_unconfirmed');
          const windowId = created.id;
          entry.windowId = windowId; entry.tabId = tabId;
          if (waiting.get(operationId) !== entry) {
            onLifecycle('popup-waiting-end-requested');
            await Promise.resolve().then(() => chromeApi.windows.remove(windowId)).catch(() => undefined);
            return;
          }
          await saveWaiting();
        } catch {
          if (waiting.get(operationId) === entry) { waiting.delete(operationId); clearTimeout(entry.timer); syncWaiting(); }
        }
      });
    },
    launch(payload: Payload, guard: Guard) {
      const reservation = Symbol();
      launching.set(reservation, Math.min(payload?.task?.expires_at * 1000, Date.parse(payload?.ceremony?.expires_at ?? '')));
      return serial(() => open(payload, guard).catch(error => {
        // A refused dispatch never leaves its waiting window behind.
        const extra = waiting.get(payload?.task?.operation_id);
        if (extra) dropWaiting(payload.task.operation_id, extra);
        throw error;
      })).finally(() => launching.delete(reservation));
    },
    /** The browser task for this ceremony is over. Its popup is removed and the outcome stays uncertain. */
    retire(payload: Payload, source: 'helper' | 'paired') {
      return serial(async () => {
        const records = await load(), record = find(records, await binding(payload));
        if (record && ['helper', 'paired'].includes(source)) onLifecycle(`popup-${source}-end-received`);
        const entry = record && active.get(record.task_id);
        if (!record || !entry || entry.sequence !== record.sequence) {
          if (record && record.phase === 'opening' && await retireSaved(record, payload.task.admission_generation)) {
            record.phase = 'unknown'; record.notification = null;
            await save(records); changed();
          }
          return;
        }
        retire(entry);
        record.phase = 'unknown'; record.notification = null;
        active.delete(record.task_id);
        await save(records); changed();
      });
    },
    /** A paired end for a task this worker no longer holds in memory. Never records closure. */
    retireTask({ task_id, admission_generation }: Pick<Task, 'task_id' | 'admission_generation'>) {
      return serial(async () => {
        if (disposed || !UUID.test(task_id) || !UUID.test(admission_generation)) return;
        const records = await load(), record = records.find(value => value.task_id === task_id);
        if (!record || record.phase !== 'opening') return;
        onLifecycle('popup-paired-end-received');
        const entry = active.get(task_id);
        if (entry) {
          if (entry.sequence !== record.sequence || entry.admission_generation !== admission_generation) return;
          retire(entry); active.delete(task_id);
        } else if (!await retireSaved(record, admission_generation)) return;
        record.phase = 'unknown'; record.notification = null;
        await save(records); changed();
      });
    },
    dispose() {
      disposed = true; for (const stop of [...watchers]) stop(); active.clear(); launching.clear(); listeners.clear();
      for (const entry of waiting.values()) clearTimeout(entry.timer);
      waiting.clear(); syncWaiting();
      chromeApi.alarms.onAlarm.removeListener(alarm);
    },
  });
}
