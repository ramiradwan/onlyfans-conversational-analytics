import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import * as authoring from '../protocol/index.mts';
import * as readOnly from '../protocol/read-only.mts';
import { AUTHORING_HELLO_CAPABILITIES } from '../protocol/authoring-capabilities.mts';
import { AgentWebSocketClient } from '../transport/agent-websocket.mts';
import { ReadOnlyAgentWebSocketClient } from '../transport/read-only-agent-websocket.mts';

const fixture = JSON.parse(readFileSync(new URL('../../shared/fixtures/protocol/v2/agent.hello.json', import.meta.url), 'utf8'));

for (const [label, Client, protocol, sessionCapabilities] of [
  ['authoring', AgentWebSocketClient, authoring, AUTHORING_HELLO_CAPABILITIES],
  ['read-only', ReadOnlyAgentWebSocketClient, readOnly, readOnly.READ_ONLY_HELLO_CAPABILITIES],
]) {
  const expected = structuredClone(fixture);
  if (label === 'read-only') {
    expected.payload.capabilities = expected.payload.capabilities.filter(value => value !== 'command.message.send');
  }

  test(`${label} client preserves the v2 hello fields, order and advertised capabilities`, () => {
    for (const capabilities of [undefined, sessionCapabilities]) {
      const { payload } = expected;
      const sent = [];
      const socket = { send: frame => sent.push(frame), close() {} };
      const client = new Client({
        idFactory: () => expected.message_id,
        authTicket: payload.auth_ticket,
        identity: {
          agentInstallationId: payload.agent_installation_id,
          agentStreamId: payload.agent_stream_id,
          lastAcknowledgedSourceSeq: payload.last_acknowledged_source_seq,
          appliedConfigRevision: payload.applied_config_revision,
        },
        creatorAccountId: payload.requested_creator_account_id,
        extensionVersion: payload.extension_version,
        capabilities,
        webSocketFactory: () => socket,
      });
      try {
        client.start();
        socket.onopen();
        const frame = structuredClone(expected);
        if (capabilities) frame.payload.capabilities.push('history.catchup.v1', 'signing.parameters.v1');
        assert.deepEqual(sent, [JSON.stringify(frame)]);
      } finally {
        client.stop();
      }
    }
  });

  test(`${label} parser requires every hello field and enforces capability and value types`, () => {
    assert.equal(protocol.isAgentToBrainMessage(expected), true);
    for (const key of Object.keys(expected.payload)) {
      const missing = structuredClone(expected);
      delete missing.payload[key];
      assert.equal(protocol.isAgentToBrainMessage(missing), false, key);
    }
    for (const change of [
      { extra: 'unexpected' }, { auth_ticket: '' }, { agent_installation_id: 'invalid' },
      { requested_creator_account_id: '' }, { capabilities: [] }, { capabilities: ['unknown'] },
      { extension_version: '' }, { agent_stream_id: 'invalid' }, { last_acknowledged_source_seq: -1 },
      { applied_config_revision: 0 },
    ]) {
      assert.equal(protocol.isAgentToBrainMessage({ ...expected, payload: { ...expected.payload, ...change } }), false);
    }
    assert.equal(protocol.isAgentToBrainMessage(fixture), label === 'authoring');
  });
}
