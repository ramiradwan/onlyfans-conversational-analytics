import { exact } from '../../shared/browser-tasks/wire.mts';
import { isRecord } from '../contracts/values.mts';
import { isId, isDraftScope } from '../contracts/workspace.mts';
import { NATIVE_LAUNCH_KEY, NATIVE_LAUNCH_TTL_MS } from './onboarding-native-launch.mts';

export const WORKSPACE_TAB_KEY = 'onboarding_workspace_tab_v1';
export type WorkspaceRoutes = { extension: string };
type WorkspaceTab = { id: number; windowId: number; url?: string | undefined; documentId?: string | undefined };

function fail(code: string): never { throw Error(code); }
function isTabId(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0;
}

/** Only an exact packaged URL with an opaque journey fragment can own a workspace. */
export function createWorkspaceTabs(chromeApi: typeof chrome, routes: WorkspaceRoutes, now: () => number) {
  const base = chromeApi.runtime.getURL('setup.html');
  if (!exact(routes, ['extension']) || routes.extension !== base) fail('workspace_routes_invalid');
  const reference = (journeyId: string) => {
    if (!isId(journeyId)) fail('workspace_reference_invalid');
    return `${base}#journey=${journeyId}`;
  };

  function parse(value: string | undefined) {
    const prefix = `${base}#journey=`;
    if (!value?.startsWith(prefix)) return null;
    const journeyId = value.slice(prefix.length);
    return isId(journeyId) && reference(journeyId) === value ? journeyId : null;
  }

  const storeTab = (tab: WorkspaceTab, journeyId: string) => chromeApi.storage.session.set({
    [WORKSPACE_TAB_KEY]: { version: 1, journey_id: journeyId, tab_id: tab.id, window_id: tab.windowId,
      ...(typeof tab.documentId === 'string' && tab.documentId ? { document_id: tab.documentId } : {}) },
  });
  const extensionContexts = async () => typeof chromeApi.runtime.getContexts === 'function'
    ? chromeApi.runtime.getContexts({ contextTypes: ['TAB'] }) : [];
  const getTab = async (id: number): Promise<WorkspaceTab> => {
    const tab = await chromeApi.tabs.get(id);
    const context = (await extensionContexts()).find(value => value.tabId === id && value.frameId === 0);
    return { id, windowId: tab.windowId, url: context ? context.documentUrl : tab.url, documentId: context?.documentId };
  };

  async function registeredTabs() {
    const tabs = new Map<number, WorkspaceTab & { journeyId: string }>();
    for (const context of await extensionContexts()) {
      if (context.frameId !== 0 || !isTabId(context.tabId) || tabs.has(context.tabId)) continue;
      const journeyId = parse(context.documentUrl);
      if (journeyId) tabs.set(context.tabId, {
        id: context.tabId, windowId: context.windowId, url: context.documentUrl, documentId: context.documentId, journeyId,
      });
    }
    return [...tabs.values()].sort((a, b) => a.id - b.id);
  }

  async function liveTab(journeyId: string) {
    const stored: unknown = (await chromeApi.storage.session.get(WORKSPACE_TAB_KEY))[WORKSPACE_TAB_KEY];
    if (isRecord(stored) && stored.version === 1 && stored.journey_id === journeyId && isTabId(stored.tab_id)) {
      try {
        const tab = await getTab(stored.tab_id);
        if (parse(tab.url) === journeyId) return tab;
      } catch { /* Closed tabs are recovered by an explicit open. */ }
    }
    return (await registeredTabs()).find(tab => tab.journeyId === journeyId) ?? null;
  }

  async function admit(sender: chrome.runtime.MessageSender, journeyId: string | undefined) {
    const parsed = parse(sender?.url);
    if (!parsed || sender.id !== chromeApi.runtime.id || (sender.frameId !== undefined && sender.frameId !== 0)) {
      fail('workspace_sender_invalid');
    }
    let tabId = sender.tab?.id;
    if (tabId === undefined && typeof sender.documentId === 'string') {
      const contexts = await chromeApi.runtime.getContexts({ documentIds: [sender.documentId], contextTypes: ['TAB'] });
      tabId = contexts.find(value => value.documentUrl === sender.url && value.tabId >= 0 && value.frameId === 0)?.tabId;
    }
    if (!isTabId(tabId)) fail('workspace_sender_invalid');
    if (parsed !== journeyId) fail('workspace_not_registered');
    const tab = await getTab(tabId);
    if (tab.url !== sender.url || tab.documentId && tab.documentId !== sender.documentId) fail('workspace_sender_stale');
    const owner = await liveTab(journeyId);
    if (owner?.id !== tab.id) fail('workspace_sender_not_owner');
    await storeTab(tab, journeyId);
    return tab;
  }

  async function pendingLaunch() {
    const launch: unknown = (await chromeApi.storage.session.get(NATIVE_LAUNCH_KEY))[NATIVE_LAUNCH_KEY];
    if (launch === undefined) return null;
    if (!exact(launch, ['version', 'journey_id', 'draft_scope', 'tab_id', 'document_id', 'url',
      'created_at', 'expires_at', 'phase']) || launch.version !== 1 || launch.phase !== 'pending'
      || !isId(launch.journey_id) || !isDraftScope(launch.draft_scope)
      || !isTabId(launch.tab_id) || typeof launch.document_id !== 'string'
      || !launch.document_id || launch.url !== reference(launch.journey_id)
      || typeof launch.created_at !== 'number' || !Number.isFinite(launch.created_at) || launch.created_at > now()
      || launch.expires_at !== launch.created_at + NATIVE_LAUNCH_TTL_MS) fail('task_changed');
    return { tab_id: launch.tab_id, url: launch.url, draft_scope: launch.draft_scope, journey_id: launch.journey_id };
  }

  async function inspectLaunchDocument(launch: {tab_id: number; url: string}) {
    // Intent is not a live task owner. Retire only an exactly identified or
    // confirmed replaced/closed document; an unavailable inspection fails closed.
    try {
      if (typeof chromeApi.runtime.getContexts !== 'function') fail('task_changed');
      const contexts = await extensionContexts();
      const current = contexts.filter(value => value.tabId === launch.tab_id && value.frameId === 0);
      if (current.length > 1) fail('task_changed');
      if (current.length === 1) {
        if (!current[0]?.documentId || !current[0].documentUrl) fail('task_changed');
        return;
      }
      const tabs = await chromeApi.tabs.query({});
      const tab = tabs.find(value => value.id === launch.tab_id);
      if (tab && (!tab.url || tab.url === launch.url)) fail('task_changed');
    } catch { fail('task_changed'); }
  }
  async function focus(existing: WorkspaceTab | null, journeyId: string) {
    const selected = existing ?? await chromeApi.tabs.create({ url: reference(journeyId), active: true });
    if (!isTabId(selected.id)) fail('workspace_unavailable');
    await storeTab({ ...selected, id: selected.id }, journeyId);
    if (existing) await chromeApi.tabs.update(existing.id, { active: true });
    await chromeApi.windows.update(selected.windowId, { focused: true });
    return selected.id;
  }

  return { reference, storeTab, registeredTabs, liveTab, admit, pendingLaunch, inspectLaunchDocument, focus };
}
