import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import { readArchiveEntries } from './archive-entries.mjs';
import { customerReleaseConfig } from '../runtime/customer-release-config.mts';
import { LOCAL_PAIRING_WS, LOCAL_SERVICE_WS, LOCAL_SIGN_IN_TIMING_WS } from '../transport/local-service-endpoints.mts';
import { SNOW_WASM_FILE } from './companion-snow-release.mjs';

const hash = data => createHash('sha256').update(data).digest('hex');
const digest = data => 'sha256:' + hash(data);
const document = (files, name) => JSON.parse(new TextDecoder().decode(files[name]));

const worlds = {
  'background.js': 'MV3 service worker',
  'content.js': 'isolated content script',
  'page-hook.js': 'main world observer',
  'page-hook-mode-identity.js': 'main world identity mode',
  'page-hook-mode-preview.js': 'main world Preview mode',
  'page-hook-mode-full.js': 'main world Full mode',
  'setup.js': 'persistent workspace',
  'options.js': 'extension settings',
};

const permissionOwners = {
  alarms: ['runtime/consent-controller.mts', 'runtime/browser-auth.mts', 'runtime/signing-parameters.mts'],
  identity: ['runtime/browser-auth.mts'],
  scripting: ['runtime/content-attachment.mts', 'runtime/desktop-port.mts'],
  storage: ['runtime/consent-controller.mts', 'runtime/preview-metrics.mts', 'runtime/onboarding-workspace-store.mts'],
  unlimitedStorage: ['transport/read-only-indexeddb-ingestion-storage.mts'],
  webRequest: ['runtime/observer-signer.mts'],
  'https://onlyfans.com/*': ['runtime/content-attachment.mts', 'runtime/document-observer.mts'],
  'http://bridge.localhost/*': ['runtime/desktop-port.mts', 'runtime/browser-task-owner.mts'],
};

// The caller has completed the archive audit and has the exact esbuild graphs
// that produced these bytes. No local paths, signing inputs or browsing data.
export async function writeTechnicalReview({ path, filename, digest: expected, entries, compiled, qualification, excludedModules }) {
  const bytes = await readFile(filename);
  assert.equal(digest(bytes), expected, 'candidate changed after audit');
  const files = readArchiveEntries(bytes);
  const manifest = document(files, 'manifest.json');
  const metadata = document(files, 'build-meta.json');
  const config = document(files, 'extension-config.json');
  const bundles = {};
  const sources = new Set();
  for (const [file, entry] of Object.entries(entries)) {
    const bundle = compiled.get(file);
    assert.ok(worlds[file] && bundle.inputs.includes(entry), file);
    assert.equal(digest(bundle.bytes), metadata.outputs[file], file);
    assert.equal(digest(files[file]), metadata.outputs[file], file);
    for (const source of bundle.sources) sources.add(source);
    bundles[file] = { entry, environment: worlds[file], sha256: hash(files[file]), inputs: bundle.inputs };
  }
  const permissions = [];
  for (const group of ['permissions', 'optional_permissions', 'host_permissions', 'optional_host_permissions']) {
    for (const permission of manifest[group]) {
      const owners = permissionOwners[permission];
      assert.ok(owners?.length && owners.every(owner => sources.has(owner)), 'unmapped permission ' + permission);
      permissions.push({ group, permission, owners });
    }
  }
  const report = {
    schema: 'ofca-extension-technical-review/v1',
    artifact_sha256: hash(bytes),
    qualification_only: qualification,
    extension_version: manifest.version,
    minimum_chrome_version: manifest.minimum_chrome_version,
    extension_id: metadata.extension_id,
    bundles,
    permissions,
    network: [
      { destination: manifest.optional_host_permissions[0], purpose: 'User-approved page observations and optional history reads' },
      { destination: LOCAL_PAIRING_WS, purpose: 'Local pairing and confirmation' },
      { destination: LOCAL_SERVICE_WS, purpose: 'Account-scoped status, capture, configuration and delivery' },
      { destination: LOCAL_SIGN_IN_TIMING_WS, purpose: 'Desktop sign-in timing' },
      { destination: manifest.externally_connectable.matches[0], purpose: 'Desktop helper navigation and scoped browser tasks' },
      { destination: metadata.workspace_hosted_origin, purpose: 'Sign-in window navigation' },
      { destination: config.privacy_policy_url, purpose: 'User-opened privacy information' },
      ...(customerReleaseConfig.desktop_app_download_url ? [{
        destination: customerReleaseConfig.desktop_app_download_url, purpose: 'User-opened desktop download',
      }] : []),
      ...Object.values(config.support_channels ?? {}).map(url => ({ destination: url, purpose: 'User-opened support link' })),
    ],
    persistence: [
      { owner: 'runtime/preview-metrics.mts', data: 'Local seven-day activity tokens and direction counts', removal: 'Expiry, clear Preview or delete extension data' },
      { owner: 'runtime/onboarding-workspace-store.mts', data: 'Scoped setup draft and workspace', removal: 'Workspace reset or deletion' },
      { owner: 'runtime/activation-evidence.mts', data: 'Local activation evidence', removal: 'Delete extension data' },
      { owner: 'transport/read-only-indexeddb-ingestion-storage.mts', data: 'Account-local capture and pending delivery', removal: 'Account storage deletion' },
      { owner: 'runtime/companion-pairing-store.mts', data: 'Browser pairing', removal: 'Forget pairing or delete extension data' },
    ],
    deletion: ['runtime/consent-deletion.mts', 'runtime/local-data.mts'],
    dependencies: { connector: metadata.signer, archive: metadata.signer_tarball,
      companion: metadata.companion_snow, wasm: { file: SNOW_WASM_FILE, sha256: hash(files[SNOW_WASM_FILE]) } },
    audit: { deterministic_build: metadata.determinism_verified, read_only_graph: 'passed',
      excluded_local_modules: excludedModules, executable_scan: 'passed', zip_audit: 'passed' },
    browser_results: {},
  };
  for (const owner of [...report.persistence.map(item => item.owner), ...report.deletion]) {
    assert.ok(sources.has(owner), 'unmapped data owner ' + owner);
  }
  await writeFile(path, JSON.stringify(report, null, 2) + '\n', { flag: 'wx' });
}

export async function recordBrowserResults({ path, artifact, browsers }) {
  const report = JSON.parse(await readFile(path, 'utf8'));
  const sha256 = hash(await readFile(artifact));
  assert.equal(report.artifact_sha256, sha256, 'browser evidence belongs to another archive');
  for (const [label, result] of Object.entries(browsers)) {
    assert.equal(result.label, label);
    assert.equal(result.artifact_sha256, sha256);
    assert.equal(result.extension_id, report.extension_id);
    assert.equal(result.result, 'passed');
  }
  report.browser_results = browsers;
  await writeFile(path, JSON.stringify(report, null, 2) + '\n');
}
