import { CONSENT_STORAGE_KEY } from './consent-state.mts';
import { OBSERVER_STATE_TYPE, ONLYFANS_ORIGIN_PATTERN } from '../contracts/browser.mts';
import type { DropCounters } from '../transport/acquisition-types.mts';
import type { QueueDrops } from '../capture/content-reports.mts';
import { isRecord } from '../contracts/values.mts';
import { SerialExecutor } from './operation-scope.mts';
import { CAPTURE_CONTROLLER_VERSION, PAGE_CONTROL_MESSAGE_TYPE, PAGE_CONTROL_VERSION, isPageStatus, type PageStatus, type CaptureMode } from '../capture/envelopes.mts';

export const TAB_CLOSED_KEY = 'onlyfans_tab_closed';
const SESSION_KEY = 'onlyfans_tab_session';
const SITE = 'https://onlyfans.com/';
interface TabSession {
  ids: number[]; // Site pins only. Removal events carry no URL or pinned flag.
  touched: number[];
  startup: boolean;
  fallback?: number;
  lastLoad?: number;
  quiet?: boolean;
  browserSession?: string;
}
const sleeping = (tab: chrome.tabs.Tab) => tab.discarded || tab.frozen || tab.status === 'unloaded';
type Scheduler = Pick<typeof globalThis, 'setTimeout' | 'clearTimeout'>;
interface ObserverOptions {
  chromeApi: typeof chrome;
  scheduler?: Scheduler;
  changed?: () => void;
}
interface ObservedTab {
  id: number;
  errorPage?: boolean;
  discarded: boolean;
  frozen: boolean;
  status: PageStatus | null;
  document_id: string | null;
  pending_document_id?: string | null;
}
function ownedUrl(value: string | undefined) {
  try { return value !== undefined && new URL(value).origin === 'https://onlyfans.com'; } catch { return false; }
}

// A retired bridge cannot silence the hook it left behind. Run in the
// isolated world so delayed cleanup can see a replacement bridge.
function silenceHook(current: string, type: string, version: number, action: string) {
  const origin = window.location.origin;
  if (origin !== 'https://onlyfans.com') return;
  const bridge: typeof globalThis & { __OFCA_CAPTURE_BRIDGE_CONTROLLER__?: { version: string } } = globalThis;
  if (bridge.__OFCA_CAPTURE_BRIDGE_CONTROLLER__?.version === current && chrome.runtime?.id) return;
  // Version 2 listeners can resume each other after a pause. Retire that hook.
  window.postMessage({ type, version: 2, action: 'stop' }, origin);
  window.postMessage({ type, version, action }, origin);
}

function observedTab(id: number, tab: chrome.tabs.Tab, prior?: ObservedTab): ObservedTab {
  // Chrome's Tab.status describes page loading and must never overwrite observer status.
  return { ...prior, id, discarded: tab.discarded || tab.status === 'unloaded', frozen: tab.frozen,
    status: prior?.status ?? null, document_id: prior?.document_id ?? null };
}

function validDrops(value: unknown): value is QueueDrops {
  return isRecord(value) && typeof value.document === 'string' && value.document.length < 128
    && typeof value.expired === 'number' && Number.isSafeInteger(value.expired) && value.expired >= 0
    && typeof value.rejected === 'number' && Number.isSafeInteger(value.rejected) && value.rejected >= 0;
}

export class DocumentObserverCoordinator {
  private readonly chrome: typeof chrome;
  private readonly scheduler: Scheduler;
  private readonly changed: () => void;
  private readonly operations = new SerialExecutor();
  private tabs = new Map<number, ObservedTab>();
  private mode: CaptureMode | null = null;
  private paused = false;
  private generation = 0;
  private dropTotals: DropCounters = { expired: 0, rejected: 0 };
  private readonly dropDocuments = new Map<number, QueueDrops>();
  private closed = false;
  private deleting = false;
  private readonly touched = new Set<number>();
  private revision = 0;
  private session: TabSession | null = null;
  private started = false;

