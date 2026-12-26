export const savedDataUrl = '/?view=saved-data';
export const expiredAccessTitle = 'Account authorization has expired';
export const expiredAccessDescription = 'New capture and analysis are paused on this computer.';
export const savedDataLinkText = 'Open saved data with your passkey';

function entryOf(result) {
  if (result?.available === false) return 'unavailable';
  if (result?.available === true) return result.authorization_expired === true ? 'authorization-expired' : 'available';
  return 'unknown';
}

export async function savedDataEntry(signal, request = fetch) {
  try {
    const response = await request('/api/v1/saved-data/available', {
      method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal,
    });
    if (response.ok) return entryOf(await response.json());
    // Where the program refuses, there is nothing to open. During setup it answers 404.
    if (response.status < 500) return 'unavailable';
  } catch {
    // A failed local check cannot establish either ownership or expiry.
  }
  return 'unknown';
}

const followers = new Set();

/** The streams of the program push the entry. A page asks when it has no stream. */
export function receiveSavedEntry(data) {
  const entry = entryOf(JSON.parse(data));
  followers.forEach(({ settle }) => settle(entry));
}

export function invalidateSavedEntry() {
  followers.forEach(({ check }) => check());
}

/** Asks at the start, when the page wakes up, and until an answer arrives. */
export function followSavedEntry(receive) {
  let active, timer, delay = 2000;
  function stop() {
    clearTimeout(timer);
    active?.abort();
    active = undefined;
  }
  function again() {
    stop();
    timer = setTimeout(check, delay);
    delay = Math.min(2 * delay, 30_000);
  }
  function settle(entry) {
    if (entry === 'unknown') again();
    else {
      // An answer that is still on its way is older.
      stop();
      delay = 2000;
    }
    receive(entry);
  }
  function check() {
    if (active) return;
    clearTimeout(timer);
    const { signal } = active = new AbortController();
    timer = setTimeout(again, 8000);
    void savedDataEntry(signal).then(entry => {
      if (!signal.aborted) settle(entry);
    });
  }
  const follower = { check, settle };
  followers.add(follower);
  window.addEventListener('pageshow', check);
  window.addEventListener('focus', check);
  check();
  return () => {
    stop();
    followers.delete(follower);
    window.removeEventListener('pageshow', check);
    window.removeEventListener('focus', check);
  };
}
