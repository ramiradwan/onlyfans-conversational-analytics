import assert from 'node:assert/strict';
import test from 'node:test';

import { createPageIdentity } from '../capture/page-identity.mts';
import { DocumentObserverCoordinator } from '../runtime/document-observer.mts';
import { createProvisioningIdentityBridge } from '../transport/provisioning-identity.mts';

const SITE = 'https://onlyfans.com/';
const MINUTE = 60_000;
const START = 1_800_000_000_000;
const turn = () => new Promise(resolve => setImmediate(resolve));
const event = () => {
  const listeners = new Set();
  return { addListener: fn => listeners.add(fn), removeListener: fn => listeners.delete(fn),
    emit(...args) { for (const fn of listeners) fn(...args); } };
};
const area = values => ({
  async get(keys, callback) {
    const found = structuredClone(Object.fromEntries([keys].flat().filter(key => key in values).map(key => [key, values[key]])));
    callback?.(found);
    return found;
  },
  async set(update, callback) { Object.assign(values, structuredClone(update)); callback?.(); },
});

/** One browser with the site's pages in it. The page's account reading, the worker's account and our tab are the real ones. */
function browser(t, { tabs: opened = [] } = {}) {
  t.mock.timers.enable({ apis: ['Date', 'setTimeout'], now: START });
  const tabs = new Map(), pages = new Map(), did = [];
  const chromeApi = {
    runtime: { id: 'synthetic-extension-id' },
    storage: { local: area({ onlyfans_tab_closed: false, ofca_consent_v1: { mode: 'full' } }), session: area({}) },
    permissions: { contains: async () => true },
    windows: { async getLastFocused() { return { id: 1, type: 'normal' }; }, async getAll() { return [{ id: 1 }]; }, async update() {} },
    scripting: { async executeScript({ target }) { return [{ frameId: 0, documentId: pages.get(target.tabId).documentId }]; } },
    tabs: {
      async query() { return structuredClone([...tabs.values()].filter(tab => !tab.incognito)); },
      async get(id) { if (!tabs.has(id)) throw new Error('No tab'); return structuredClone(tabs.get(id)); },
      async create({ url, pinned, active }) {
        const id = Math.max(20, ...tabs.keys()) + 1;
        did.push(`opens ${id}`);
        addTab({ id, url, pinned, active });
        load(id);
        return structuredClone(tabs.get(id));
      },
      async update(id, fields) {
        did.push(fields.active ? `shows ${id}` : `loads ${id}`);
        if (fields.active) chromeApi.tabs.onActivated.emit({ tabId: id });
        else load(id);
        return structuredClone(tabs.get(id));
      },
      async remove(id) { did.push(`removes ${id}`); close(id); },
      async sendMessage(id, { action }, { documentId } = {}) {
        const page = pages.get(id);
        if (!page || (documentId && documentId !== page.documentId)) throw new Error('No receiver');
        if (action === 'refresh_identity') page.identity.refreshIdentity();
        if (action === 'withdraw_identity') page.identity.awaitIdentity();
        return action === 'status' ? { mode: 'full', active: true, forwarding: true, ws2_socket_open: true } : { ok: true };
      },
    },
  };
  let documents = 0, worker;
  function addTab(fields) {
    const tab = { active: false, pinned: false, frozen: false, incognito: false, status: 'complete', url: SITE, windowId: 1, ...fields };
    tabs.set(tab.id, tab);
    chromeApi.tabs.onCreated?.emit(structuredClone(tab));
  }
  /** Another document in the tab. It has asked the site nothing yet. */
  function load(id, preloaded = false) {
    const tab = tabs.get(id), documentId = `document-${++documents}`;
    Object.assign(tab, { status: 'loading' });
    chromeApi.tabs.onUpdated?.emit(id, { status: 'loading' }, structuredClone(tab));
    const identity = createPageIdentity('full', message => {
      if (pages.get(id)?.documentId !== documentId) return;
      chromeApi.runtime.onMessage.emit(structuredClone(message), { id: chromeApi.runtime.id, frameId: 0, url: tab.url,
        tab: { id, incognito: tab.incognito }, documentId, documentLifecycle: 'active' }, () => {});
    });
    // A page that the browser loads ahead of the click reads its answers and reports them once it is shown.
    if (!preloaded) identity.resume();
    pages.set(id, { identity, documentId, preloaded });
    Object.assign(tab, { status: 'complete' });
    chromeApi.tabs.onUpdated?.emit(id, { status: 'complete' }, structuredClone(tab));
  }
  function close(id) {
    tabs.delete(id); pages.delete(id);
    chromeApi.tabs.onRemoved.emit(id, { isWindowClosing: false });
  }
  async function settle() {
    for (let i = 0; i < 60; i++) await turn();
    await worker.observer.drain();
  }
  async function startWorker() {
    worker?.identity.unregister();
    for (const name of ['onCreated', 'onUpdated', 'onActivated', 'onRemoved', 'onReplaced']) chromeApi.tabs[name] = event();
    chromeApi.windows.onRemoved = event();
    chromeApi.runtime.onMessage = event();
    const identity = createProvisioningIdentityBridge({ chromeApi, currentConsent: () => ({ mode: 'full', consent_epoch: '10000000-0000-4000-8000-000000000008' }) });
    const observer = new DocumentObserverCoordinator({ chromeApi, signedIn: identity.signedIn });
    worker = { identity, observer };
    identity.register();
    identity.onAccountChange(() => observer.identityChanged());
    await observer.configure('full');
    await settle();
  }
  const page = id => {
    /** The page asks the site who is signed in. The answer is given later. */
    const asks = () => {
      const { identity } = pages.get(id), read = identity.startIdentityRead();
      return async answer => {
        t.mock.timers.tick(10);
        if (typeof answer === 'number') identity.failIdentity(read, answer);
        else identity.updateCreatorIdentity('/api2/v2/users/me', { id: answer }, read, identity.requestOwnership());
        await settle();
      };
    };
    return {
      async asks() { t.mock.timers.tick(10); return asks(); },
      async names(account) { t.mock.timers.tick(10); await asks()(account); },
      /** Nobody is signed in. */
      async saysNobody() { t.mock.timers.tick(10); await asks()(401); },
      /** The site refuses the session on a request for something else. */
      async isRefused() { t.mock.timers.tick(10); pages.get(id).identity.withdrawIdentity(); await settle(); },
      async isShown() {
        t.mock.timers.tick(10);
        const current = pages.get(id);
        current.identity.awaitIdentity(current.preloaded);
        current.identity.resume();
        current.identity.refreshIdentity();
        await settle();
      },
      async closes() { t.mock.timers.tick(10); close(id); await settle(); },
      async loads() { t.mock.timers.tick(10); load(id); await settle(); },
    };
  };
  return {
    page, did, settle, startWorker,
    async opens(id, kind = {}) { addTab({ id, ...kind }); load(id); await settle(); return page(id); },
    async preloads(id) { addTab({ id }); load(id, true); await settle(); return page(id); },
    /** The creator presses "Open the OnlyFans tab". */
    async press() { const result = worker.observer.openPin(true); await settle(); await result; },
    /** The agreement opens our tab without a press. */
    async agrees() { const result = worker.observer.openPin(); await settle(); await result; },
    /** Time goes by, and the worker looks at the tabs as its alarm does. */
    async passes(ms) { t.mock.timers.tick(ms); await settle(); await worker.observer.reconcileTabs(async () => true); await settle(); },
    setClock(time) { t.mock.timers.setTime(time); },
    async knows() {
      const [account, signedIn] = [worker.identity.currentAccountId(), worker.identity.signedIn()];
      await settle();
      assert.equal((await signedIn).accountId, await account);
      return account;
    },
  };
}
const A = 'synthetic-first', B = 'synthetic-second';

