import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { createCompanionClient } from '../runtime/companion-client.mts';
import { openPairingStore } from '../runtime/companion-pairing-store.mts';
import { loadGrantTrustSet } from '../transport/grant-verifier.mts';
import { PAIRING_CHANNEL_LABEL, exchangeChannelKeys, openPairingChannel, pairingChannelPrologue }
  from '../transport/pairing-channel.mts';
import { SMALL_ORDER_POINTS, b64u, digest, sessionPrologue, toHex, unb64u } from '../transport/pairing-contract.mts';
import initialize, { SnowSession, generate_static_keypair as generateStaticKeypair } from '../vendor/companion-snow/ofca_snow_wasm.js';
import { DESKTOP_NOISE_KEY, desktopWire, signedOffer } from '../test-fixtures/pairing/channel-desktop.mjs';
import { fixtureMaterial, trustSet, vector } from '../test-fixtures/pairing/vendored-vector.mjs';
import { FakeIndexedDb } from './fake-indexeddb.mjs';

await initialize({ module_or_path: await readFile(new URL('../vendor/companion-snow/ofca_snow_wasm_bg.wasm', import.meta.url)) });
const shared = JSON.parse(await readFile(new URL('../../shared/fixtures/protocol/companion-pairing-channel.json', import.meta.url), 'utf8'));
const trust = await loadGrantTrustSet(trustSet, { allowNonProduction: true });
const agentPublic = unb64u(vector.request.agent_noise_key);
const agentPrivate = () => fixtureMaterial(vector.fixture_labels.agent_noise_key);
const desktopPrivate = fixtureMaterial(vector.fixture_labels.brain_noise_key);
const refused = (code) => (error) => error.code === code;
const flipped = (bytes) => { const copy = bytes.slice(); copy[copy.length - 1] ^= 1; return copy; };
const longer = (bytes) => new Uint8Array([...bytes, 0]);
const highBit = (point) => { const copy = point.slice(); copy[31] |= 0x80; return copy; };
const tick = () => new Promise((resolve) => setImmediate(resolve));

async function open(options = {}) {
  const wire = desktopWire({ SnowSession, ...options });
  const peerKey = await exchangeChannelKeys(wire, agentPublic), loaded = [];
  const channel = openPairingChannel({ wire, SnowSession, peerKey,
    loadPrivateKey: async () => { loaded.push(agentPrivate()); return loaded[0]; } });
  return { wire, loaded, channel };
}

test('the channel prologue matches the vector shared with the desktop', async () => {
  assert.equal(PAIRING_CHANNEL_LABEL, shared.label);
  assert.equal(toHex(await digest(new TextEncoder().encode(PAIRING_CHANNEL_LABEL))), shared.digest_hex);
  assert.equal(toHex(await pairingChannelPrologue()), shared.prologue_hex);
});

test('a pairing exchange carries only two keys, a handshake and sealed records', async () => {
  const opened = await open({ answer: (message) => message.type === 'pair.request' ? vector.offer : vector.result });
  const channel = await opened.channel;
  assert.ok(opened.loaded[0].every((byte) => byte === 0), 'the private key is cleared once the session holds it');
  await channel.send(vector.request);
  assert.deepEqual(JSON.parse(new TextDecoder().decode(await channel.receive())), vector.offer);
  await channel.send(vector.confirm);
  assert.deepEqual(JSON.parse(new TextDecoder().decode(await channel.receive())), vector.result);
  assert.deepEqual(opened.wire.messages, [vector.request, vector.confirm]);
  const { sent } = opened.wire;
  assert.deepEqual(sent.map((frame) => frame.length),
    [32, 48, ...[vector.request, vector.confirm].map((message) => JSON.stringify(message).length + 16)]);
  assert.deepEqual(sent[0], agentPublic);
  for (const frame of sent) assert.doesNotMatch(Buffer.from(frame).toString('latin1'), /pair\.|agent_|proof/);
  channel.close();
  await assert.rejects(channel.send(vector.confirm), refused('pairing_message_invalid'));
});

