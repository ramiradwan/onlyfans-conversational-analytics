import { FOCUS_MESSAGE_TYPE } from '../contracts/browser.mts';

// Returning to the same browser window does not always change its window ID.
// Only report an actual foreground document, never a status read.
export function reportBrowserFocus(event: Event) {
  if (!event.isTrusted || !document.hasFocus() || document.visibilityState !== 'visible') return;
  try {
    void chrome.runtime.sendMessage({ type: FOCUS_MESSAGE_TYPE }).catch(() => undefined);
  } catch { /* The content script can outlive a reloaded extension. */ }
}
