import { FOCUS_MESSAGE_TYPE } from '../contracts/browser.mts';

// A covered window can regain focus just before it becomes visible.
// Either event may complete the transition to a focused, visible page.
export function reportBrowserFocus(event: Event) {
  if (!event.isTrusted || !document.hasFocus() || document.visibilityState !== 'visible') return;
  try {
    void chrome.runtime.sendMessage({ type: FOCUS_MESSAGE_TYPE }).catch(() => undefined);
  } catch { /* The content script can outlive a reloaded extension. */ }
}
