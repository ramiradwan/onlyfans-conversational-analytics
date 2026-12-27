import { ONLYFANS_ORIGIN_PATTERN } from '../contracts/browser.mts';
import { PAGE_CONTROL_MESSAGE_TYPE, PAGE_CONTROL_VERSION, type CaptureMode } from '../capture/envelopes.mts';
import { type ConsentState, isActiveMode } from './consent-state.mts';
import type { DocumentObserverCoordinator } from './document-observer.mts';

type Script = chrome.scripting.RegisteredContentScript;
export type Scheduler = Pick<typeof globalThis, 'setTimeout' | 'clearTimeout'>;

function contentScriptsFor(mode: CaptureMode | null): Script[] {
  if (!mode) return [];
  return [
    {
      id: `ofca-${mode}-main`,
      matches: [ONLYFANS_ORIGIN_PATTERN],
      js: [`page-hook-mode-${mode}.js`, 'page-hook.js'],
      runAt: 'document_start',
      allFrames: false,
      persistAcrossSessions: true,
      world: 'MAIN',
    },
    {
      id: `ofca-${mode}-isolated`,
      matches: [ONLYFANS_ORIGIN_PATTERN],
      js: ['content.js'],
      runAt: 'document_start',
      allFrames: false,
      persistAcrossSessions: true,
      world: 'ISOLATED',
    },
  ];
}

function sameScripts(left: Script[], right: Script[]) {
  const signatures = (scripts: Script[]) => scripts.map((script) => JSON.stringify({
    id: script.id,
    matches: [...(script.matches ?? [])].sort(),
    excludeMatches: [...(script.excludeMatches ?? [])].sort(),
    js: script.js ?? [],
    css: script.css ?? [],
    runAt: script.runAt ?? 'document_idle',
    world: script.world ?? 'ISOLATED',
    allFrames: script.allFrames === true,
    matchOriginAsFallback: script.matchOriginAsFallback === true,
    persistAcrossSessions: script.persistAcrossSessions !== false,
  })).sort();
  return JSON.stringify(signatures(left)) === JSON.stringify(signatures(right));
}

export class ContentAttachment {
  private readonly chromeApi: typeof chrome;
  private readonly scheduler: Scheduler;
  private readonly observer: DocumentObserverCoordinator;
  scriptMode: CaptureMode | null = null;
  documentReset = false;

  constructor(chromeApi: typeof chrome, scheduler: Scheduler, observer: DocumentObserverCoordinator) {
    this.chromeApi = chromeApi;
    this.scheduler = scheduler;
    this.observer = observer;
  }

  hasPermission() {
    return this.chromeApi.permissions.contains({ origins: [ONLYFANS_ORIGIN_PATTERN] });
  }

  async removePermissions() {
    const permissions = this.chromeApi.permissions;
    const site = { origins: [ONLYFANS_ORIGIN_PATTERN] };
    const history: chrome.permissions.Permissions = { permissions: ['webRequest'] };
    const remaining = () => Promise.all([permissions.contains(site), permissions.contains(history)]);
    const [hasSite, hasHistory] = await remaining();
    if (hasSite === false && hasHistory === false) return;
    await permissions.remove({ ...(hasSite && site), ...(hasHistory && history) });
    // A combined contains() is false even when one permission remains.
    if ((await remaining()).some(granted => granted !== false)) throw new Error('permission_remove_failed');
  }

  async #onlyFansTabs() {
    try {
      return await this.chromeApi.tabs.query({ url: [ONLYFANS_ORIGIN_PATTERN] });
    } catch {
      return [];
    }
  }

  // A bounded identity refresh cannot hold up Pause or the next binding retry.
  async #messageTabs(action: 'reset_identity' | 'refresh_identity', isCurrent: () => boolean) {
    const tabs = await this.#onlyFansTabs();
    if (!isCurrent()) return;
    const refresh = action === 'refresh_identity';
    await Promise.all(tabs.map(async tab => {
      if (typeof tab.id !== 'number' || !Number.isInteger(tab.id) || refresh && (tab.frozen || tab.discarded)) return;
      let timer: number | undefined;
      try {
        await Promise.race([
          this.chromeApi.tabs.sendMessage(tab.id, {
            type: PAGE_CONTROL_MESSAGE_TYPE, version: PAGE_CONTROL_VERSION, action,
          }, { frameId: 0 }),
          new Promise<void>(resolve => { timer = this.scheduler.setTimeout(resolve, refresh ? 2_000 : 1_000); }),
        ]);
      } catch {
        // Only the observer owns attachment recovery.
      } finally {
        if (timer !== undefined) this.scheduler.clearTimeout(timer);
      }
    }));
  }

  async refreshIdentity(isCurrent: () => boolean) {
    if (await this.hasPermission()) await this.#messageTabs('refresh_identity', isCurrent);
  }

  async sync(mode: CaptureMode | null, state: ConsentState, isCurrent: () => boolean) {
    if (state.mode === 'paused' && isActiveMode(state.resume_mode)
      && await this.hasPermission()) mode = state.resume_mode;
    if (!isCurrent()) return;
    const desired = contentScriptsFor(mode);
    this.scriptMode = mode;
    const registered = await this.chromeApi.scripting.getRegisteredContentScripts();
    const owned = registered.filter((entry) => entry.id.startsWith('ofca-'));
    if (!isCurrent()) return;
    if (!mode) await this.observer.configure(null);
    if (!sameScripts(owned, desired)) {
      if (owned.length) await this.chromeApi.scripting.unregisterContentScripts({ ids: owned.map((entry) => entry.id) });
      if (desired.length) await this.chromeApi.scripting.registerContentScripts(desired);
    }
    // Register future documents before attaching to existing ones or opening the
    // single inactive helper. Definitions changing never requires navigation.
    if (this.documentReset) await this.#messageTabs('reset_identity', isCurrent);
    if (mode && isCurrent()) await this.observer.configure(mode, state.mode === 'paused');
    if (isCurrent()) this.documentReset = false;
  }
}
