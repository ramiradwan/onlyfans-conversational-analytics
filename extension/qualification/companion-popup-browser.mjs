import assert from 'node:assert/strict';
import { cp, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium, expect } from '@playwright/test';
import { build } from 'esbuild';

// UI composition with a synthetic peer; native qualification covers cryptography.
const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const temporary = await mkdtemp(path.join(tmpdir(), 'ofca-companion-popup-'));
const directory = path.join(temporary, 'extension');
let context;
try {
  await cp(path.join(root, 'dist'), directory, { recursive: true });
  const manifest = JSON.parse(await readFile(path.join(directory, 'manifest.json'), 'utf8'));
  for (const name of ['setup', 'options']) await build({
    entryPoints: [path.join(root, `${name}.mts`)], bundle: true, format: 'iife', outfile: path.join(directory, `${name}.js`),
  });
  await build({ stdin: { resolveDir: root, contents: `
    import { createCompanionClient } from './runtime/companion-client.mts';
    import { registerSurfaceNavigation } from './runtime/ui-surfaces.mts';
    import { PlainNoise } from './test-fixtures/pairing/plain-noise.mjs';
    import { b64u } from './transport/pairing-contract.mts';
    registerSurfaceNavigation();
    const state = { cancelled: 0, receivedPair: 0, senders: [] };
    globalThis.popupQualificationState = () => structuredClone(state);
    chrome.runtime.onConnect.addListener((port) => state.senders.push(port.sender.url));
    const client = createCompanionClient({ allowsFull: () => true, detectedAccountId: async () => 'synthetic-creator',
      accountDatabaseName: async () => 'unused', loadTrust: async () => ({}),
      loadSnow: async () => ({ SnowSession: PlainNoise, generateStaticKeypair: () => new Uint8Array(64) }),
      storeFactory: async () => ({ status: async () => ({ paired: false }),
        begin: async () => ({ requestId: 'synthetic', deadline: Math.floor(Date.now() / 1000) + 300,
          request: { type: 'pair.request', agent_noise_key: b64u(new Uint8Array(32).fill(9)) } }),
        channelKey: async () => new Uint8Array(32),
        acceptOffer: async () => ({ confirm: { type: 'pair.confirm' }, comparisonCode: '123456' }),
        cancel: async () => { state.cancelled++; },
      }),
      wireFactory: async (_url, { signal }) => {
        state.receivedPair++;
        const replies = [new Uint8Array(32).fill(7), new Uint8Array(48), new TextEncoder().encode('{}')];
        return { close() {}, onClose: () => () => {}, send: async () => {},
          receive: async () => replies.shift() ?? new Promise((_resolve, reject) =>
            signal.addEventListener('abort', () => reject(signal.reason), { once: true })) };
      },
    });
    client.registerPopup();
    chrome.runtime.onMessage.addListener((message, _sender, reply) => {
      if (message.type === 'ofca.ui.snapshot') reply({ ok: true, result: { status: {
        onlyfans_permission: true, local_service_permission: true, capture_control_owner: 'offline',
        consent: { mode: 'full' }, phase: 'identity', observer: { attachment: 'ready', closed: false, account: 'known' }, preview: { message_observations: 0, chat_observations: 0, inbound_observations: 0, outbound_observations: 0 },
        brain_reachable: false, delivery: { transport_state: 'disconnected', runtime_ready: false, pending_entries: 0 },
      }, legal: {
        configured: true, consent_mode: 'full', flow: { terms_event_id: 'synthetic', risk_event_id: 'synthetic', stage: 'complete' },
      } } });
    });
  ` }, bundle: true, format: 'esm', outfile: path.join(directory, 'popup-qualification.mjs') });
  await writeFile(path.join(directory, 'manifest.json'), JSON.stringify({ ...manifest,
    background: { service_worker: 'popup-qualification.mjs', type: 'module' } }));
  const browser = process.argv[2];
  context = await chromium.launchPersistentContext(path.join(temporary, 'profile'), {
    ...(browser && browser !== 'playwright' ? { executablePath: browser } : { channel: 'chromium' }),
    headless: true, args: [`--disable-extensions-except=${directory}`, `--load-extension=${directory}`],
  });
  // Stub only page reachability; never contact a desktop app on the host.
  await context.addInitScript(() => { window.WebSocket = class {
    constructor() { queueMicrotask(() => this.onopen?.()); } close() {}
  }; });
  const worker = context.serviceWorkers()[0] ?? await context.waitForEvent('serviceworker');
  const id = new URL(worker.url()).host;
  const state = () => worker.evaluate(() => globalThis.popupQualificationState());
  const options = await context.newPage();
  await options.goto(`chrome-extension://${id}/options.html`);
  await options.locator('#open-connection-details').click();
  await expect(options.locator('#open-code-comparison')).toBeVisible();
  const opened = context.waitForEvent('page');
  await options.locator('#open-code-comparison').click();
  const comparison = await opened;
  await comparison.waitForURL(`chrome-extension://${id}/setup.html`);
  assert.equal((await state()).receivedPair, 0);
  await comparison.locator('#open-desktop').click();
  await expect(comparison.locator('#desktop-comparison-code')).toHaveText('123 456');
  await options.bringToFront();
  await expect(comparison.locator('#desktop-comparison-code')).toHaveText('123 456');
  assert.equal((await state()).cancelled, 0);
  assert.equal((await state()).receivedPair, 1);
  assert.ok((await state()).senders.includes(`chrome-extension://${id}/setup.html`));
  await comparison.close();
  await expect.poll(async () => (await state()).cancelled).toBe(1);
  const cdp = await context.newCDPSession(options);
  const version = await cdp.send('Browser.getVersion');
  const report = { result: 'passed', browser: version.product, scope: 'synthetic_peer_workspace_composition',
    scenarios: ['persistent_setup_tab', 'focus_change_preserves_comparison', 'exact_packaged_sender_admission', 'setup_close_cancels_pairing'] };
  if (process.argv[3]) await writeFile(process.argv[3], JSON.stringify(report, null, 2) + '\n');
  process.stdout.write(JSON.stringify(report) + '\n');
} finally {
  await context?.close();
  if (!path.resolve(temporary).startsWith(path.resolve(tmpdir()) + path.sep + 'ofca-companion-popup-')) throw new Error('qualification_cleanup_path_refused');
  await rm(temporary, { recursive: true, force: true });
}
