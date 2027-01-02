// Run after the extension build with the extension and e2e-capture dependencies installed.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:https';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { build } from 'esbuild';
import { chromium } from 'playwright';
import { extensionWorker } from '../../tools/e2e-capture/lib/extension-browser.mjs';
import { EXTENSION_ROOT, PRODUCT_ROOT, pythonExecutable } from '../../tools/e2e-capture/lib/paths.mjs';
import { confirmFullDocument } from '../../tools/visual-capture/page-hook-control-fixture.mjs';
import { TRAVERSAL_CREATOR, nativeTraversalBody } from '../tests/signer-traversal-scenario.mjs';
import { fixtureRule } from './parameter-publication-producer.mjs';
import { platformDocument, signature } from './parameter-platform-fixture.mjs';

test('the installed connector reads three pages after its 400 with just one native account request', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'connector-continuity-'));
  const extension = path.join(root, 'extension');
  await mkdir(extension);
  const startup = Promise.withResolvers();
  let context, server;
  t.after(async () => {
    startup.resolve();
    await context?.close();
    server?.closeAllConnections();
    server?.close();
    await rm(root, { recursive: true, force: true });
  });
  const tls = JSON.parse(execFileSync(pythonExecutable(), ['-B',
    path.join(PRODUCT_ROOT, 'tools/signing-parameter-qualification/prepare_platform_tls.py'),
    '--directory', path.join(root, 'tls')]));
  const rule = fixtureRule('frontend-A');
  const answers = [];
  server = createServer({ cert: await readFile(tls.certificate), key: await readFile(tls.private_key_path) }, (req, res) => {
    if (req.url === '/') {
      res.writeHead(200, { 'Content-Type': 'text/html' });
      return res.end(platformDocument(rule.source_revision, { loadOnly: true }));
    }
    if (req.url === '/startup') return void startup.promise.then(() => res.end());
    const url = new URL(req.url, 'https://onlyfans.com');
    const identity = url.pathname === '/api2/v2/users/me';
    if (!identity && url.pathname !== '/api2/v2/chats/101/messages') return res.writeHead(404).end();
    const user = req.headers['user-id'];
    const valid = signature(rule, req.headers.time, req.url, user ?? '0') === req.headers.sign;
    const status = valid ? 200 : 400;
    answers.push([identity ? user ? 'connector' : 'page' : req.url, status]);
    res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', 'x-of-rev': rule.source_revision });
    res.end(JSON.stringify(valid ? nativeTraversalBody({ operation: identity ? 'identity' : 'message-page', url }) : {}));
  });
  await new Promise((resolve, reject) => server.on('error', reject).listen(0, '127.0.0.1', resolve));

  // Only the connector and its message positions need a real worker. Use the built page hook in the document.
  await writeFile(path.join(extension, 'manifest.json'), JSON.stringify({
    manifest_version: 3, name: 'Connector fixture', version: '1',
    permissions: ['scripting', 'webRequest', 'storage'], host_permissions: ['https://onlyfans.com/*'],
    background: { service_worker: 'background.js' },
  }));
  await build({ absWorkingDir: EXTENSION_ROOT, stdin: { resolveDir: EXTENSION_ROOT, contents:
    `export * from 'local-authenticated-read-connector/browser-signing';
    export { messagePageCursor } from './transport/history-page.mts';` },
  bundle: true, globalName: 'connector', outfile: path.join(extension, 'background.js') });
  context = await chromium.launchPersistentContext(path.join(root, 'profile'), {
    channel: 'chromium', headless: true, args: [
      '--disable-extensions-except=' + extension, '--load-extension=' + extension, '--no-proxy-server',
      '--host-resolver-rules=MAP onlyfans.com 127.0.0.1:' + server.address().port + ', MAP * ~NOTFOUND',
      '--ignore-certificate-errors-spki-list=' + tls.spki_sha256_base64,
    ],
  });
  const worker = await extensionWorker(context);
  const page = await context.newPage();
  await page.addInitScript(() => {
    globalThis.__OFCA_CAPTURE_MODE__ = 'full';
    globalThis.identities = [];
    window.addEventListener('message', ({ data }) => {
      if (data?.type?.startsWith('ofca.provisioning.identity.')) {
        identities.push([data.authenticated_profile?.creator_account_id, data.page_epoch]);
      }
    });
  });
  await page.goto('https://onlyfans.com/');
  await page.addScriptTag({ path: path.join(EXTENSION_ROOT, 'dist/page-hook.js') });
  await confirmFullDocument(page);
  await worker.evaluate(async ({ rule, account }) => {
    globalThis.provider = await connector.createChromeBrowserSigningProvider({
      packagedRule: rule, expectedIdentity: account, captureMode: 'observe-only',
    });
    globalThis.proof = provider.refresh();
  }, { rule, account: TRAVERSAL_CREATOR });
  const deadline = Date.now() + 5000;
  while (!await worker.evaluate(() => chrome.webRequest.onCompleted.hasListeners())) {
    assert.ok(Date.now() < deadline, 'connector is listening during page startup');
    await delay(20);
  }
  startup.resolve();
  await worker.evaluate(async () => { await proof; });
  await page.waitForFunction(() => identities.length >= 2);
  const original = await page.evaluate(() => identities[0]);
  assert.equal(original[0], TRAVERSAL_CREATOR);
  let cursor = null;
  for (let i = 0; i < 3; i++) {
    assert.deepEqual(await page.evaluate(() => identities.at(-1)), original);
    cursor = await worker.evaluate(async cursor => {
      const result = await provider.read({ operation: 'message-page', refreshMode: 'never',
        parameters: { conversationId: '101', query: { limit: 2, cursor: connector.messagePageCursor('101', cursor) } } });
      if (!result.success) throw new Error('message page refused');
      return result.data.continuation;
    }, cursor);
    assert.equal(cursor === null, i === 2);
  }
  assert.deepEqual(answers, [['page', 200], ['connector', 200], ['connector', 400],
    ...['9007199254740991', '899', '898'].map(id => [`/api2/v2/chats/101/messages?limit=2&id=${id}&order=desc`, 200])]);
  assert.deepEqual(await page.evaluate(() => identities), [original, original]);
});
