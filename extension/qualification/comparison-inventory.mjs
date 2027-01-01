import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile, readdir } from 'node:fs/promises';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { readArchiveEntries } from './archive-entries.mjs';
import { run } from './build-package.mjs';

const hash = data => createHash('sha256').update(data).digest('hex');
const decode = bytes => JSON.parse(new TextDecoder().decode(bytes));

// Use each revision's Vite, config and locked dependencies. Record local inputs,
// including lazy imports and copied public assets. Never write into app/static.
async function frontendInputs(root) {
  const dir = path.join(root, 'frontend');
  const require = createRequire(path.join(dir, 'package.json'));
  const { build } = await import(pathToFileURL(require.resolve('vite')));
  const files = new Set();
  function record(id) {
    if (!path.isAbsolute(id)) return; // Vite's virtual modules.
    const file = path.relative(root, id.split('?')[0]).replaceAll('\\', '/');
    assert.ok(!file.startsWith('../') && !path.isAbsolute(file), 'frontend input outside checkout');
    if (!file.includes('/node_modules/')) files.add(file);
  }
  await build({
    root: dir,
    envFile: false,
    logLevel: 'error',
    build: { write: false },
    plugins: [{
      name: 'inventory-frontend-inputs',
      generateBundle() {
        for (const id of this.getModuleIds()) record(id);
      },
    }],
  });
  assert.ok(files.has('frontend/index.html'), 'missing frontend dependency graph');
  for (const entry of await readdir(path.join(dir, 'public'), { recursive: true, withFileTypes: true })) {
    if (entry.isFile()) record(path.join(entry.parentPath, entry.name));
  }
  return [...files].sort();
}

const script = fileURLToPath(import.meta.url);
// Vite loads native libraries. Exit before removing the old tree so Windows
// releases its file locks, and resolve plugins against that tree's own lockfile.
if (path.resolve(process.argv[1] ?? '') === script) {
  process.stdout.write(JSON.stringify(await frontendInputs(process.cwd())));
}

function sourcePath(input) {
  // The signer wrapper is a virtual module supplied by build.mjs.
  if (input === 'packaged-signer-rule:packaged-signer-rule') return 'extension/build.mjs';
  const source = path.posix.join('extension', input);
  assert.ok(!source.startsWith('../') && !/[:\\]/u.test(source) && !input.startsWith('/'), 'invalid bundle input');
  return source;
}

export function archiveInventory(bytes, report) {
  const entries = readArchiveEntries(bytes);
  const manifest = decode(entries['manifest.json']);
  const meta = decode(entries['build-meta.json']);
  assert.equal(report.schema, 'ofca-extension-technical-review/v1');
  assert.equal(report.qualification_only, true);
  assert.equal(report.artifact_sha256, hash(bytes), 'report belongs to a different archive');
  assert.equal(report.extension_version, manifest.version);
  assert.equal(report.audit.zip_audit, 'passed');
  assert.equal(report.audit.read_only_graph, 'passed');
  const hashes = Object.fromEntries(Object.keys(entries).sort().map(key => [key, hash(entries[key])]));
  const scripts = Object.keys(hashes).filter(name => name.endsWith('.js'));
  assert.ok(scripts.length > 0, 'missing browser scripts');
  assert.deepEqual(Object.keys(report.bundles).sort(), scripts, 'incomplete browser graph');
  const inputs = {};
  for (const script of scripts) {
    const bundle = report.bundles[script];
    assert.equal(bundle.sha256, hashes[script], 'different browser script');
    assert.ok(bundle.inputs.includes(bundle.entry), 'missing entry module');
    inputs[script] = [...new Set(bundle.inputs.map(sourcePath))].sort();
  }
  return {
    entries: hashes,
    manifest,
    version: manifest.version,
    signer: meta.signer,
    zip_sha256: report.artifact_sha256,
    destinations: [...new Set(report.network.map(item => item.destination))].sort(),
    inputs,
  };
}

export async function inventory(root, archive, signal) {
  const bytes = await readFile(archive);
  const report = decode(await readFile(path.join(path.dirname(archive), 'technical-review.json')));
  return {
    ...archiveInventory(bytes, report),
    desktop: decode(await readFile(path.join(root, 'packaging/runtime-files.json'))),
    frontend_inputs: JSON.parse(await run(process.execPath, [script], { cwd: root, capture: true, signal })),
  };
}

export function comparison({ product, tree, baseline, before, after }) {
  const names = new Set([...Object.keys(before.entries), ...Object.keys(after.entries)]);
  const changed = [...names].filter(name => before.entries[name] !== after.entries[name]).sort();
  return { schema: 1, product, tree, baseline, before, after, changed, inputs: after.inputs, qualification_only: true };
}