test('showing an old page does not undo the newer refusal of another page', async t => {
  const site = browser(t);
  await site.startWorker();
  const pin = await site.opens(7, { pinned: true }), old = await site.preloads(8), third = await site.opens(9);
  await pin.names(A);
  await old.saysNobody();
  await third.names(A);
  assert.equal(await site.knows(), A);
  await pin.isRefused();
  assert.equal(await site.knows(), null);
  await old.isShown();
  assert.equal(await site.knows(), null, 'no page has asked for the account again');
  await third.names(A);
  assert.equal(await site.knows(), A);
});

test('closing the page that was refused does not let a slow answer undo the sign-out', async t => {
  for (const how of ['isRefused', 'saysNobody']) for (const ending of ['closes', 'loads']) {
    await t.test(`${how}, ${ending}`, async t => {
      const site = browser(t);
      await site.startWorker();
      const first = await site.opens(7), second = await site.opens(8), third = await site.opens(9);
      await first.names(A);
      await second.isRefused();
      const answer = await first.asks();
      await third[how]();
      await third[ending]();
      await answer(A);
      assert.equal(await site.knows(), null, 'asked for before the site refused the session');
      await first.names(A);
      assert.equal(await site.knows(), A);
    });
  }
});

test('an older sign-out that is reported late does not move the newer refusal back', async t => {
  const site = browser(t);
  await site.startWorker();
  const first = await site.opens(7), old = await site.preloads(8), third = await site.opens(9);
  await old.saysNobody();
  const answer = await first.asks();
  await third.isRefused();
  await third.closes();
  await old.isShown();
  await answer(A);
  assert.equal(await site.knows(), null);
});

