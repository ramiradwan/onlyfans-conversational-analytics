import {
  UI_OPEN_SURFACE_MESSAGE_TYPE,
  DESKTOP_HANDOFF_WINDOW_KEY,
  UI_HISTORY_CHOICE_MESSAGE_TYPE,
  UI_TRANSITION_MESSAGE_TYPE,
  UI_CLEAR_PREVIEW_MESSAGE_TYPE,
  UI_DELETE_LOCAL_DATA_MESSAGE_TYPE,
  LEGAL_ACTIVATION_STATUS_MESSAGE_TYPE,
} from '../contracts/browser.mts';
import { hasExactKeys, isRecord, oneOf } from '../contracts/values.mts';
import { SerialExecutor } from './operation-scope.mts';

// Packaged UI admission and navigation. These checks do not authorize capture.
const PAGES = ['setup', 'options'] as const;

export function uiSurface(sender: chrome.runtime.MessageSender | undefined, chromeApi: typeof chrome) {
  if (sender?.id !== chromeApi.runtime.id || typeof sender.url !== 'string'
    || (sender.frameId !== undefined && sender.frameId !== 0)) return null;
  const url = sender.url;
  return PAGES.find((page) => {
    const base = chromeApi.runtime.getURL(`${page}.html`);
    return url === base || url.startsWith(`${base}#`);
  }) ?? null;
}

export function allowsUiMessage(sender: chrome.runtime.MessageSender, message: unknown, chromeApi: typeof chrome) {
  const surface = uiSurface(sender, chromeApi);
  if (!surface || !isRecord(message)) return false;
  if (message.type === UI_HISTORY_CHOICE_MESSAGE_TYPE) return surface === 'options';
  if (message.type === UI_DELETE_LOCAL_DATA_MESSAGE_TYPE || message.type === UI_CLEAR_PREVIEW_MESSAGE_TYPE) {
    return surface === 'options';
  }
  if (typeof message.type === 'string' && message.type.startsWith('ofca.legal-activation.')
    && message.type !== LEGAL_ACTIVATION_STATUS_MESSAGE_TYPE) return surface === 'setup';
  if (message.type === UI_TRANSITION_MESSAGE_TYPE) {
    if (message.mode === 'pause' || message.mode === 'resume') return surface === 'setup';
    if (message.mode === 'revoked') return surface === 'options';
  }
  return true;
}

export const DESKTOP_HANDOFF_STORAGE_KEY = 'desktop_handoff_v1';
const SECTIONS = Object.freeze({ setup: ['', 'full', 'desktop'], options: ['', 'connection', 'data', 'history'] });
const WINDOW_SIZE = Object.freeze({ width: 480, height: 760 });

export interface SurfaceRequest {
  surface: string;
  section?: string;
  presentation?: string;
  anchorTab?: { id: number; windowId: number } | null;
}

async function centredOn(chromeApi: typeof chrome, windowId: number) {
  try {
    const anchor = await chromeApi.windows.get(windowId);
    const valid = (value: unknown): value is number => typeof value === 'number' && Number.isInteger(value);
    if (!valid(anchor.left) || !valid(anchor.top) || !valid(anchor.width) || !valid(anchor.height)) return {};
    return {
      left: Math.max(0, anchor.left + Math.round((anchor.width - WINDOW_SIZE.width) / 2)),
      top: Math.max(0, anchor.top + Math.round((anchor.height - WINDOW_SIZE.height) / 2)),
    };
  } catch { return {}; }
}

// Reuse an existing page. Only windows created here acquire completion ownership.
export async function openSurfacePage(
  chromeApi: typeof chrome, { surface, section = '', presentation = 'tab', anchorTab = null }: SurfaceRequest,
) {
  if (!oneOf(surface, PAGES) || !SECTIONS[surface].includes(section)) throw new Error('page_unavailable');
  const base = chromeApi.runtime.getURL(`${surface}.html`);
  const url = base + (section ? `#${section}` : '');
  if (presentation === 'window' && anchorTab !== null) {
    await chromeApi.storage.session.set({
      [DESKTOP_HANDOFF_STORAGE_KEY]: { tab_id: anchorTab.id, window_id: anchorTab.windowId },
    });
  }
  const contexts = await chromeApi.runtime.getContexts({ contextTypes: ['TAB'] });
  const existing = contexts.find((context) => context.tabId >= 0
    && (context.documentUrl === base || context.documentUrl?.startsWith(`${base}#`)));
  if (existing) {
    // Opening Settings again must leave the single-task history permission page.
    const leaveHistory = surface === 'options' && !section && existing.documentUrl === base + '#history';
    await chromeApi.tabs.update(existing.tabId, { active: true, ...(section || leaveHistory ? { url } : {}) });
    if (presentation === 'window' && section) {
      const saved: unknown = (await chromeApi.storage.session.get?.([DESKTOP_HANDOFF_WINDOW_KEY]))?.[DESKTOP_HANDOFF_WINDOW_KEY];
      if (isRecord(saved) && saved.window_id === existing.windowId && saved.url === existing.documentUrl) {
        await chromeApi.storage.session.set({ [DESKTOP_HANDOFF_WINDOW_KEY]: { window_id: existing.windowId, url } });
      }
    }
    await chromeApi.windows.update(existing.windowId, { focused: true });
  } else if (presentation === 'window') {
    const opened = await chromeApi.windows.create({
      url, type: 'popup', focused: true, ...WINDOW_SIZE,
      ...(anchorTab ? await centredOn(chromeApi, anchorTab.windowId) : {}),
    });
    if (opened && Number.isInteger(opened.id)) await chromeApi.storage.session.set({
      [DESKTOP_HANDOFF_WINDOW_KEY]: { window_id: opened.id, url },
    });
  } else {
    await chromeApi.tabs.create({ url });
  }
}

// One worker serializes opens from all extension pages and the desktop port.
export function createSurfaceOpener(chromeApi = globalThis.chrome) {
  const queue = new SerialExecutor();
  return (request: SurfaceRequest) => queue.run(() => openSurfacePage(chromeApi, request));
}

export function registerSurfaceNavigation(chromeApi = globalThis.chrome,
  open: (request: SurfaceRequest) => Promise<unknown> = createSurfaceOpener(chromeApi),
) {
  chromeApi.runtime.onMessage.addListener((message: unknown, sender, reply) => {
    if (!isRecord(message) || message.type !== UI_OPEN_SURFACE_MESSAGE_TYPE || !uiSurface(sender, chromeApi)) return false;
    if (!hasExactKeys(message, ['type', 'surface', 'section']) || !oneOf(message.surface, PAGES)
      || !oneOf(message.section, message.surface === 'setup' ? ['', 'full'] : ['', 'connection', 'data'])) return false;
    void open({ surface: message.surface, section: message.section })
      .then(() => reply({ ok: true }), () => reply({ ok: false, code: 'page_unavailable' }));
    return true;
  });
  return open;
}
