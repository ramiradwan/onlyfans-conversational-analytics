import assert from 'node:assert/strict';
import test from 'node:test';

import { INGESTION_STORES } from '../transport/durable-outbox.mts';
import { mergeMessage } from '../transport/entity-merge.mts';
import { DurableIngestOutbox } from '../transport/read-only-durable-outbox.mts';
import { createIndexedDbIngestionStorage, expirePendingBodies as expireAuthoring } from '../transport/indexeddb-ingestion-storage.mts';
import {
  createReadOnlyIndexedDbIngestionStorage, expirePendingBodies as expireReadOnly,
} from '../transport/read-only-indexeddb-ingestion-storage.mts';
import { FakeIndexedDb } from './fake-indexeddb.mjs';

const KEY_A = 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=';
const KEY_B = 'ERERERERERERERERERERERERERERERERERERERERERE=';

function body(source_seq, expires_at, message_id = 'private-message', chat_id = 'private-chat') {
  return {
    source_seq, expires_at, message_id, chat_id,
    change: { type: 'message.upsert', message: {
      message_id, chat_id, text: 'synthetic body marker', sender_platform_user_id: 'sender',
      sent_at: '2026-07-18T10:01:00Z', direction: 'inbound',
    } },
  };
}

async function writeBodies(storage, rows) {
  await storage.runTransaction('readwrite', ['pending_bodies'], async tx => {
    for (const row of rows) await tx.put('pending_bodies', row);
  });
}

for (const [name, create, expire] of [
  ['authoring', createIndexedDbIngestionStorage, expireAuthoring],
  ['read-only', createReadOnlyIndexedDbIngestionStorage, expireReadOnly],
]) {
  test(`${name} authenticates deadlines, hides identifiers, and schedules only committed writes`, async () => {
    const indexedDb = new FakeIndexedDb();
    const deadlines = [];
    const storage = create(indexedDb, {
      creatorAccountId: 'owner', installationId: 'desktop', encryptionKey: KEY_A,
      onPendingExpiry: expiry => deadlines.push(expiry),
    });
    const rows = [body(1, 200), body(2, 100), body(3, 300, 'another-message')];
    await writeBodies(storage, rows);
    await assert.rejects(storage.runTransaction('readwrite', ['pending_bodies'], async tx => {
      await tx.put('pending_bodies', body(4, 50));
      throw new Error('injected interruption');
    }), /injected interruption/);
    assert.deepEqual(deadlines, [100]);
    const db = await storage.databaseName;
    assert.doesNotMatch(serializedRecords(indexedDb, db), /private-chat|private-message|synthetic body marker/);
    await storage.runTransaction('readonly', ['pending_bodies'], async tx => {
      assert.deepEqual(await tx.getAllKeysFromIndex('pending_bodies', 'message_id', 'private-message'), [1, 2]);
      assert.deepEqual(await tx.getAllKeysFromIndex('pending_bodies', 'chat_id', 'private-chat', 2), [1, 2]);
      const [first] = await tx.getPageFromIndex('pending_bodies', 'expires_at', { limit: 1 });
      assert.deepEqual(first, { key: 2, indexKey: 100, value: rows[1] });
    });
    const store = indexedDb.databaseStates.get(db).stores.get('pending_bodies');
    store.records.get(1).expires_at++;
    await assert.rejects(storage.runTransaction('readonly', ['pending_bodies'], tx => tx.get('pending_bodies', 1)),
      /could not be authenticated/);
  });

  test(`${name} removes due bodies across accounts without a desktop key and preserves the queue`, async () => {
    const indexedDb = new FakeIndexedDb();
    const a = create(indexedDb, { creatorAccountId: 'first', installationId: 'desktop', encryptionKey: KEY_A });
    const b = create(indexedDb, { creatorAccountId: 'second', installationId: 'other', encryptionKey: KEY_B });
    await writeBodies(a, [body(1, 300), body(2, 100)]);
    await writeBodies(b, [body(1, 100), body(2, 200)]);
    const header = { source_seq: 2, expires_at: 100, acquisition_origin: 'passive', event_id: crypto.randomUUID(),
      change: { type: 'message.pending', message_id: 'private-message', chat_id: 'private-chat' } };
    for (const change of [body(2, 100).change, { ...header.change, text: 'extra' }]) {
      await assert.rejects(a.runTransaction('readwrite', ['outbox'], tx => tx.put('outbox', { ...header, change })),
        /expiring body store/);
    }
    await a.runTransaction('readwrite', ['outbox'], tx => tx.put('outbox', header));
    assert.deepEqual(await expire(indexedDb, 99), { removed: 0, nextExpiry: 100 });
    assert.deepEqual(await expire(indexedDb, 100), { removed: 2, nextExpiry: 200 });
    await a.runTransaction('readonly', ['outbox', 'pending_bodies'], async tx => {
      assert.deepEqual(await tx.get('outbox', 2), header);
      assert.deepEqual(await tx.getAll('pending_bodies'), [body(1, 300)]);
    });
    await b.runTransaction('readonly', ['pending_bodies'], async tx => {
      assert.deepEqual(await tx.getAll('pending_bodies'), [body(2, 200)]);
    });
    assert.deepEqual(await expire(indexedDb, 300), { removed: 2, nextExpiry: null });
    assert.deepEqual(await expire(indexedDb, 300), { removed: 0, nextExpiry: null });
  });
}