  private async load() {
    if (!this.session) {
      const [local, session] = await Promise.all([this.chrome.storage.local.get([TAB_CLOSED_KEY, CONSENT_STORAGE_KEY]),
        this.chrome.storage.session?.get([SESSION_KEY])]);
      this.closed = local[TAB_CLOSED_KEY] !== false;
      const saved = session?.[SESSION_KEY] as TabSession | undefined;
      // Chromium can restore an empty session after a forced exit without onStartup.
      const prior: unknown = local[CONSENT_STORAGE_KEY];
      const startup = !!this.chrome.storage.session && isRecord(prior)
        && (prior.mode === 'full' || (prior.mode === 'paused' && prior.resume_mode === 'full'));
      this.session = saved ?? { ids: [], touched: [], startup };
      for (const id of this.session.touched) this.touched.add(id);
    }
    return this.session;
  }

  private async save(state: TabSession) {
    if (this.deleting) return;
    state.touched = state.ids.filter(id => this.touched.has(id));
    await this.chrome.storage.session?.set({ [SESSION_KEY]: state });
  }

  private async setClosed(value: boolean) {
    if (this.closed === value || this.deleting) return;
    await this.chrome.storage.local.set({ [TAB_CLOSED_KEY]: value });
    this.closed = value;
    this.changed();
  }

  private event(work: (state: TabSession) => Promise<void>) {
    void this.operations.run(async () => {
      if (!this.deleting) await work(await this.load());
    }).catch(() => undefined);
  }

  private track(tab: chrome.tabs.Tab) {
    const id = tab.id;
    if (id === undefined) return;
    if (tab.active) this.touched.add(id);
    this.event(async state => {
      // Chromium also reports an unpin immediately before removal. Only a
      // surviving tab can release the pin before onRemoved handles its close.
      if (!tab.pinned && state.ids.includes(id)) await this.chrome.tabs.get(id);
      state.ids = state.ids.filter(value => value !== id);
      if (tab.pinned) {
        state.ids.push(id);
        state.startup = false;
        await this.setClosed(false);
      } else if (state.fallback === id) delete state.fallback;
      await this.save(state);
    });
  }

  private removed(id: number, closedPin: boolean) {
    ++this.revision;
    this.tabs.delete(id);
    this.touched.delete(id);
    this.event(async state => {
      if (!state.ids.includes(id)) return;
      state.ids = state.ids.filter(value => value !== id);
      if (state.fallback === id) delete state.fallback;
      if (closedPin && !state.ids.length) await this.setClosed(true);
      await this.save(state);
    });
    this.changed();
  }

  private async mayLoad(generation: number, automatic = true) {
    return await this.chrome.permissions.contains({ origins: [ONLYFANS_ORIGIN_PATTERN] })
      && (!automatic || globalThis.navigator?.onLine !== false) && generation === this.generation
      && !this.paused && (this.mode === 'identity' || this.mode === 'full');
  }

  async discover() {
    const tabs = await this.chrome.tabs.query({ url: [ONLYFANS_ORIGIN_PATTERN] });
    const discovered = new Map<number, ObservedTab>();
    const pins: number[] = [];
    for (const tab of tabs) {
      if (tab.id === undefined) continue;
      if (tab.active) this.touched.add(tab.id);
      if (tab.pinned) pins.push(tab.id);
      discovered.set(tab.id, observedTab(tab.id, tab, this.tabs.get(tab.id)));
    }
    this.tabs = discovered;
    if (!this.deleting) {
      const state = await this.load();
      if (pins.length) {
        state.ids = pins;
        state.startup = false;
        await this.setClosed(false);
      }
      await this.save(state);
    }
    return tabs.filter(tab => tab.pinned);
  }

  private async createPin(generation: number, automatic?: () => Promise<boolean>) {
    const state = await this.load();
    const revision = this.revision;
    const window = await this.chrome.windows.getLastFocused({ windowTypes: ['normal'] });
    if (window.type !== 'normal' || window.incognito || window.id === undefined) return;
    const tabs = await this.chrome.tabs.query({ url: [ONLYFANS_ORIGIN_PATTERN] });
    if (tabs.some(tab => tab.pinned) || (automatic && !await automatic())
      || !await this.mayLoad(generation, !!automatic) || revision !== this.revision) return;
    const tab = await this.chrome.tabs.create({ url: SITE, pinned: true, active: false, windowId: window.id });
    if (automatic && tab.id !== undefined) state.fallback = tab.id;
  }

  openPin() {
    const generation = this.generation;
    return this.operations.run(async () => {
      await this.createPin(generation);
      if (!(await this.discover()).length) throw new Error('attachment_unavailable');
    });
  }

