import assert from 'node:assert/strict';
import test from 'node:test';
import { openPairingStore } from '../runtime/companion-pairing-store.mts';
import { loadGrantTrustSet } from '../transport/grant-verifier.mts';
import { b64u, digest } from '../transport/pairing-contract.mts';
import { DESKTOP_NOISE_KEY, signedOffer } from '../test-fixtures/pairing/channel-desktop.mjs';
import { trustSet, vector } from '../test-fixtures/pairing/vendored-vector.mjs';
import { FakeIndexedDb } from './fake-indexeddb.mjs';

const NAME = 'sealed-pairing', NOW = vector.now, ACCOUNT = vector.detected_account_id;
const IDENTITY = vector.expected.identity;
const trust = await loadGrantTrustSet(trustSet, { allowNonProduction: true });
const installationKey = b64u(await digest(new TextEncoder().encode(IDENTITY.installation_id)));
const refused = (code) => (error) => error.code === code;

function browser() {
  const indexedDB = new FakeIndexedDb();
  const records = () => indexedDB.databaseStates.get(NAME).stores.get('state').records;
  return { open: () => openPairingStore({ indexedDB, name: NAME, clock: () => NOW }),
    get root() { return records().get('root'); }, set root(value) { records().set('root', value); } };
}
async function offered(store, generation = 1) {
  const pending = await store.begin({ agentInstallationId: vector.request.agent_installation_id, deadline: NOW + 300,
    generateNoiseKeypair: () => ({ publicKey: new Uint8Array(32).fill(8), privateKey: new Uint8Array(32).fill(9) }) });
  await store.acceptOffer(pending.requestId, JSON.stringify(await signedOffer(pending.request, { generation })),
    { trust, detectedAccountId: ACCOUNT, channelPeerKey: DESKTOP_NOISE_KEY });
  return pending;
}
async function paired(store, generation) {
  const { requestId } = await offered(store, generation);
  await store.commit((await store.sessionMaterial({ accountId: ACCOUNT, requestId })).commit);
}
/** Every string, key name and byte sequence of a stored value, as text. */
function readable(value) {
  if (value instanceof CryptoKey) return '';
  if (value instanceof ArrayBuffer || ArrayBuffer.isView(value)) return Buffer.from(value.buffer ?? value).toString('latin1');
  if (value === null || typeof value !== 'object') return String(value);
  return Object.entries(value).map(([key, item]) => `${key} ${readable(item)}`).join(' ');
}
const exposed = (root) => Object.keys(IDENTITY).filter((name) => readable(root).includes(IDENTITY[name]));
/** The root that the previous format kept for the same pairing. */
function previous(root) {
  const clear = ({ sealedIdentity: _sealed, installationDigest: _digest, ...offer }) => ({ ...offer, identity: { ...IDENTITY } });
  return { ...root, format: 'ofca-companion-pairing/v1', highWater: { [IDENTITY.installation_id]: root.highWater[installationKey] },
    pin: root.pin && clear(root.pin), pending: root.pending && { ...root.pending, offer: clear(root.pending.offer) } };
}

test('a pending and a saved pairing expose no identity, and the pin keeps the sealed bytes', async () => {
  const home = browser(), store = await home.open();
  const { requestId } = await offered(store);
  const pending = home.root.pending;
  assert.deepEqual(exposed(home.root), []);
  assert.deepEqual(exposed(previous({ ...home.root, highWater: {} })), Object.keys(IDENTITY), 'the search finds a clear identity');
  await store.commit((await store.sessionMaterial({ accountId: ACCOUNT, requestId })).commit);
  assert.deepEqual(exposed(home.root), []);
  assert.deepEqual(home.root.pin.sealedIdentity, pending.offer.sealedIdentity);
  assert.notDeepEqual(home.root.pin.sealedIdentity.iv, home.root.pin.iv);
  assert.deepEqual(home.root.highWater, { [installationKey]: 1 });
  assert.equal(Object.hasOwn(await store.status(), 'identity'), false);
  assert.equal(await store.savedAccount(), ACCOUNT);
  assert.deepEqual((await store.sessionMaterial({ accountId: ACCOUNT })).identity, IDENTITY);
  await assert.rejects(store.sessionMaterial({ accountId: 'another-account' }), refused('pairing_account_refused'));
  await store.forget();
  assert.equal(await store.savedAccount(), null);
  await assert.rejects(offered(store, 1), refused('pairing_generation_refused'));
});