test('offline cleanup keeps the sequence for a lost confirmation, an expired delivery and the next valid event', async () => {
  const indexedDb = new FakeIndexedDb();
  const options = { creatorAccountId: 'owner', installationId: 'desktop', encryptionKey: KEY_A };
  const storage = () => createReadOnlyIndexedDbIngestionStorage(indexedDb, options);
  const start = Date.parse('2026-07-17T17:00:00Z');
  const deadline = start + 7 * 86_400_000;
  let now = start;
  const open = () => new DurableIngestOutbox({ storage: storage(), creatorAccountId: 'owner', now: () => now });
  const first = open();
  await first.enqueue({ type: 'chat.upsert', chat: {
    chat_id: 'private-chat', record_kind: 'placeholder', platform_user_id: null, display_name: null, updated_at: null,
  } });
  await first.acknowledge(1);
  const change = id => ({ type: 'message.upsert', message: {
    ...body(1, deadline, id).change.message, sent_at: new Date(now).toISOString(),
  } });
  await first.enqueue(change('confirmed'));
  const missing = await first.enqueue(change('unconfirmed'));
  now += 3 * 86_400_000;
  const later = await first.enqueue(change('later'));
  assert.deepEqual(await expireReadOnly(indexedDb, deadline - 1), { removed: 0, nextExpiry: deadline });
  now = deadline;
  assert.deepEqual(await expireReadOnly(indexedDb, now), { removed: 2, nextExpiry: deadline + 3 * 86_400_000 });
  const restarted = open();
  await restarted.initialize();
  await restarted.reconcileCheckpoint(2);
  const [gap, valid] = await restarted.entries();
  assert.equal(gap.event_id, missing.event_id);
  assert.equal(gap.source_seq, 3);
  assert.deepEqual(gap.change, { type: 'delivery.gap', reason: 'expired', discard_coverage_through_seq: 4 });
  assert.deepEqual(valid, later);
  await restarted.acknowledge(4);
  await storage().runTransaction('readonly', ['pending_bodies', 'messages'], async tx => {
    assert.deepEqual(await tx.getAll('pending_bodies'), []);
    assert.equal((await tx.get('messages', 'confirmed')).missing, undefined);
    assert.equal((await tx.get('messages', 'unconfirmed')).missing, true);
    assert.equal((await tx.get('messages', 'later')).missing, undefined);
  });
});

test('one cleanup bounds work across accounts and resumes inside a shared deadline', async () => {
  const indexedDb = new FakeIndexedDb();
  for (const creatorAccountId of ['first', 'second']) {
    const storage = createReadOnlyIndexedDbIngestionStorage(indexedDb, {
      creatorAccountId, installationId: 'desktop', encryptionKey: KEY_A,
    });
    await writeBodies(storage, Array.from({ length: 251 }, (_, i) => body(i + 1, 100)));
  }
  assert.deepEqual(await expireReadOnly(indexedDb, 101), { removed: 500, nextExpiry: 100 });
  assert.deepEqual(await expireReadOnly(indexedDb, 101), { removed: 2, nextExpiry: null });
});

