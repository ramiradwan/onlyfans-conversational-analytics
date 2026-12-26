import { PORT, exact, isObservation, isAuthentication, isPairingComparison, isSavedPairing, isPairingCompleted, sameTask } from '../../shared/browser-tasks/wire.mts';

/** Only the real browser helper imports runtime.connect. Discovery is not absence. */
export const FOCUS_TIMEOUT_MS = 2000;
/** The answers of an extension that can't take a task yet, from one that doesn't know the task to one set up for another account. */
const ANSWERS = ['task_changed', 'unavailable', 'needs-consent', 'needs-permission', 'needs-account', 'profile_mismatch', 'account_mismatch'];
/** With `prepare`, the port only reads ahead for a sign-in still being prepared. It is silent until `attach`.
 * A `saved` extension that knows the task keeps it. Otherwise each of `extensions` is asked in turn until one
 * is set up. Without one, the task goes to the first of those that are furthest along. It then stays there. */
export function connectExtension({ payload, extensions, saved = false, receive, runtime = globalThis.chrome?.runtime, timeout = 5000, prepare = false }) {
  let port, timer, heartbeat, closed = false, last = null, finishing = false, finishResolve = null;
  let focusResolve = null, focusTimer = null, refused = false, preparing = prepare, decided = false, best = null;
  const others = Object.keys(extensions ?? {}).filter(id => id !== payload.extension_id);
  const own = value => exact(value, ['type', 'task_id', 'admission_generation'])
    && value.task_id === payload.task.task_id && value.admission_generation === payload.task.admission_generation;
  const close = () => {
    if (closed) return;
    closed = true; clearTimeout(timer); clearInterval(heartbeat);
    finishResolve?.(false); finishResolve = null;
    clearTimeout(focusTimer); focusResolve?.(false); focusResolve = null;
    try { port?.disconnect(); } catch { /* disconnected */ }
  };
  /** Asks the next extension and returns true, unless this answer decides which one takes the task. */
  const asksNext = answer => {
    const rank = ANSWERS.indexOf(answer);
    if (decided || last || answer && (saved ? answer !== 'task_changed' : rank < 0)) return false;
    if (answer && !(best?.rank >= rank)) best = { id: payload.extension_id, rank };
    decided = others.length === 0;
    const id = decided ? best?.id : others.shift();
    if (!id || id === payload.extension_id) return false;
    const abandoned = port;
    clearTimeout(timer); port = null;
    try { abandoned?.disconnect(); } catch { /* disconnected */ }
    payload = { ...payload, extension_id: id };
    begin();
    return true;
  };
  // A port lost while it only read ahead reports nothing. The helper attaches on a fresh port instead.
  const unavailable = (state = last ? 'connection_lost' : 'unavailable') => {
    if (closed || state === 'unavailable' && asksNext()) return;
    close();
    if (!finishing && !preparing) receive({ state });
  };
  const begin = () => {
    if (!preparing) timer = setTimeout(unavailable, timeout);
    try { open(); } catch { queueMicrotask(unavailable); }
  };
  function open() {
    if (!runtime?.connect) throw new Error('unavailable');
    const current = port = runtime.connect(payload.extension_id, { name: PORT });
    // An abandoned port has no say in the attempt after it.
    port.onDisconnect.addListener(() => { void runtime.lastError; if (port === current) { refused = false; unavailable(); } });
    port.onMessage.addListener(value => {
      if (closed || preparing || port !== current) return;
      if (finishing) {
        if (!['finished', 'refused'].includes(value?.type)) return;
        const exactFinish = exact(value, ['type', 'task_id', 'admission_generation']) && value.type === 'finished'
          && value.task_id === payload.task.task_id && value.admission_generation === payload.task.admission_generation;
        finishResolve?.(exactFinish); finishResolve = null; close(); return;
      }
      if (exact(value, ['type', 'reason']) && value.type === 'refused'
        && ['profile_mismatch', 'account_mismatch', 'task_expired', 'task_changed', 'unavailable'].includes(value.reason)) {
        if (asksNext(value.reason)) return;
        // The extension keeps a refused port briefly so this helper can ask to be closed.
        const kept = port;
        refused = true; closed = true; clearTimeout(timer); clearInterval(heartbeat);
        clearTimeout(focusTimer); focusResolve?.(false); focusResolve = null;
        timer = setTimeout(() => { refused = false; try { kept.disconnect(); } catch { /* disconnected */ } }, timeout);
        receive({ state: value.reason === 'unavailable' ? 'extension_refused' : value.reason }); return;
      }
      if (last && focusResolve && own(value) && value.type === 'focused') {
        clearTimeout(focusTimer); focusResolve(true); focusResolve = null; return;
      }
      if (last && exact(value, ['type', 'task_id', 'admission_generation']) && value.type === 'pong'
        && value.task_id === payload.task.task_id && value.admission_generation === payload.task.admission_generation) {
        clearTimeout(timer); return;
      }
      if (last && isAuthentication(value, payload)) {
        clearTimeout(timer); receive({ state: 'auth_' + value.state, notification: value.notification }); return;
      }
      if (last && isPairingComparison(value, payload)) {
        clearTimeout(timer); receive({ state: 'pairing_compare', comparison_code: value.comparison_code }); return;
      }
      if (last && isSavedPairing(value, payload)) {
        clearTimeout(timer); receive({ state: 'pairing_saved' }); return;
      }
      if (last && isPairingCompleted(value, payload)) {
        clearTimeout(timer); receive({ state: 'pairing_completed' }); return;
      }
      if (!exact(value, ['type', 'observation']) || value.type !== 'state' || !isObservation(value.observation)
        || !sameTask(value.observation, payload.task) || value.observation.extension_id !== payload.extension_id) { unavailable('invalid_response'); return; }
      const observation = value.observation;
      if (last && (last.instance_id !== observation.instance_id || last.epoch !== observation.epoch
        || observation.revision < last.revision || (observation.revision === last.revision && JSON.stringify(last) !== JSON.stringify(observation)))) {
        unavailable('invalid_response'); return;
      }
      if (asksNext(observation.state)) return;
      clearTimeout(timer); last = observation;
      // An idle MV3 worker closes its ports. Keep only this finite admitted task
      // live; these acknowledgements neither read account data nor renew expiry.
      heartbeat ??= setInterval(() => {
        timer = setTimeout(unavailable, timeout);
        try { port.postMessage({ type: 'ping', task_id: payload.task.task_id, admission_generation: payload.task.admission_generation }); }
        catch { unavailable(); }
      }, 20000);
      receive({ state: observation.state, observation });
    });
    port.postMessage({ type: preparing ? 'prepare' : 'attach', payload });
  }
  begin();
  function send(type) {
    if (closed || !last) return false;
    try { port.postMessage({ type, task_id: payload.task.task_id, admission_generation: payload.task.admission_generation }); return true; }
    catch { unavailable(); return false; }
  }
  return { get extensionId() { return payload.extension_id; }, attach(ready, handler) {
    // The same port attaches the task once its ceremony exists. A lost port returns false.
    if (!preparing || closed) return false;
    try { port.postMessage({ type: 'attach', payload: ready }); } catch { close(); return false; }
    payload = ready; receive = handler; preparing = false;
    timer = setTimeout(unavailable, timeout);
    return true;
  }, close() { if (!refused) close(); }, finish() {
    if (closed || finishing || !last) return Promise.resolve(false);
    finishing = true; clearTimeout(timer); clearInterval(heartbeat);
    return new Promise(resolve => {
      finishResolve = resolve;
      timer = setTimeout(close, timeout);
      if (!send('finish')) close();
    });
  }, focus() {
    if (closed || !last || focusResolve) return Promise.resolve(false);
    return new Promise(resolve => {
      focusResolve = resolve;
      focusTimer = setTimeout(() => { focusResolve = null; resolve(false); }, FOCUS_TIMEOUT_MS);
      if (!send('focus')) { clearTimeout(focusTimer); focusResolve = null; resolve(false); }
    });
  }, end() {
    // Asks the extension to close this exact helper document. Only after a refusal or while attached.
    if (!refused && (closed || !last)) return false;
    try {
      port.postMessage({ type: 'close', task_id: payload.task.task_id, admission_generation: payload.task.admission_generation });
    } catch { return false; }
    refused = false; closed = true; clearInterval(heartbeat);
    return true;
  }, open: () => send('open'), authenticate() {
    return payload.task.purpose === 'browser.authentication' && ['ready', 'paused'].includes(last?.state) && send('authenticate');
  }, pair() {
    return payload.task.purpose === 'browser.pairing-confirmation' && ['ready', 'paused'].includes(last?.state) && send('pair');
  }, replacePairing() {
    return payload.task.purpose === 'browser.pairing-confirmation' && ['ready', 'paused'].includes(last?.state) && send('replace-pairing');
  } };
}