test('a desktop key that cannot hold the channel is refused before the handshake', async () => {
  const cases = [...SMALL_ORDER_POINTS, ...SMALL_ORDER_POINTS.map(highBit), agentPublic,
    DESKTOP_NOISE_KEY.slice(1), longer(DESKTOP_NOISE_KEY), new Uint8Array(48).fill(7)];
  for (const key of cases) {
    const wire = desktopWire({ SnowSession, frame: () => key });
    await assert.rejects(exchangeChannelKeys(wire, agentPublic), refused('pairing_key_refused'), toHex(key));
    assert.equal(wire.sent.length, 1);
  }
});

test('a wrong or changed handshake reply is refused and clears the private key', async () => {
  const stranger = generateStaticKeypair();
  for (const [name, options] of [
    ['another key in frame 2', { frame: (number, bytes) => number === 2 ? stranger.slice(32) : bytes }],
    ['changed', { frame: (number, bytes) => number === 4 ? flipped(bytes) : bytes }],
    ['short', { frame: (number, bytes) => number === 4 ? bytes.slice(1) : bytes }],
    ['long', { frame: (number, bytes) => number === 4 ? longer(bytes) : bytes }],
    ['empty payload', { frame: (number, bytes) => number === 4 ? new Uint8Array(48) : bytes }],
  ]) {
    const { channel, loaded } = await open(options);
    // The desktop end refuses a handshake made for another key, so its socket ends instead.
    await assert.rejects(channel, name === 'another key in frame 2' ? undefined : refused('pairing_key_refused'), name);
    assert.ok(loaded[0].every((byte) => byte === 0), name);
  }
});

test('a changed, empty or foreign record is refused and ends the channel', async () => {
  for (const change of [flipped, longer, (bytes) => bytes.slice(1), () => new Uint8Array(16), () => new TextEncoder().encode('{}')]) {
    const opened = await open({ answer: () => vector.offer, frame: (number, bytes) => number === 6 ? change(bytes) : bytes });
    const channel = await opened.channel;
    await channel.send(vector.request);
    await assert.rejects(channel.receive(), refused('pairing_message_invalid'));
    await assert.rejects(channel.send(vector.confirm), refused('pairing_message_invalid'));
  }
});

test('the channel and session prologues never complete one handshake', async () => {
  const session = Uint8Array.from(Buffer.from(vector.expected.session_prologue, 'hex')), channel = await pairingChannelPrologue();
  assert.deepEqual(await sessionPrologue(Buffer.from(vector.expected.pairing_digest, 'hex')), session);
  for (const [initiator, responder] of [[channel, session], [session, channel]]) {
    const agent = new SnowSession(true, agentPrivate(), DESKTOP_NOISE_KEY, initiator);
    const desktop = new SnowSession(false, desktopPrivate, agentPublic, responder);
    const first = agent.write_handshake();
    assert.throws(() => desktop.read_handshake(first));
    agent.free(); desktop.free();
  }
});

async function attempt(t, { account = vector.detected_account_id, store, during = () => {}, connecting = () => {}, ...desktop } = {}) {
  t.mock.method(Date, 'now', () => vector.now * 1000);
  const stored = store ?? await openPairingStore({ indexedDB: new FakeIndexedDb(), clock: () => vector.now });
  const codes = [], states = [];
  const observed = { ...stored, acceptOffer: (...args) => stored.acceptOffer(...args).catch((error) => { codes.push(error.code); throw error; }) };
  const area = () => ({ async get() { return {}; }, async set() {}, async remove() {} });
  let wire;
  const client = createCompanionClient({
    chromeApi: { runtime: { id: 'a'.repeat(32) }, storage: { local: area(), session: area() } },
    allowsFull: () => true, detectedAccountId: async () => account, accountDatabaseName: async () => 'synthetic-account',
    storeFactory: async () => observed, loadTrust: async () => trust, loadSnow: async () => ({ SnowSession, generateStaticKeypair }),
    wireFactory: async (_url, { signal }) => {
      wire = desktopWire({ SnowSession, answer: (message) => message.type === 'pair.request' ? signedOffer(message) : vector.result,
        ...desktop, signal });
      return wire;
    },
    channelFactory: async () => { connecting(wire); throw new Error('the session is out of scope'); },
  });
  const unsubscribe = client.subscribe(({ state }) => { states.push(state); during(state); });
  await assert.rejects(client.pair(during.signal ? { signal: during.signal } : {}));
  await tick();
  unsubscribe();
  const { paired, pending } = await stored.status();
  assert.deepEqual({ paired, pending }, { paired: false, pending: false });
  return { codes, states, wire, state: (await client.status()).state };
}