test('a failed cleanup rolls back one partition without blocking the next and can be retried', async () => {
  const indexedDb = new FakeIndexedDb();
  const create = creatorAccountId => createReadOnlyIndexedDbIngestionStorage(indexedDb, {
    creatorAccountId, installationId: 'desktop', encryptionKey: KEY_A,
  });
  const a = create('first');
  const b = create('second');
  await writeBodies(a, [body(1, 100), body(2, 200)]);
  await writeBodies(b, [body(1, 100)]);
  const store = indexedDb.databaseStates.get(await a.databaseName).stores.get('pending_bodies');
  // An invalid routing key encountered after the first delete must abort the whole page.
  store.records.get(2).expires_at = 'invalid';
  await assert.rejects(expireReadOnly(indexedDb, 300), /cleanup incomplete/);
  assert.equal(store.records.size, 2);
  assert.equal(indexedDb.databaseStates.get(await b.databaseName).stores.get('pending_bodies').records.size, 0);
  store.records.get(2).expires_at = 200;
  assert.deepEqual(await expireReadOnly(indexedDb, 300), { removed: 2, nextExpiry: null });
});

function serializedRecords(indexedDb, databaseName) {
  return JSON.stringify([...indexedDb.databaseStates.get(databaseName).stores].map(
    ([storeName, store]) => [storeName, [...store.records]],
  ));
}

