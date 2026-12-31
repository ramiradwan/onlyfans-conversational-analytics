import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';
import { deriveExtensionId, unpackedExtensionId } from './extension-id.mjs';
import { checkSmokeResults } from './browser-smoke.mjs';
import { readArchiveEntries } from './archive-entries.mjs';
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

const permissionDetails = {
  alarms: {
    owners: ['runtime/pending-expiry.mts', 'runtime/consent-controller.mts', 'runtime/browser-auth.mts', 'runtime/signing-parameters.mts'],
    reason: 'Wakes the extension to clear expired data and retry the desktop connection.',
  },
  scripting: {
    owners: ['runtime/content-attachment.mts', 'runtime/desktop-port.mts'],
    reason: 'Runs the activity counter on approved pages and checks the desktop app’s setup tab.',
  },
  storage: {
    owners: ['runtime/consent-controller.mts', 'runtime/preview-metrics.mts', 'runtime/onboarding-workspace-store.mts'],
    reason: 'Saves setup choices in this browser profile and removes old copies of Preview counts after encryption.',
  },
  unlimitedStorage: {
    owners: ['transport/read-only-indexeddb-ingestion-storage.mts'],
    reason: 'Message batches waiting to reach the desktop app can exceed the browser’s storage limit.',
  },
  webRequest: {
    owners: ['runtime/observer-signer.mts'],
    reason: 'Checks request and response headers to retrieve message history when enabled.',
  },
  'https://onlyfans.com/*': {
    owners: ['runtime/content-attachment.mts', 'runtime/document-observer.mts'],
    reason: 'Reads activity as it loads on OnlyFans and fetches message history if enabled.',
  },
  'http://bridge.localhost/*': {
    owners: ['runtime/desktop-port.mts', 'runtime/browser-task-owner.mts'],
    reason: 'Identifies the local tab that connects the extension to the desktop app.',
  },
};

const reviewerSteps = [
  'Open the extension after a fresh install. Analytics is off.',
  'Choose “Start with Preview”. Review the notices and choose “Not now”. Analytics stays off.',
  'Open Settings. Under “Delete extension data”, select “Delete” and confirm. This clears extension data in this browser profile. Messages saved in the desktop app stay there.',
];

// The caller has completed the archive audit and has the exact esbuild graphs
// that produced these bytes. No local paths, signing inputs or browsing data.
export async function writeTechnicalReview({ path, filename, digest: expected, entries, compiled, qualification, excludedModules, customerReleaseConfig }) {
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
      const { owners, reason } = permissionDetails[permission] ?? {};
      assert.ok(owners?.length && owners.every(owner => sources.has(owner)), 'unmapped permission ' + permission);
      assert.ok(reason?.trim(), 'missing reason for permission ' + permission);
      permissions.push({ group, permission, owners, reason });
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
    reviewer_steps: reviewerSteps,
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
      { owner: 'runtime/preview-storage.mts', data: 'Seven-day activity records and their matching key, encrypted together', removal: 'Expiry, clear Preview or delete extension data' },
      { owner: 'runtime/onboarding-workspace-store.mts', data: 'Scoped setup draft and workspace', removal: 'Workspace reset or deletion' },
      { owner: 'runtime/activation-evidence.mts', data: 'Local activation evidence', removal: 'Delete extension data' },
      {
        owner: 'transport/pending-message-delivery.mts',
        data: 'Encrypted message text waiting for the desktop app',
        removal: 'Text expires seven days after the extension first saves it in this browser. '
          + 'The extension removes it sooner if the app confirms receipt, the extension detects that the message or chat was deleted, '
          + 'or you delete the extension data. If the browser is closed at expiry, cleanup runs when it reopens.',
      },
      {
        owner: 'transport/read-only-indexeddb-ingestion-storage.mts',
        data: 'Chat details, comparison tags, activity records and deletion markers',
        removal: 'These records can remain after the app confirms receipt. Deleting the extension data for that account clears them.',
      },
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

export async function recordBrowserResults({ path, artifact, browsers, sourceRevision, extractedDir }) {
  const report = JSON.parse(await readFile(path, 'utf8'));
  const bytes = await readFile(artifact);
  const sha256 = hash(bytes);
  const metadata = document(readArchiveEntries(bytes), 'build-meta.json');
  assert.equal(report.extension_id, deriveExtensionId(metadata.development_key));
  assert.equal(report.artifact_sha256, sha256, 'browser evidence belongs to another archive');
  checkSmokeResults(browsers, { artifactDigest: sha256, sourceRevision, extensionId: unpackedExtensionId(extractedDir) });
  report.source_revision = sourceRevision;
  report.browser_results = browsers;
  await writeFile(path, JSON.stringify(report, null, 2) + '\n');
}
