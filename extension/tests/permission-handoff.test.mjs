import { DESKTOP_HANDOFF_WINDOW_KEY } from '../contracts/browser.mts';
import assert from 'node:assert/strict';
import test from 'node:test';
import { createHandoffFinisher, historyHandoffReady } from '../ui/handoff.mts';

test('permission completion closes only the exact recorded compact window', async () => {
  const url = 'chrome-extension://fixture/options.html#history';
  globalThis.location = { href: url };
  for (const [type, windowId, savedUrl, expected] of [
    ['popup', 9, url, true], ['normal', 9, url, false], ['popup', 10, url, false], ['popup', 9, `${url}-other`, false],
  ]) {
    const calls = [];
    globalThis.chrome = {
      storage: { session: { async get() { return { [DESKTOP_HANDOFF_WINDOW_KEY]: { window_id: windowId, url: savedUrl } }; },
        async remove() { calls.push('cleared'); } } },
      windows: { async getCurrent() { return { id: 9, type }; }, async remove(id) { calls.push(id); } },
      tabs: { create() { assert.fail('permission completion must not create a dashboard tab'); } },
    };
    const finish = createHandoffFinisher(() => true);
    await Promise.all([finish(), finish()]);
    assert.deepEqual(calls, expected ? [9, 'cleared'] : []);
  }
});

test('ordinary settings and unconfirmed history choices never finish a handoff', () => {
  const model = { pairing: { state: 'paired' }, status: { history_choice_revision: 'A', history_permission: true, onlyfans_permission: true } };
  for (const hash of ['', '#connection', '#data', '#history']) {
    globalThis.location = { hash };
    assert.equal(historyHandoffReady(model), hash === '#history');
  }
  for (const status of [null, { ...model.status, history_choice_revision: null },
    { ...model.status, history_permission: false }, { ...model.status, onlyfans_permission: false }]) {
    assert.equal(historyHandoffReady({ ...model, status }), false);
  }
  assert.equal(historyHandoffReady({ ...model, pairing: { state: 'unavailable' } }), false);
});

test('permission lost while checking the saved window leaves the handoff open for a later grant', async () => {
  const url = 'chrome-extension://fixture/options.html#history';
  globalThis.location = { href: url };
  let allowed = true;
  const calls = [];
  globalThis.chrome = {
    storage: { session: {
      async get() { allowed = false; return { [DESKTOP_HANDOFF_WINDOW_KEY]: { window_id: 9, url } }; },
      async remove() { calls.push('cleared'); },
    } },
    windows: { async getCurrent() { return { id: 9, type: 'popup' }; }, async remove(id) { calls.push(id); } },
  };
  const finish = createHandoffFinisher(() => allowed);
  await finish();
  assert.deepEqual(calls, []);
  allowed = true;
  chrome.storage.session.get = async () => ({ [DESKTOP_HANDOFF_WINDOW_KEY]: { window_id: 9, url } });
  await finish();
  assert.deepEqual(calls, [9, 'cleared']);
});
