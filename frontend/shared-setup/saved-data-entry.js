export const savedDataUrl = '/?view=saved-data';
export const expiredAccessTitle = 'Account authorization has expired';
export const expiredAccessDescription = 'New capture and analysis are paused on this computer.';
export const savedDataLinkText = 'Open saved data with your passkey';

export async function savedDataEntry(signal, request = fetch) {
  try {
    const response = await request('/api/v1/saved-data/available', {
      method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal,
    });
    if (response.ok) {
      const result = await response.json();
      if (result?.available === false) return 'unavailable';
      if (result?.available === true) return result.authorization_expired === true ? 'authorization-expired' : 'available';
    }
  } catch {
    // A failed local check cannot establish either ownership or expiry.
  }
  return 'unknown';
}

const followers = new Set();

export function invalidateSavedEntry() {
  followers.forEach(check => check());
}

export function followSavedEntry(receive) {
  let active, timer, dirty = false;
  function check() {
    if (active) { dirty = true; return; }
    clearTimeout(timer);
    dirty = false;
    const controller = active = new AbortController();
    timer = setTimeout(() => {
      controller.abort();
      active = undefined;
      check();
    }, 8000);
    void savedDataEntry(controller.signal).then(result => {
      if (controller.signal.aborted) return;
      clearTimeout(timer);
      active = undefined;
      timer = setTimeout(check, result === 'unknown' ? 2000 : 15000);
      if (dirty) check();
      receive(result);
    });
  }
  followers.add(check);
  window.addEventListener('pageshow', check);
  window.addEventListener('focus', check);
  check();
  return () => {
    clearTimeout(timer);
    active?.abort();
    followers.delete(check);
    window.removeEventListener('pageshow', check);
    window.removeEventListener('focus', check);
  };
}