for (const [name, factory] of [
  ['authoring graph', createIndexedDbIngestionStorage],
  ['read-only Store graph', createReadOnlyIndexedDbIngestionStorage],
]) {
  test(`${name} isolates one creator's encrypted outbox across authenticated Brain installations`, async () => {
    const indexedDb = new FakeIndexedDb();
    const options = { creatorAccountId: 'shared-creator', installationId: 'installation-one', encryptionKey: KEY_A };
    const first = factory(indexedDb, options);
    const record = { chat_id: 'chat-one', display_name: 'Synthetic creator data' };
    await first.runTransaction('readwrite', [INGESTION_STORES.chats], tx => tx.put(INGESTION_STORES.chats, record));
    const firstName = await first.databaseName;
    const original = serializedRecords(indexedDb, firstName);
    const second = factory(indexedDb, { ...options, installationId: 'installation-two', encryptionKey: KEY_B });
    await second.runTransaction('readwrite', [INGESTION_STORES.chats], async tx => {
      assert.equal(await tx.get(INGESTION_STORES.chats, record.chat_id), undefined);
      await tx.put(INGESTION_STORES.chats, { ...record, display_name: 'Second installation' });
    });
    assert.notEqual(await second.databaseName, firstName);
    assert.equal(serializedRecords(indexedDb, firstName), original, 'previous installation stays untouched');
    const returned = factory(indexedDb, options);
    await returned.runTransaction('readonly', [INGESTION_STORES.chats], async tx => {
      assert.deepEqual(await tx.get(INGESTION_STORES.chats, record.chat_id), record);
    });
    const wrongRoot = factory(indexedDb, { ...options, encryptionKey: KEY_B });
    await assert.rejects(wrongRoot.runTransaction('readonly', [INGESTION_STORES.chats], tx => tx.get(INGESTION_STORES.chats, record.chat_id)),
      /encryption key does not match/);
    for (const name of indexedDb.databaseStates.keys()) assert.doesNotMatch(name, /shared-creator|installation-one|installation-two/);
  });

  test(`${name} encrypts values and private lookup keys while preserving indexed reads`, async () => {
    const indexedDb = new FakeIndexedDb();
    const databaseName = `encrypted-${name}`;
    const storage = factory(indexedDb, { databaseName, encryptionKey: KEY_A });
    const chat = {
      chat_id: 'private-chat-1',
      display_name: 'Private Fan Name',
      platform_user_id: 'private-fan-1',
    };
    const message = {
      message_id: 'private-message-1',
      chat_id: chat.chat_id,
      text: 'plaintext must never survive in IndexedDB',
      sender_platform_user_id: chat.platform_user_id,
      direction: 'inbound',
      sent_at: '2026-07-18T10:01:00Z',
    };
    const credential = {
      key: 'signer-state',
      creator_account_id: 'private-creator-account',
      state: { token: 'private-auth-ticket' },
    };
    const receipt = await storage.runTransaction(
      'readwrite',
      [INGESTION_STORES.chats, INGESTION_STORES.messages, INGESTION_STORES.credentials],
      async (tx) => {
        await tx.put(INGESTION_STORES.chats, chat);
        const row = { ...(await mergeMessage(null, message, tx)).value, last_source_seq: 2, last_origin: 'passive' };
        await tx.put(INGESTION_STORES.messages, row);
        await tx.put(INGESTION_STORES.credentials, credential);
        return row;
      },
    );

    const raw = serializedRecords(indexedDb, databaseName);
    assert.match(raw, /ofca-idb-aesgcm\/v1/);
    for (const plaintext of [
      chat.chat_id,
      chat.display_name,
      chat.platform_user_id,
      message.message_id,
      message.text,
      receipt.immutable_mac,
      receipt.wording_mac,
      credential.creator_account_id,
      credential.state.token,
      credential.key,
    ]) assert.equal(raw.includes(plaintext), false, `raw IndexedDB leaked ${plaintext}`);

    const restarted = factory(indexedDb, { databaseName, encryptionKey: KEY_A });
    await restarted.runTransaction(
      'readonly',
      [INGESTION_STORES.chats, INGESTION_STORES.messages, INGESTION_STORES.credentials],
      async (tx) => {
        assert.deepEqual(await tx.get(INGESTION_STORES.chats, chat.chat_id), chat);
        assert.deepEqual(
          await tx.getAllKeysFromIndex(INGESTION_STORES.messages, 'chat_id', chat.chat_id),
          [message.message_id],
        );
        assert.deepEqual(await tx.get(INGESTION_STORES.messages, message.message_id), receipt);
        assert.deepEqual(await tx.get(INGESTION_STORES.credentials, credential.key), credential);
      },
    );
  });

  test(`${name} scopes comparison to the transaction, field, message and partition`, async () => {
    const indexedDb = new FakeIndexedDb();
    const storage = databaseName => factory(indexedDb, { databaseName, encryptionKey: KEY_A });
    const check = (tx, id = 'id', field = 'wording') => tx.messageComparison(id, field, 'marker');
    let closed;
    const mac = await storage('one').runTransaction('readwrite', ['messages'], async tx => {
      closed = tx;
      const mac = await check(tx);
      assert.notEqual(await check(tx, 'id', 'event_kind'), mac);
      assert.notEqual(await check(tx, 'id', 'immutable'), mac);
      assert.notEqual(await check(tx, 'other'), mac);
      assert.notEqual(await tx.messageComparison('id', 'wording', '\ud800'),
        await tx.messageComparison('id', 'wording', '\ufffd'));
      return mac;
    });
    await assert.rejects(check(closed), /active message transaction/);
    await assert.rejects(storage('one').runTransaction('readonly', ['chats'], check), /active message transaction/);
    assert.equal(await storage('one').runTransaction('readonly', ['messages'], check), mac);
    assert.notEqual(await storage('two').runTransaction('readwrite', ['messages'], check), mac);
  });

  test(`${name} keeps wording and raw kind only in pending events and recognizes repeats after restart`, async () => {
    const indexedDb = new FakeIndexedDb();
    const storage = () => factory(indexedDb, { databaseName: 'message-receipts', encryptionKey: KEY_A });
    const first = new DurableIngestOutbox({ storage: storage(), creatorAccountId: 'owner' });
    const message = {
      message_id: 'message', chat_id: 'chat', sender_platform_user_id: 'sender',
      direction: 'inbound', sent_at: '2026-07-18T10:01:00Z',
      event_kind: { context: { account_id: 'owner', conversation_id: 'chat' }, extra: 'kind-marker' },
    };
    const change = text => ({ type: 'message.upsert', message: { ...message, text } });
    const A = 'body-marker-A';
    const B = 'body-marker-B';
    await first.enqueue({ type: 'chat.upsert', chat: {
      chat_id: message.chat_id, record_kind: 'placeholder', platform_user_id: null, display_name: null, updated_at: null,
    } });
    await first.acknowledge(1);
    for (const text of [A, B, B, A]) await first.enqueue(change(text));
    assert.deepEqual((await first.entries()).map(item => item.change.message.text), [A, B, A]);
    const readStores = async () => {
      const names = [...indexedDb.databaseStates.get('message-receipts').stores.keys()].filter(k => !k.startsWith('__'));
      return storage().runTransaction('readonly', names, async tx => {
        const stores = {};
        for (const name of names) stores[name] = await tx.getAll(name);
        return stores;
      });
    };
    const { pending_bodies: pending, ...others } = await readStores();
    assert.deepEqual(pending.map(body => body.change.message.text), [A, B, A]);
    assert.equal(others.outbox.length, 3);
    assert.doesNotMatch(JSON.stringify(others), /body-marker|kind-marker/);
    await first.acknowledge(3);
    assert.deepEqual((await readStores()).pending_bodies.map(body => body.source_seq), [4]);
    assert.deepEqual((await first.entries()).map(item => item.change), [change(A)]);
    await first.acknowledge(4);
    const restarted = new DurableIngestOutbox({ storage: storage(), creatorAccountId: 'owner' });
    assert.equal(await restarted.enqueue(change(A)), null);
    await restarted.prepareSnapshot();
    const all = await readStores();
    assert.doesNotMatch(JSON.stringify(all), /body-marker|kind-marker/);
    assert.equal(all.snapshot_chunks.length, 1);
    assert.equal(all.snapshot_chunks[0].entity_kind, 'chat');
    assert.deepEqual(all.outbox, []);
    assert.deepEqual(all.pending_bodies, []);
    assert.equal(all.messages.length, 1);
    const [receipt] = all.messages;
    assert.deepEqual(Object.keys(receipt).sort(), [
      'chat_id', 'event_kind_mac', 'immutable_mac', 'last_origin', 'last_source_seq', 'message_id', 'wording_mac',
    ]);
    for (const extra of [{ text: A }, { event_kind: message.event_kind }, { observation: { extra: B } }, { extra: A }]) {
      await assert.rejects(storage().runTransaction('readwrite', ['messages'],
        tx => tx.put('messages', { ...receipt, ...extra })), /Invalid stored message receipt/);
    }
  });
}