  private recoverable(tab: chrome.tabs.Tab) {
    if (tab.id === undefined || !tab.pinned || tab.active || tab.pendingUrl || !ownedUrl(tab.url)) return false;
    if (tab.frozen) return tab.url === SITE && !this.touched.has(tab.id);
    return sleeping(tab) || (!!this.tabs.get(tab.id)?.errorPage && !this.touched.has(tab.id));
  }

  reconcileTabs(confirmed: () => Promise<boolean>) {
    const generation = this.generation;
    return this.operations.run(async () => {
      if (this.deleting) return;
      const state = await this.load();
      const pins = await this.discover();
      if (this.closed || !await this.mayLoad(generation)) return;
      if (state.startup && !pins.length && await confirmed()) return this.createPin(generation, confirmed);
      const id = state.fallback;
      const running = pins.filter(t => t.id !== undefined && !sleeping(t) && t.status === 'complete'
        && !t.pendingUrl && !this.tabs.get(t.id)?.errorPage);
      if (id !== undefined && running.some(t => t.id !== id)) {
        const revision = this.revision;
        const tab = await this.chrome.tabs.get(id);
        if (tab.pinned && !tab.active && !this.touched.has(id)
          && revision === this.revision && generation === this.generation) {
          state.ids = state.ids.filter(value => value !== id);
          delete state.fallback;
          await this.chrome.tabs.remove(id);
          await this.save(state);
        }
        return;
      }
      if (running.length) return;
      const candidates = pins.filter(tab => this.recoverable(tab));
      const lost = candidates.find(tab => tab.url === SITE) ?? candidates[0];
      if (lost?.id === undefined || (state.lastLoad !== undefined && Date.now() - state.lastLoad < 900_000)
        || !await confirmed() || !await this.mayLoad(generation)) return;
      state.lastLoad = Date.now();
      await this.save(state);
      const tab = await this.chrome.tabs.get(lost.id);
      if (this.recoverable(tab) && generation === this.generation) await this.chrome.tabs.update(lost.id, { url: SITE });
    });
  }

  // Invoked at the connector's final reload boundary, after its visibility and draft checks.
  reloadQuietly(id: number, signal: AbortSignal, reserve: (browserSession: string, signal: AbortSignal) => Promise<void>) {
    const generation = this.generation;
    return this.operations.run(async () => {
      const state = await this.load();
      const blocked = () => Object.assign(new Error('Tab unavailable'), { code: 'refresh_unsafe' });
      if (state.quiet || this.touched.has(id) || !await this.mayLoad(generation)) throw blocked();
      state.browserSession ??= crypto.randomUUID();
      await reserve(state.browserSession, signal);
      state.quiet = true;
      await this.save(state);
      if (!await this.mayLoad(generation)) throw blocked();
      const tab = await this.chrome.tabs.get(id);
      signal.throwIfAborted();
      if (!tab.pinned || tab.active !== false || tab.pendingUrl || !ownedUrl(tab.url) || sleeping(tab)
        || generation !== this.generation || this.touched.has(id)) throw blocked();
      await this.chrome.tabs.update(id, { url: SITE });
    });
  }
  constructor({ chromeApi, scheduler = globalThis, changed = () => {} }: ObserverOptions) {
    this.chrome = chromeApi;
    this.scheduler = scheduler;
    this.changed = changed;
  }

  private async bounded<T>(work: Promise<T>, ms = 1000) {
    let timer: number | undefined;
    try {
      return await Promise.race([work, new Promise<null>((resolve) => {
        timer = this.scheduler.setTimeout(() => resolve(null), ms);
      })]);
    } finally { if (timer !== undefined) this.scheduler.clearTimeout(timer); }
  }

