import assert from 'node:assert/strict';
import { readdir, readFile } from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';
import { compileBrowserBundles } from '../build.mjs';

// The extension's only network peers are Brain on this computer and the
// OnlyFans pages it observes. It never contacts the hosted service.
const ROOT = fileURLToPath(new URL('..', import.meta.url));
const SKIPPED = new Set(['node_modules', 'dist', 'tests', 'qualification', 'test-fixtures', 'vendor', 'qa']);
const BUILD_ONLY = new Set(['build.mjs', 'eslint.config.mjs']);
const SCRIPT_SUFFIX = /\.m?[jt]s$/u;
const ORIGINS = new Set(['https://onlyfans.com', 'http://bridge.localhost', 'http://bridge.localhost:17871', 'ws://127.0.0.1:17871']);
// Each network primitive is allowed only where it reaches the extension's own
// package or Brain's loopback socket. The page hook wraps OnlyFans' own calls.
const PRIMITIVES = [
  [/\bfetch\s*\(/u, ['runtime/companion-client', 'ui/surface-client']],
  [/XMLHttpRequest/u, ['capture/browser-attachment']],
  [/\bnew\s+WebSocket\s*\(/u, ['runtime/customer-journey', 'transport/companion-channel', 'runtime/sign-in-timing']],
  [/EventSource\s*\(/u, []],
  [/sendBeacon/u, []],
  [/importScripts\s*\(/u, []],
  [/onMessageExternal/u, []],
  [/onConnectExternal/u, ['runtime/desktop-port']],
];

async function sources(directory = ROOT, prefix = '') {
  const found = [];
  for (const entry of await readdir(directory, { withFileTypes: true })) {
    const relative = prefix ? `${prefix}/${entry.name}` : entry.name;
    if (entry.isDirectory()) {
      if (!SKIPPED.has(entry.name)) found.push(...await sources(path.join(directory, entry.name), relative));
    } else if ((SCRIPT_SUFFIX.test(entry.name) || entry.name.endsWith('.html')) && !BUILD_ONLY.has(relative)) {
      found.push([relative, await readFile(path.join(directory, entry.name), 'utf8')]);
    }
  }
  return found;
}

// Scan both worker variants and copied scripts, including every first-party
// source actually used by the package, even those outside the extension folder.
const files = new Map(await sources());
const bundles = await compileBrowserBundles();
for (const { sources: inputs } of bundles.values()) {
  for (const file of inputs) {
    if (file.startsWith('../shared/') && !files.has(file)) {
      files.set(file, await readFile(path.join(ROOT, file), 'utf8'));
    }
    assert.ok(files.has(file), `unscanned bundle input: ${file}`);
  }
}

test('extension sources name no network peer other than Brain and OnlyFans', () => {
  for (const [file, text] of files) {
    for (const match of text.matchAll(/\b(?:https?|wss?):\/\/[^\s'"`)<>/;]*/gu)) {
      const origin = match[0];
      // The identity return URI is derived from the extension's own id.
      if (origin === 'https://${chromeApi.runtime.id}.chromiumapp.org') continue;
      assert.ok(ORIGINS.has(origin), `${file} names ${origin}`);
    }
  }
});

test('network primitives appear only at their reviewed call sites', () => {
  for (const [file, text] of files) {
    for (const [primitive, allowed] of PRIMITIVES) {
      if (primitive.test(text)) assert.ok(allowed.includes(file.replace(SCRIPT_SUFFIX, '')), `${file} uses ${primitive}`);
    }
    assert.equal(/<form\b(?![^>]*method="dialog")[^>]*>/u.test(text), false, `${file} has a submitting form`);
  }
});

function assertHostedOriginOwner(file, text) {
  const tree = ts.createSourceFile(file, text, ts.ScriptTarget.Latest, true);
  const uses = [];
  function visit(node) {
    if (ts.isIdentifier(node) && node.text === 'onboardingHostedOrigin') uses.push(node);
    ts.forEachChild(node, visit);
  }
  visit(tree);
  assert.equal(uses.length, 2, `${file} imports the origin and uses it once`);
  assert.ok(ts.isImportSpecifier(uses[0].parent), file);
  const property = uses[1].parent;
  assert.ok(ts.isPropertyAssignment(property) && property.name.text === 'hostedOrigin' && property.initializer === uses[1], file);
  const call = property.parent.parent;
  assert.ok(ts.isCallExpression(call) && call.expression.text === 'createBrowserAuth' && call.arguments[0] === property.parent,
    `${file} must pass the origin to browser authentication`);
}

test('the hosted origin reaches only the sign-in popup owner', () => {
  const owners = [];
  for (const [file, text] of files) {
    if (!text.includes('onboardingHostedOrigin')) continue;
    const owner = file.replace(SCRIPT_SUFFIX, '');
    owners.push(owner);
    if (owner !== 'runtime/onboarding-release-config') assertHostedOriginOwner(file, text);
  }
  assert.deepEqual(owners.sort(), ['runtime/onboarding-release-config', 'runtime/worker']);
});

test('hosted origin ownership is independent of formatting and source language', () => {
  const prelude = "import { onboardingHostedOrigin } from './runtime/onboarding-release-config.mjs';";
  for (const file of ['background.mjs', 'background.mts']) {
    const source = `${prelude}\ncreateBrowserAuth({\n  hostedOrigin: onboardingHostedOrigin,\n  chromeApi: chrome,\n});`;
    assertHostedOriginOwner(file, source);
    assert.throws(() => assertHostedOriginOwner(file, source.replace('createBrowserAuth', 'sendElsewhere')));
    assert.throws(() => assertHostedOriginOwner(file, source + 'sendElsewhere(onboardingHostedOrigin);'));
  }
});

test('no setup-code receive handler or code entry remains', () => {
  for (const [file, text] of files) {
    assert.equal(text.includes('ofca.setup-transfer.v1'), false, file);
    assert.equal(text.includes('setup-transfer-form'), false, file);
    assert.equal(text.includes('registerSetupTransfer'), false, file);
  }
});

test('neither page nor content bundle can route platform mutations', () => {
  for (const entry of ['page-hook.js', 'content.js']) {
    for (const file of bundles.get(entry).sources) {
      assert.doesNotMatch(files.get(file), /_OF_BACKEND_|send_ws_message|send_fetch_command/u, file);
    }
  }
});