test('encrypted records use fresh nonces and fail closed on wrong keys or tampering', async () => {
  const indexedDb = new FakeIndexedDb();
  const databaseName = 'encrypted-authentication-failures';
  const storage = createIndexedDbIngestionStorage(indexedDb, {
    databaseName,
    encryptionKey: KEY_A,
  });
  const record = { chat_id: 'chat-secret', display_name: 'Secret Name' };
  await storage.runTransaction('readwrite', [INGESTION_STORES.chats], (tx) => (
    tx.put(INGESTION_STORES.chats, record)
  ));
  const initialRecords = indexedDb.databaseStates.get(databaseName).stores.get(INGESTION_STORES.chats).records;
  const [rawKey, firstEnvelope] = [...initialRecords.entries()][0];
  await storage.runTransaction('readwrite', [INGESTION_STORES.chats], (tx) => (
    tx.put(INGESTION_STORES.chats, record)
  ));
  const records = indexedDb.databaseStates.get(databaseName).stores.get(INGESTION_STORES.chats).records;
  const secondEnvelope = records.get(rawKey);
  assert.notEqual(firstEnvelope.__ofca_nonce, secondEnvelope.__ofca_nonce);
  assert.notEqual(firstEnvelope.__ofca_ciphertext, secondEnvelope.__ofca_ciphertext);

  const wrongKey = createIndexedDbIngestionStorage(indexedDb, {
    databaseName,
    encryptionKey: KEY_B,
  });
  await assert.rejects(
    wrongKey.runTransaction('readonly', [INGESTION_STORES.chats], (tx) => (
      tx.get(INGESTION_STORES.chats, record.chat_id)
    )),
    /encryption key does not match/,
  );

  secondEnvelope.__ofca_ciphertext = `${secondEnvelope.__ofca_ciphertext.slice(0, -2)}AA`;
  await assert.rejects(
    storage.runTransaction('readonly', [INGESTION_STORES.chats], (tx) => (
      tx.get(INGESTION_STORES.chats, record.chat_id)
    )),
    /could not be authenticated/,
  );
});