test('a refusal counts although its page is gone before it is stored', async t => {
  const site = browser(t);
  await site.startWorker();
  const first = await site.opens(7), second = await site.opens(8);
  await first.names(A);
  await Promise.all([second.isRefused(), second.closes()]);
  assert.equal(await site.knows(), null);
  await site.startWorker();
  assert.equal(await site.knows(), null);
  await first.names(A);
  assert.equal(await site.knows(), A);
});

test('a slow answer from before the sign-out hides no page that says so', async t => {
  const site = browser(t);
  await site.startWorker();
  const first = await site.opens(7), second = await site.opens(8), third = await site.opens(9);
  await second.saysNobody();
  const answer = await first.asks();
  await third.isRefused();
  await third.closes();
  await answer(A);
  await site.press();
  assert.deepEqual(site.did, ['shows 8'], 'nobody is signed in there');
});

test('a slow answer from before the sign-out ends no page that has named the next account', async t => {
  const site = browser(t);
  await site.startWorker();
  const first = await site.opens(7), second = await site.opens(8);
  const answer = await first.asks();
  await second.isRefused();
  await second.names(B);
  assert.equal(await site.knows(), B);
  await answer(A);
  await first.closes();
  assert.equal(await site.knows(), B);
});

test('a changed clock neither revives an old name nor blocks a later sign-in', async t => {
  await t.test('set back during a request', async t => {
    const site = browser(t);
    await site.startWorker();
    const first = await site.opens(7), second = await site.opens(8);
    const answer = await first.asks();
    site.setClock(START - MINUTE);
    await second.saysNobody();
    await answer(A);
    assert.equal(await site.knows(), null);
    await second.closes();
    await site.startWorker();
    await site.passes(2 * MINUTE);
    assert.equal(await site.knows(), null, 'the clock has reached the time of the old request');
  });
  await t.test('set back after a sign-out', async t => {
    const site = browser(t);
    await site.startWorker();
    const first = await site.opens(7), second = await site.opens(8);
    await second.saysNobody();
    site.setClock(START - 60 * MINUTE);
    assert.equal(await site.knows(), null);
    await first.names(A);
    assert.equal(await site.knows(), A, 'the sign-in is later than the sign-out');
  });
});

test('our tab stays behind once its page has named the account, whatever another page says', async t => {
  const site = browser(t);
  await site.startWorker();
  const hers = await site.opens(8);
  await site.press();
  const answer = await site.page(21).asks();
  await hers.asks().then(fails => fails(500));
  await answer(A);
  assert.equal(await site.knows(), null, 'the two pages disagree');
  await site.passes(MINUTE);
  assert.deepEqual(site.did, ['opens 21']);
});

