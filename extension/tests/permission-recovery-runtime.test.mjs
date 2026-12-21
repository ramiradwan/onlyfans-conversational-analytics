import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';

import {
  requiredOriginsForMode,
} from '../runtime/permission-recovery.mts';

test('permission recovery requests only the origins required by the active mode', () => {
  assert.deepEqual(requiredOriginsForMode('preview'), ['https://onlyfans.com/*']);
  assert.deepEqual(requiredOriginsForMode('full'), [
    'https://onlyfans.com/*',
  ]);
  assert.deepEqual(requiredOriginsForMode('paused'), []);
});

test('both runtime graphs propagate the manifest version into transport construction', async () => {
  const { createAgentRuntime } = await import('../transport/agent-runtime.mts');
  const { createReadOnlyAgentRuntime } = await import('../transport/read-only-agent-runtime.mts');
  for (const createRuntime of [createAgentRuntime, createReadOnlyAgentRuntime]) {
    const versions = [];
    const runtime = createRuntime({
      chromeApi: { runtime: { getManifest: () => ({ version: '42.1.7' }) } },
      chromeAdapter: {
        onWake: () => () => {},
        loadBrainBinding: async () => ({ creatorAccountId: 'fixture', authTicket: 'fixture' }),
        loadAgentInstallationId: async () => 'fixture-installation',
      },
      ingestionStorageFactory: () => ({ runTransaction() {} }),
      outboxFactory: () => ({ initialize: async () => ({ agent_stream_id: 'stream' }) }),
      configHttpFactory: () => ({}),
      configClientFactory: () => ({ async initialize() {} }),
      transportFactory({ extensionVersion }) {
        versions.push(extensionVersion);
        return { start() {}, stop() {} };
      },
    });
    try {
      await runtime.start();
      assert.deepEqual(versions, ['42.1.7']);
    } finally {
      await runtime.suspend();
    }
  }
});

test('Options exposes permission recovery and payload-free health fields', async () => {
  const [html, source] = await Promise.all([
    readFile(new URL('../options.html', import.meta.url), 'utf8'),
    readFile(new URL('../options.mts', import.meta.url), 'utf8'),
  ]);
  assert.match(html, /id="restore-access"/);
  assert.doesNotMatch(html, /id="reload-tabs"/);
  assert.doesNotMatch(source, /reload_required/);
  assert.match(html, /id="capture-health"/);
  assert.match(source, /capture_drop_counts/);
  assert.match(source, /startup_error_code/);
  assert.doesNotMatch(source, /http:\/\/bridge\.localhost:17871/);
});
