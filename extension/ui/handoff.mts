import { DESKTOP_HANDOFF_WINDOW_KEY } from '../contracts/browser.mts';

import { isRecord } from '../contracts/values.mts';

async function readHandoff(): Promise<unknown> {
  const values = await chrome.storage.session.get([DESKTOP_HANDOFF_WINDOW_KEY]);
  return values[DESKTOP_HANDOFF_WINDOW_KEY];
}

// Only a compact window opened for the desktop app closes itself.
export function createHandoffFinisher() {
  let finishing = false;
  return async function finish() {
    if (finishing) return;
    finishing = true;
    try {
      const current = await chrome.windows.getCurrent();
      const saved = await readHandoff();
      if (current?.type !== 'popup' || current.id === undefined || !isRecord(saved) || saved.window_id !== current.id || saved.url !== location.href) {
        finishing = false;
        return;
      }
      await chrome.windows.remove(current.id);
      const latest = await readHandoff();
      if (isRecord(latest) && latest.window_id === saved.window_id && latest.url === saved.url) {
        await chrome.storage.session.remove([DESKTOP_HANDOFF_WINDOW_KEY]);
      }
    } catch { finishing = false; }
  };
}