  start() {
    if (this.started) return; this.started = true;
    this.chrome.windows?.onRemoved?.addListener(() => this.event(async state => {
      if ((await this.chrome.windows.getAll({ windowTypes: ['normal'] })).length) return;
      state.startup = true;
      delete state.quiet;
      delete state.browserSession;
      await this.save(state);
    }));
    this.chrome.tabs?.onCreated?.addListener(tab => {
      if (tab.id === undefined || !ownedUrl(tab.url) && !ownedUrl(tab.pendingUrl)) return;
      ++this.revision;
      this.tabs.set(tab.id, observedTab(tab.id, tab));
      this.track(tab);
      this.changed();
    });
    this.chrome.tabs?.onUpdated?.addListener((id, change, tab) => {
      const prior = this.tabs.get(id);
      if (!prior && !ownedUrl(tab?.url ?? change.url)) return;
      if (change.url && !ownedUrl(change.url)) { this.removed(id, false); return; }
      if (!prior || change.url || change.pinned !== undefined) {
        ++this.revision;
        this.track(tab);
      }
      const next = observedTab(id, tab, prior);
      if (change.status === 'loading' || change.url) {
        next.errorPage = false;
        next.pending_document_id = prior?.document_id ?? prior?.pending_document_id ?? null;
        next.status = null; next.document_id = null;
        if (next.pending_document_id && this.mode && !this.paused) {
          void this.bounded(this.chrome.tabs.sendMessage(id, { type: PAGE_CONTROL_MESSAGE_TYPE,
            version: PAGE_CONTROL_VERSION, action: 'status' }, { documentId: next.pending_document_id })).catch(() => undefined);
        }
      }
      this.tabs.set(id, next);
      this.changed();
      // Frozen tabs missed the update and may thaw without another load.
      if (change.frozen === false || (change.status === 'complete' && this.mode && !this.paused)) {
        const generation = this.generation;
        void this.operations.run(() => this.attach(id, generation)).catch(() => undefined);
      }
    });
    this.chrome.tabs?.onRemoved?.addListener((id, info) => this.removed(id, info?.isWindowClosing === false));
    this.chrome.tabs?.onActivated?.addListener(({ tabId }) => {
      this.touched.add(tabId);
      this.event(async state => { if (state.ids.includes(tabId)) await this.save(state); });
    });
    this.chrome.tabs?.onReplaced?.addListener((added, removed) => {
      ++this.revision;
      this.tabs.delete(removed);
      if (this.touched.has(removed)) this.touched.add(added);
      const generation = this.generation;
      void this.operations.run(async () => {
        await this.discover();
        if (generation === this.generation && this.tabs.has(added)) await this.attach(added, generation);
      }).catch(() => undefined);
      this.changed();
    });
  }
  async resetForDeletion() {
    this.deleting = true;
    this.mode = null;
    this.dropTotals = { expired: 0, rejected: 0 }; this.dropDocuments.clear();
    this.invalidate();
    await this.operations.drain();
    this.session = null; this.touched.clear(); this.closed = false;
  }

