import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { auditReadOnlyBackground, compileBrowserBundles } from '../build.mjs';

import {
  READ_ONLY_CAPABILITIES,
  parseAgentConfigDocumentResponse,
  parseAgentToBrainMessage,
} from '../protocol/read-only.mts';
import { calculateConfigDigest } from '../transport/read-only-agent-config-client.mts';
import { createReadOnlyAgentRuntime } from '../transport/read-only-agent-runtime.mts';
import { ReadOnlyAgentWebSocketClient } from '../transport/read-only-agent-websocket.mts';
import { createReadOnlyIndexedDbIngestionStorage } from '../transport/read-only-indexeddb-ingestion-storage.mts';
import { FakeIndexedDb } from './fake-indexeddb.mjs';

const EXPECTED_CONFIG_CAPABILITIES = [
  'capture.chats',
  'capture.messages',
  'capture.presence',
  'history.sync',
];
const FORBIDDEN_SURFACES = Object.freeze([
  /AgentCommandService/,
  /command\.execute/,
  /command\.message\.send/,
  /command\.result/,
  /command_results/,
  /loadCommandState/,
  /message\.send/,
  /onCommand/,
  /saveCommandState/,
]);

class FakeSocket {
  constructor() {
    this.readyState = 0;
    this.sent = [];
    this.closed = null;
  }

  open() {
    this.readyState = 1;
    this.onopen?.();
  }

  receive(document) {
    this.onmessage?.({ data: JSON.stringify(document) });
  }

  send(value) {
    this.sent.push(JSON.parse(value));
  }

  close(code, reason) {
    this.closed = { code, reason };
    this.readyState = 3;
  }
}

function session() {
  return {
    type: 'agent.session',
    protocol_version: '2',
    message_id: '30000000-0000-4000-8000-000000000001',
    payload: {
      connection_id: '40000000-0000-4000-8000-000000000001',
      fencing_token: 'fence-1',
      creator_account_id: 'creator-1',
      agent_installation_id: '10000000-0000-4000-8000-000000000001',
      agent_stream_id: '20000000-0000-4000-8000-000000000001',
      committed_source_seq: 0,
      resume_action: 'resume',
      required_config_revision: 'config-1',
      reconnect_auth_ticket: 'reconnect-1',
      config_auth_ticket: 'config-auth-1',
      pending_snapshot_id: null,
      next_expected_chunk_index: 0,
      lease: { heartbeat_interval_seconds: 30, lease_timeout_seconds: 90 },
    },
  };
}

test('Store background graph contains only read-only transport and protocol surfaces', async () => {
  const bundles = await compileBrowserBundles();
  const worker = bundles.get('background.js');
  const bundledSource = new TextDecoder().decode(worker.bytes);
  auditReadOnlyBackground(bundledSource);
  for (const filename of worker.sources) {
    const source = await readFile(new URL(`../${filename}`, import.meta.url), 'utf8');
    for (const expression of FORBIDDEN_SURFACES) {
      assert.doesNotMatch(source, expression, filename);
    }
  }
  for (const expression of FORBIDDEN_SURFACES) {
    assert.doesNotMatch(bundledSource, expression, 'bundled Store background');
  }
});

test('read-only runtime advertises six capabilities in agent.hello and four in config.applied', { timeout: 5_000 }, async (t) => {
  const socket = new FakeSocket();
  const admission = session();
  const document = configDocument();
  document.digest = await calculateConfigDigest(document);
  const configured = Promise.withResolvers();
  const runtime = createReadOnlyAgentRuntime({
    extensionVersion: '2.0.4',
    creatorAccountId: admission.payload.creator_account_id,
    installationId: 'fixture-installation',
    authTicket: 'bootstrap-1',
    storageKey: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
    chromeAdapter: {
      onWake: () => () => {},
      loadAgentInstallationId: async () => admission.payload.agent_installation_id,
    },
    ingestionStorageFactory: (options) => createReadOnlyIndexedDbIngestionStorage(new FakeIndexedDb(), options),
    configHttpFactory: () => ({
      fetchConfig: async () => ({ status: 200, etag: document.etag, document }),
    }),
    onConfigurationChanged: configured.resolve,
    transportFactory: (options) => new ReadOnlyAgentWebSocketClient({
      ...options,
      webSocketFactory: () => socket,
      onValidationError: configured.reject,
    }),
  });
  t.after(() => runtime.suspend());
  await runtime.start();
  socket.open();
  const [hello] = socket.sent;
  assert.equal(hello.type, 'agent.hello');
  assert.deepEqual(hello.payload.capabilities, [
    ...EXPECTED_CONFIG_CAPABILITIES,
    'history.catchup.v1',
    'signing.parameters.v1',
  ]);

  admission.payload.agent_stream_id = hello.payload.agent_stream_id;
  socket.receive(admission);
  await configured.promise;
  const applied = socket.sent.find((frame) => frame.type === 'config.applied');
  assert.ok(applied, 'runtime did not send config.applied');
  assert.equal(applied.payload.outcome, 'applied');
  assert.equal(applied.payload.config_revision, document.config_revision);
  assert.deepEqual(applied.payload.capabilities, EXPECTED_CONFIG_CAPABILITIES.map(
    (capability) => ({ capability, status: 'active', detail: null }),
  ));
});