for (const [name, factory] of [
  ['authoring graph', createIndexedDbIngestionStorage],
  ['read-only Store graph', createReadOnlyIndexedDbIngestionStorage],
]) {
  test(`${name} preserves generation-scoped history pagination with encrypted job IDs`, async () => {
    const indexedDb = new FakeIndexedDb();
    const databaseName = `encrypted-history-jobs-${name}`;
    const storage = factory(indexedDb, { databaseName, encryptionKey: KEY_A });
    const generations = [
      {
        id: 'generation-alpha',
        conversations: ['chat-a-1', 'chat-a-2', 'chat-a-3', 'chat-a-4', 'chat-a-5'],
      },
      {
        id: 'generation-beta',
        conversations: ['chat-b-1', 'chat-b-2', 'chat-b-3'],
      },
    ];
    const jobs = generations.flatMap(({ id, conversations }) => [
      {
        job_id: `${id}:inventory`,
        generation_id: id,
        kind: 'inventory',
      },
      ...conversations.map((conversationId) => ({
        job_id: `${id}:conversation:${conversationId}`,
        generation_id: id,
        kind: 'conversation',
        conversation_id: conversationId,
      })),
    ]);

    await storage.runTransaction(
      'readwrite',
      [INGESTION_STORES.historyJobs],
      async (tx) => {
        for (const job of [...jobs].reverse()) {
          await tx.put(INGESTION_STORES.historyJobs, job);
        }
      },
    );

    const target = generations[0];
    const prefix = `${target.id}:conversation:`;
    const observed = [];
    let afterJobId = null;
    while (true) {
      const page = await storage.runTransaction(
        'readonly',
        [INGESTION_STORES.historyJobs],
        (tx) => tx.getPage(
          INGESTION_STORES.historyJobs,
          { afterKey: afterJobId ?? prefix, limit: 2 },
        ),
      );
      let reachedEnd = page.length < 2;
      for (const row of page) {
        if (!String(row.key).startsWith(prefix)) {
          reachedEnd = true;
          break;
        }
        observed.push(row.key);
      }
      if (reachedEnd) break;
      const nextAfter = observed.at(-1);
      assert.equal(typeof nextAfter, 'string');
      assert.notEqual(nextAfter, afterJobId);
      afterJobId = nextAfter;
    }

    const expected = target.conversations
      .map((conversationId) => `${target.id}:conversation:${conversationId}`)
      .sort();
    assert.deepEqual([...observed].sort(), expected);
    assert.equal(new Set(observed).size, expected.length);

    const raw = serializedRecords(indexedDb, databaseName);
    for (const job of jobs) {
      assert.equal(raw.includes(job.job_id), false, `raw IndexedDB leaked ${job.job_id}`);
      assert.equal(
        raw.includes(job.generation_id),
        false,
        `raw IndexedDB leaked ${job.generation_id}`,
      );
    }
  });
}

test('Full-mode IndexedDB refuses to open without a Brain-unsealed key', () => {
  assert.throws(
    () => createIndexedDbIngestionStorage(new FakeIndexedDb(), { databaseName: 'plaintext' }),
    /encryption key is required/,
  );
  assert.throws(
    () => createReadOnlyIndexedDbIngestionStorage(new FakeIndexedDb(), { databaseName: 'plaintext' }),
    /encryption key is required/,
  );
});

for (const [name, factory] of [
  ['authoring', createIndexedDbIngestionStorage], ['read-only', createReadOnlyIndexedDbIngestionStorage],
]) {
  test(`${name} receipts remain encrypted across restart and support expiry paging`, async () => {
    const indexedDb = new FakeIndexedDb();
    const databaseName = `receipt-${name}`;
    const options = { databaseName, encryptionKey: KEY_A };
    const storage = factory(indexedDb, options);
    const receipt = { delivery_id: 'private-delivery-id', expires_at: 1234,
      payload_digest: 'private-digest', result: { accepted: true, source_seq: 1 } };
    await storage.runTransaction('readwrite', ['delivery_receipts'], (tx) => tx.put('delivery_receipts', receipt));
    const raw = serializedRecords(indexedDb, databaseName);
    assert.equal(raw.includes(receipt.delivery_id), false);
    assert.equal(raw.includes(receipt.payload_digest), false);
    const restarted = factory(indexedDb, options);
    await restarted.runTransaction('readonly', ['delivery_receipts'], async (tx) => {
      assert.deepEqual(await tx.get('delivery_receipts', receipt.delivery_id), receipt);
      const rows = await tx.getPageFromIndex('delivery_receipts', 'expires_at', { limit: 10 });
      assert.equal(rows.length, 1);
      assert.equal(rows[0].key, receipt.delivery_id);
    });
  });

  test(`${name} cancellation aborts the native transaction before completion`, async () => {
    const indexedDb = new FakeIndexedDb();
    const databaseName = `abort-${name}`;
    const storage = factory(indexedDb, { databaseName, encryptionKey: KEY_A });
    await storage.runTransaction('readwrite', ['chats'], async () => {});
    const controller = new AbortController();
    await assert.rejects(storage.runTransaction('readwrite', ['chats'], async (tx) => {
      await tx.put('chats', { chat_id: 'cancelled-chat' });
      controller.abort(new Error('cancelled'));
    }, { signal: controller.signal }), /cancelled|abort/i);
    assert.equal(await storage.runTransaction('readonly', ['chats'], (tx) => tx.get('chats', 'cancelled-chat')), undefined);
  });
}