/** Asks the extension for the local waiting window of a sign-in task still being prepared.
 * The window lasts while this port is open or until the ceremony opens in it. It carries no ceremony. */
export function openWaiting({ payload, runtime = globalThis.chrome?.runtime }) {
  let port = null;
  try {
    if (!runtime?.connect) return { close() {} };
    port = runtime.connect(payload.extension_id, { name: PORT });
    port.onDisconnect.addListener(() => { void runtime.lastError; port = null; });
    port.postMessage({ type: 'waiting', payload });
  } catch { port = null; }
  return { close() { const current = port; port = null; try { current?.disconnect(); } catch { /* disconnected */ } } };
}

/** One fresh port after the first one died: attach and finish, or only ask to end this helper. */
export function reattachExtension({ payload, type, runtime = globalThis.chrome?.runtime, timeout = 5000 }) {
  if (!['finish', 'close'].includes(type)) return Promise.resolve(false);
  return new Promise(resolve => {
    let port, done = false;
    const end = result => {
      if (done) return;
      done = true; clearTimeout(timer);
      try { port?.disconnect(); } catch { /* disconnected */ }
      resolve(result);
    };
    const timer = setTimeout(() => end(false), timeout);
    try {
      port = runtime.connect(payload.extension_id, { name: PORT });
      port.onDisconnect.addListener(() => { void runtime.lastError; end(false); });
      port.onMessage.addListener(value => {
        if (type === 'finish' && exact(value, ['type', 'task_id', 'admission_generation']) && value.type === 'finished'
          && value.task_id === payload.task.task_id && value.admission_generation === payload.task.admission_generation) end(true);
      });
      if (type === 'close') { port.postMessage({ type: 'end', payload }); return; }
      port.postMessage({ type: 'attach', payload });
      port.postMessage({ type, task_id: payload.task.task_id, admission_generation: payload.task.admission_generation });
    } catch { end(false); }
  });
}