  invalidate() {
    ++this.generation;
    this.paused = true;
    for (const tab of this.tabs.values()) {
      tab.status = null;
      try { void this.chrome.tabs.sendMessage(tab.id, { type: PAGE_CONTROL_MESSAGE_TYPE, version: PAGE_CONTROL_VERSION, action: 'pause' }, { frameId: 0 }).catch(() => undefined); } catch {}
    }
    this.changed();
  }
  configure(mode: CaptureMode | null, paused = false) {
    this.start(); const generation = ++this.generation; this.mode = mode; this.paused = paused;
    if (mode) this.deleting = false;
    return this.operations.run(async () => {
      await this.discover();
      if (generation !== this.generation) return;
      await Promise.all([...this.tabs.keys()].map((id) => this.attach(id, generation)));
      if (generation !== this.generation) return;
      this.changed();
    });
  }
  async attach(id: number, generation: number) {
    const tab = this.tabs.get(id);
    if (!tab || generation !== this.generation) return;
    const mode = this.mode;
    if (!mode || this.paused) {
      tab.status = null;
      const current = () => {
        const latest = this.tabs.get(id);
        if (generation !== this.generation || !latest || latest.discarded || latest.frozen) return false;
        return !tab.document_id || !latest.document_id || tab.document_id === latest.document_id;
      };
      for (const action of mode ? ['pause', 'stop'] : ['stop']) {
        if (!current()) return;
        try {
          const reply: unknown = await this.bounded(this.chrome.tabs.sendMessage(id, { type: PAGE_CONTROL_MESSAGE_TYPE,
            version: PAGE_CONTROL_VERSION, action }, tab.document_id ? { documentId: tab.document_id } : { frameId: 0 }));
          if (isRecord(reply) && reply.ok === true) return;
        } catch { /* The isolated world may have been invalidated. */ }
      }
      if (!current()) return;
      const target = tab.document_id ? { tabId: id, documentIds: [tab.document_id] } : { tabId: id, frameIds: [0] };
      await this.bounded(this.chrome.scripting.executeScript({ target, world: 'ISOLATED', func: silenceHook,
        args: [CAPTURE_CONTROLLER_VERSION, PAGE_CONTROL_MESSAGE_TYPE, PAGE_CONTROL_VERSION, mode ? 'pause' : 'stop'] }))
        .catch(() => undefined);
      return;
    }
    if (tab.discarded || tab.frozen === true) { tab.status = null; return; }
    try {
      // MAIN is configured before the isolated bridge resumes. The latter checks
      // the committed consent epoch and discards its older delivery queue.
      await this.bounded(this.chrome.scripting.executeScript({ target: { tabId: id, frameIds: [0] },
        world: 'MAIN', files: [`page-hook-mode-${mode}.js`, 'page-hook.js'], injectImmediately: true }));
      if (generation !== this.generation) return;
      const documents = await this.bounded(this.chrome.scripting.executeScript({ target: { tabId: id, frameIds: [0] },
        world: 'ISOLATED', files: ['content.js'], injectImmediately: true }));
      if (generation !== this.generation) return;
      const document = documents?.find((value) => value.frameId === 0);
      tab.document_id = document?.documentId ?? null;
      const status: unknown = await this.bounded(this.chrome.tabs.sendMessage(id, { type: PAGE_CONTROL_MESSAGE_TYPE,
        version: PAGE_CONTROL_VERSION, action: 'status' }, document?.documentId ? { documentId: document.documentId } : { frameId: 0 }));
      if (generation !== this.generation || this.tabs.get(id) !== tab) return;
      tab.errorPage = false;
      tab.status = isPageStatus(status) && status.mode === mode ? status : null;
      await this.refreshDrops(id, generation);
    } catch (error) {
      if (generation !== this.generation) return;
      tab.status = null;
      tab.errorPage = error instanceof Error && error.message === 'Frame with ID 0 is showing error page';
    }
    this.changed();
  }
  async refreshDrops(id: number, generation = this.generation) {
    const tab = this.tabs.get(id); if (!tab) return;
    try {
      const drops: unknown = await this.bounded(this.chrome.tabs.sendMessage(id, { type: 'ofca.capture.queue.status' },
        tab.document_id ? { documentId: tab.document_id } : { frameId: 0 }));
      if (generation !== this.generation || this.tabs.get(id) !== tab || !validDrops(drops)) return;
      const saved = this.dropDocuments.get(id);
      const previous = saved?.document === drops.document ? saved : { expired: 0, rejected: 0 };
      for (const key of ['expired', 'rejected'] as const) this.dropTotals[key] += Math.max(0, drops[key] - previous[key]);
      this.dropDocuments.set(id, drops); this.changed();
    } catch {}
  }
  observe(message: unknown, sender: chrome.runtime.MessageSender) {
    if (!isRecord(message) || message.type !== OBSERVER_STATE_TYPE || Object.keys(message).length !== 2 || !isPageStatus(message.status)
      || sender?.id !== this.chrome.runtime.id || sender.frameId !== 0 || !ownedUrl(sender.url)) return false;
    if (sender.tab?.id === undefined) return false;
    const tab = this.tabs.get(sender.tab.id);
    if (!tab?.document_id && sender.documentLifecycle !== 'active') return false;
    if (sender.documentLifecycle !== undefined && sender.documentLifecycle !== 'active') return false;
    if (!tab || sender.documentId !== (tab.document_id ?? tab.pending_document_id)
      || !sender.documentId || message.status.mode !== this.mode || this.paused) return false;
    tab.document_id = sender.documentId; tab.pending_document_id = null;
    tab.status = structuredClone(message.status); this.changed();
    // A closed page socket is a status, not a reason to open another platform
    // tab. The existing document and the bounded signer own their recovery.
    return true;
  }
  drain() { return this.operations.drain(); }

  snapshot() {
    const tabs = [...this.tabs.values()];
    // Lifecycle updates can leave the last active report cached while a tab cannot run.
    const attached = tabs.some(tab => !tab.frozen && !tab.discarded
      && tab.status?.active === true && tab.status.mode === this.mode);
    return { tabs, drops: { ...this.dropTotals }, drop_sources: Object.fromEntries(this.dropDocuments), attached,
      closed: this.closed && !tabs.length && !!this.mode };
  }
}