test('a sealed identity opens only for its own pairing and purpose', async () => {
  const home = browser(), store = await home.open();
  await paired(store, 1);
  const { pin } = home.root;
  for (const change of [{ pairingId: b64u(new Uint8Array(32)) }, { sealedIdentity: { iv: pin.iv, encrypted: pin.encrypted } }]) {
    home.root = { ...home.root, pin: { ...pin, ...change } };
    await assert.rejects(store.savedAccount(), refused('pairing_key_refused'));
    await assert.rejects(store.sessionMaterial({ accountId: ACCOUNT }), refused('pairing_key_refused'));
  }
  home.root = { ...home.root, pin: { ...pin, iv: pin.sealedIdentity.iv, encrypted: pin.sealedIdentity.encrypted } };
  await assert.rejects(store.sessionMaterial({ accountId: ACCOUNT }), refused('pairing_key_refused'));
});

test('a pairing saved by the previous format is sealed on opening and stays usable', async () => {
  const home = browser(), first = await home.open();
  await paired(first, 4);
  const before = await first.sessionMaterial({ accountId: ACCOUNT });
  home.root = previous(home.root);
  await assert.rejects(first.status(), refused('pairing_storage_refused'));
  // Two contexts may open the store at once; one of them replaces the record.
  const [store, second] = await Promise.all([home.open(), home.open()]);
  assert.equal(home.root.format, 'ofca-companion-pairing/v2');
  assert.deepEqual(exposed(home.root), []);
  assert.equal(await second.savedAccount(), ACCOUNT);
  assert.deepEqual(await store.sessionMaterial({ accountId: ACCOUNT }), before);
  const sealed = home.root;
  await home.open();
  assert.deepEqual(home.root, sealed, 'a sealed record is opened as it is');
  await store.forget();
  await assert.rejects(offered(store, 4), refused('pairing_generation_refused'));
  await offered(store, 5);
});

test('opening the previous format drops an unfinished pairing and keeps the generations', async () => {
  const home = browser(), first = await home.open();
  await paired(first, 2);
  await first.forget();
  await offered(first, 3);
  home.root = previous(home.root);
  const store = await home.open();
  assert.deepEqual(await store.status(), { paired: false, pending: false, highWater: { [installationKey]: 2 } });
  assert.deepEqual(exposed(home.root), []);
});

test('a pairing that changes while it is sealed is left as found', async (t) => {
  for (const change of [(root) => { root.epoch += 1; }, (root) => { root.pin.pairingId = 'another-pairing'; }]) {
    const home = browser();
    await paired(await home.open(), 1);
    home.root = previous(home.root);
    const encrypt = crypto.subtle.encrypt.bind(crypto.subtle);
    const seal = t.mock.method(crypto.subtle, 'encrypt', (...args) => { change(home.root); return encrypt(...args); });
    await assert.rejects(home.open(), refused('pairing_state_refused'));
    seal.mock.restore();
    assert.equal(home.root.format, 'ofca-companion-pairing/v1');
    assert.equal(home.root.pin.identity.creator_account_id, ACCOUNT);
  }
});

test('a record that another context sealed first is kept with its newer pairing', async (t) => {
  const home = browser(), first = await home.open();
  await paired(first, 1);
  await first.forget();
  const old = previous(home.root);
  await offered(first, 2);
  const newer = home.root;
  home.root = { ...old, highWater: { [IDENTITY.installation_id]: 1 } };
  const hash = crypto.subtle.digest.bind(crypto.subtle);
  const sealing = t.mock.method(crypto.subtle, 'digest', (...args) => { home.root = newer; return hash(...args); });
  const store = await home.open();
  sealing.mock.restore();
  assert.deepEqual(home.root, newer);
  assert.equal((await store.status()).pending, true);
});