test('one press brings our tab forward when its page says that nobody is signed in, or nothing in time', async t => {
  for (const silent of [true, false]) await t.test(silent ? 'nothing' : 'nobody', async t => {
    const site = browser(t);
    await site.startWorker();
    await site.opens(8);
    await site.press();
    assert.deepEqual(site.did, ['opens 21']);
    await (silent ? site.passes(20_000) : site.page(21).saysNobody());
    assert.deepEqual(site.did, ['opens 21', 'shows 21']);
  });
});

/** Our tab is open and has named the account. */
async function ready(t) {
  const site = browser(t);
  await site.startWorker();
  const hers = await site.opens(8), other = await site.opens(9);
  await site.agrees();
  const ours = site.page(21);
  await ours.names(A);
  await site.passes(20 * MINUTE);
  assert.deepEqual(site.did.splice(0), ['opens 21']);
  return { site, hers, other, ours };
}

test('a slow answer from before the sign-out does not load our tab', async t => {
  const { site, hers, other, ours } = await ready(t);
  await ours.saysNobody();
  const answer = await hers.asks();
  await other.saysNobody();
  await answer(A);
  await site.passes(20 * MINUTE);
  assert.deepEqual(site.did, []);
});

for (const [name, next, where, how] of [
  ['the same account', A, 'ours', 'saysNobody'],
  ['another account', B, 'ours', 'saysNobody'],
  ['the same account, signed out on another tab', A, 'hers', 'saysNobody'],
  ['another account, signed out on another tab', B, 'hers', 'saysNobody'],
  ['the same account, refused on another tab', A, 'hers', 'isRefused'],
]) {
  test(`our tab loads again after every sign-in elsewhere that follows a sign-out, ${name}`, async t => {
    const { site, hers, ours } = await ready(t);
    await { ours, hers }[where][how]();
    assert.deepEqual(site.did, [], 'nobody has signed in yet');
    await hers.names(next);
    assert.deepEqual(site.did.splice(0), ['loads 21']);
    await site.passes(MINUTE);
    await ours.isRefused();
    await hers.names(A);
    assert.deepEqual(site.did, [], 'twice within fifteen minutes waits');
    await site.passes(15 * MINUTE);
    assert.deepEqual(site.did.splice(0), ['loads 21']);
    await ours.names(A);
    await site.passes(60 * MINUTE);
    assert.deepEqual(site.did, [], 'once for each');
    assert.equal(await site.knows(), A);
    await ours.isRefused();
    await site.startWorker();
    await hers.names(next);
    assert.deepEqual(site.did, ['loads 21'], 'also after the worker has restarted');
  });
}

test('our tab loads for a switch to another account, and then that account is known', async t => {
  const { site, hers, ours } = await ready(t);
  await hers.names(B);
  assert.deepEqual(site.did, ['loads 21'], 'the page in it would speak against the new account');
  assert.equal(await site.knows(), B);
  await ours.names(B);
  assert.equal(await site.knows(), B);
});

test('our tab loads again when the site refuses it right after its load', async t => {
  const { site, hers, ours } = await ready(t);
  await ours.saysNobody();
  await hers.names(A);
  assert.deepEqual(site.did.splice(0), ['loads 21']);
  await ours.isRefused();
  await site.passes(20 * MINUTE);
  assert.deepEqual(site.did, [], 'no later sign-in');
  await hers.names(A);
  assert.deepEqual(site.did, ['loads 21']);
});

test('a private window and the ordinary ones each have their own sign-in', async t => {
  const site = browser(t);
  await site.startWorker();
  const hers = await site.opens(8), hidden = await site.opens(9, { incognito: true });
  await hers.names(A);
  const answer = await hers.asks();
  await hidden.saysNobody();
  await answer(A);
  await hers.names(A);
  assert.equal(await site.knows(), null, 'an ordinary page says nothing about the private window');
  await hidden.closes();
  assert.equal(await site.knows(), A);
  const again = await site.opens(9, { incognito: true });
  await again.isRefused();
  await hers.names(A);
  assert.equal(await site.knows(), null);
  await again.names(A);
  assert.equal(await site.knows(), A);
  await hers.isRefused();
  await again.names(A);
  assert.equal(await site.knows(), null, 'a private page says nothing about the ordinary windows');
});