test('every refused desktop frame leaves nothing saved', async (t) => {
  const stranger = b64u(generateStaticKeypair().slice(32));
  for (const [name, expected, options] of [
    ['small-order key', [1, []], { frame: () => new Uint8Array(32) }],
    ['own key', [1, []], { frame: (_number, _bytes, wire) => wire.sent[0] }],
    ['changed handshake', [2, []], { frame: (number, bytes) => number === 4 ? flipped(bytes) : bytes }],
    ['changed offer', [3, []], { frame: (number, bytes) => number === 6 ? flipped(bytes) : bytes }],
    ['offer for another channel key', [3, ['pairing_key_refused']], { answer: (request) => signedOffer(request, { brain_noise_key: stranger }) }],
    ['changed result', [4, []], { frame: (number, bytes) => number === 8 ? flipped(bytes) : bytes }],
    ['another account', [3, ['pairing_account_refused']], { account: 'another-account' }],
  ]) {
    const { codes, states, wire, state } = await attempt(t, options);
    assert.deepEqual([wire.sent.length, codes], expected, name);
    assert.equal(states.includes('compare'), expected[0] === 4, `${name}: a code is shown only for a verified offer`);
    assert.equal(state, 'pairing_failed', name);
    assert.equal(wire.closed, true, name);
  }
});

test('a confirmed pairing frees its channel session before it connects, on an open wire', async (t) => {
  const free = t.mock.method(SnowSession.prototype, 'free'), seen = [];
  await attempt(t, { connecting: (wire) => seen.push([free.mock.callCount(), wire.closed]) });
  assert.deepEqual(seen, [[1, false]]);
  assert.equal(free.mock.callCount(), 1);
});

test('a cancelled comparison closes the channel, frees its session and leaves nothing saved', async (t) => {
  const free = t.mock.method(SnowSession.prototype, 'free');
  const controller = new AbortController();
  const during = (state) => { if (state === 'compare') controller.abort(); };
  during.signal = controller.signal;
  const { wire, state } = await attempt(t, { during,
    answer: (message) => message.type === 'pair.request' ? signedOffer(message) : new Promise(() => {}) });
  assert.equal(wire.closed, true); assert.equal(state, 'unpaired'); assert.equal(free.mock.callCount(), 1);
});

test('an offer that repeats an admitted generation is refused through the channel', async (t) => {
  const store = await openPairingStore({ indexedDB: new FakeIndexedDb(), clock: () => vector.now });
  const pending = await store.begin({ agentInstallationId: vector.request.agent_installation_id, deadline: vector.now + 300,
    generateNoiseKeypair: () => ({ publicKey: agentPublic, privateKey: agentPrivate() }) });
  await store.acceptOffer(pending.requestId, JSON.stringify(await signedOffer(pending.request)),
    { trust, detectedAccountId: vector.detected_account_id, channelPeerKey: DESKTOP_NOISE_KEY });
  const material = await store.sessionMaterial({ accountId: vector.detected_account_id, requestId: pending.requestId });
  await store.commit(material.commit);
  await store.forget();
  const { codes } = await attempt(t, { store });
  assert.deepEqual(codes, ['pairing_generation_refused']);
});