test('standalone read-only client defaults to four capabilities and rejects command frames', () => {
  assert.deepEqual(READ_ONLY_CAPABILITIES, EXPECTED_CONFIG_CAPABILITIES);
  const sockets = [];
  const validationErrors = [];
  const client = new ReadOnlyAgentWebSocketClient({
    extensionVersion: '2.0.1',
    identity: {
      agentInstallationId: '10000000-0000-4000-8000-000000000001',
      agentStreamId: '20000000-0000-4000-8000-000000000001',
      lastAcknowledgedSourceSeq: 0,
      appliedConfigRevision: null,
    },
    creatorAccountId: 'creator-1',
    authTicket: 'bootstrap-1',
    webSocketFactory: () => {
      const socket = new FakeSocket();
      sockets.push(socket);
      return socket;
    },
    scheduler: {
      setTimeout: () => 1,
      clearTimeout: () => {},
      setInterval: () => 1,
      clearInterval: () => {},
    },
    idFactory: () => '50000000-0000-4000-8000-000000000001',
    onValidationError: (error) => validationErrors.push(error),
  });

  client.start();
  sockets[0].open();
  assert.deepEqual(sockets[0].sent[0].payload.capabilities, READ_ONLY_CAPABILITIES);
  sockets[0].receive(session());
  sockets[0].receive({
    type: 'command.execute',
    protocol_version: '2',
    message_id: '60000000-0000-4000-8000-000000000001',
    payload: {},
  });
  assert.equal(validationErrors.length, 1);
  assert.deepEqual(sockets[0].closed, {
    code: 4002,
    reason: 'Invalid protocol frame from Brain',
  });
  assert.equal(sockets[0].sent.some((message) => message.type.startsWith('command.')), false);
});

test('read-only protocol rejects an added capability before transport', () => {
  assert.throws(() => parseAgentToBrainMessage({
    type: 'agent.hello',
    protocol_version: '2',
    message_id: '50000000-0000-4000-8000-000000000001',
    payload: {
      auth_ticket: 'ticket',
      agent_installation_id: '10000000-0000-4000-8000-000000000001',
      requested_creator_account_id: 'creator-1',
      capabilities: [...READ_ONLY_CAPABILITIES, 'mutation.unsupported'],
      extension_version: '2.0.0',
      agent_stream_id: '20000000-0000-4000-8000-000000000001',
      delivery_contract: 'confirmed-baseline-v2', last_acknowledged_source_seq: 0,
      applied_config_revision: null,
    },
  }), /capabilities/);
});

function configDocument() {
  return {
    operation: 'agent.config.document',
    protocol_version: '2',
    creator_account_id: 'creator-1',
    config_revision: 'config-1',
    config_schema_version: '2',
    digest: `sha256:${'0'.repeat(64)}`,
    etag: 'config-1',
    issued_at: '2026-08-26T00:00:00Z',
    capture_policy: {
      observation_interval_seconds: 30,
      rules: [{ resource: 'chats', url_pattern: '/api2/v2/chats', enabled: true }],
    },
    command_policy: {
      allowed_actions: [],
      max_text_length: 1,
      require_idempotency: true,
    },
    history_acquisition: {
      enabled: false,
      consent_revision: null,
      authorized_platform_creator_id: null,
      recent_window_days: 30,
      page_size: 50,
      pages_per_wake: 2,
      request_interval_ms: 1_000,
      retry_limit: 3,
    },
  };
}

test('read-only configuration accepts no platform action policy', () => {
  const document = configDocument();
  assert.equal(parseAgentConfigDocumentResponse(structuredClone(document)).config_revision, 'config-1');
  document.command_policy.allowed_actions.push('unsupported.action');
  assert.throws(() => parseAgentConfigDocumentResponse(document), /allowed_actions/);
});
