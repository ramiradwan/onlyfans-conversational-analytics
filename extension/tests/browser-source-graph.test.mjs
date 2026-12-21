import assert from 'node:assert/strict';
import test from 'node:test';
import { auditBrowserGraph, BROWSER_ENTRIES } from '../build.mjs';

const connector = 'node_modules/local-authenticated-read-connector/src/';
const wrapper = 'packaged-signer-rule:packaged-signer-rule';
const snow = 'vendor/companion-snow/ofca_snow_wasm.js';
const workerOnly = [snow, wrapper, connector + 'signing/index.js'];
const required = {
  'background.js': [...workerOnly, 'runtime/desktop-port.mts', 'runtime/browser-surface.mts', 'runtime/packaged-snow.mts'],
  'page-hook.js': [connector + 'observations.js'],
};

test('the browser keeps stable script names and a read-only service worker', () => {
  assert.deepEqual(Object.keys(BROWSER_ENTRIES).sort(), [
    'background.js', 'content.js', 'options.js', 'page-hook-mode-full.js', 'page-hook-mode-identity.js', 'page-hook-mode-preview.js',
    'page-hook.js', 'setup.js',
  ]);
  assert.match(BROWSER_ENTRIES['background.js'], /^background-read-only\.mts$/u);
});

for (const [output, entry] of Object.entries(BROWSER_ENTRIES)) {
  test(`${output} applies the same module boundaries to all first-party sources`, () => {
    const common = ['capture/limits.mts', 'contracts/capabilities.mts', 'protocol/read-only.mts',
      'transport/agent-runtime-core.mts', 'transport/read-only-agent-runtime.mts', '../shared/browser-tasks/wire.mts'];
    const mandatory = [entry, ...(required[output] ?? [])];
    const inputs = [...mandatory, ...common];
    if (output === 'background.js') {
      assert.throws(() => auditBrowserGraph(output, [...inputs, 'ui/surface-client.mts']), /forbidden module/);
      assert.throws(() => auditBrowserGraph(output, [...inputs, 'desktop-download.json']), /belongs to the UI/);
    }
    const sources = auditBrowserGraph(output, inputs.map(name => name.replaceAll('/', '\\')));
    for (const name of [entry, ...common]) assert.ok(sources.includes(name), name);

    for (const input of mandatory) {
      assert.throws(() => auditBrowserGraph(output, inputs.filter(name => name !== input)), /omitted/, input);
    }
    for (const stem of [
      'background', 'protocol/index', 'protocol/types', 'protocol/validation', 'protocol/authoring-capabilities',
      'transport/agent-command-service', 'ui/transport/agent-command-service', 'runtime/background',
      'transport/agent-runtime', 'transport/agent-websocket', 'transport/agent-config-client',
      'transport/chrome-adapter', 'transport/config-http-adapter', 'transport/chrome-adapter-core',
      'transport/read-only-chrome-adapter', 'transport/read-only-config-http-adapter',
      'transport/secure-local-fetch', 'transport/durable-outbox', 'transport/history-coordinator',
      'transport/delivery-capture-ingestion', 'transport/capture-ingestion', 'transport/signer-normalization',
      'transport/indexeddb-ingestion-storage', 'tests/helper', 'ui/qa/helper', 'test-fixtures/helper',
    ]) {
      for (const suffix of ['.js', '.mjs', '.ts', '.mts']) {
        assert.throws(() => auditBrowserGraph(output, [...inputs, stem + suffix]), /forbidden module/, stem + suffix);
      }
    }
    for (const input of [
      'capture/limits.js', 'runtime/obsolete.mjs', 'runtime/../tools/helper.ts', 'runtime/tools/helper.ts',
      'unknown:script.ts', '../shared/unreviewed.ts', 'node_modules/unreviewed/index.js',
      'vendor/companion-snow/ofca_snow_wasm.mts', connector + 'observations.ts',
      ...(output === 'background.js' ? [] : workerOnly),
    ]) {
      assert.throws(() => auditBrowserGraph(output, [...inputs, input]), input);
    }
  });
}
