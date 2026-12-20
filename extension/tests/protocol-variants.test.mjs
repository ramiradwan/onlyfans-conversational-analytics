import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import * as local from '../protocol/index.mts';
import * as store from '../protocol/read-only.mts';

function fixture(name) {
  return JSON.parse(readFileSync(new URL(`../../shared/fixtures/protocol/v2/${name}.json`, import.meta.url), 'utf8'));
}

test('only the local protocol accepts valid command messages, in the declared direction', () => {
  for (const name of ['command.execute', 'command.result', 'command.result.ack']) {
    const frame = fixture(name);
    assert.equal(local.isAgentToBrainMessage(frame), name === 'command.result', name);
    assert.equal(local.isBrainToAgentMessage(frame), name !== 'command.result', name);
    assert.equal(store.isAgentToBrainMessage(frame), false, name);
    assert.equal(store.isBrainToAgentMessage(frame), false, name);
  }
});

test('the Store rejects the local capability and policy even when attached to a shared message', () => {
  const hello = fixture('agent.hello');
  const applied = fixture('config.applied');
  applied.payload.capabilities.push({ capability: 'command.message.send', status: 'active', detail: null });
  for (const frame of [hello, applied]) {
    assert.equal(local.parseAgentToBrainMessage(frame), frame);
    assert.throws(() => store.parseAgentToBrainMessage(frame), /capabilities/);
    frame.payload.capabilities.pop();
    assert.equal(store.parseAgentToBrainMessage(frame), frame);
  }
  const config = fixture('agent.config.document');
  assert.equal(local.parseAgentConfigDocumentResponse(config), config);
  assert.throws(() => store.parseAgentConfigDocumentResponse(config), /allowed_actions/);
  config.command_policy.allowed_actions = [];
  assert.equal(store.parseAgentConfigDocumentResponse(config), config);
});

for (const [label, protocol] of [['Store', store], ['local', local]]) {
  test(`${label} checks the entity kind and byte limits of each snapshot chunk`, () => {
    const frame = fixture('ingest.snapshot');
    const { frame_kind, through_seq, chunk_count, record_counts, max_frame_bytes, ...identity } = frame.payload;
    assert.equal(frame_kind, 'begin');
    const record = { tombstone: true, chat_id: 'a' };
    frame.payload = { ...identity, frame_kind: 'chunk', chunk_index: 0, entity_kind: 'chat', records: [record] };
    assert.equal(protocol.parseAgentToBrainMessage(frame), frame);
    assert.equal(protocol.isBrainToAgentMessage(frame), false);
    frame.payload.entity_kind = 'message';
    assert.throws(() => protocol.parseAgentToBrainMessage(frame), /records\[0\]\.message_id/);
    frame.payload.entity_kind = 'chat';
    record.chat_id = 'é'.repeat(200_000);
    assert.throws(() => protocol.parseAgentToBrainMessage(frame), /snapshot record exceeds 384 KiB/);
    record.chat_id = 'é'.repeat(140_000);
    frame.payload.records.push(record);
    assert.throws(() => protocol.parseAgentToBrainMessage(frame), /frame exceeds 512 KiB/);
  });
}
