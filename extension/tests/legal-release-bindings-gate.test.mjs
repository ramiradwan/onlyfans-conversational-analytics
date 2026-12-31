import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdtemp, readdir, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { unzipSync, zipSync } from 'fflate';
import { unpackedExtensionId } from '../qualification/extension-id.mjs';
import { recordBrowserResults } from '../qualification/technical-review.mjs';
import { auditLegalBindingLiterals } from '../qualification/legal-binding-literals.mjs';

import {
  canonicalLegalBindingsJson,
  packageChromeArtifact,
  validateLegalReleaseBindingsDocument,
} from '../build.mjs';

const run = promisify(execFile);
const EXTENSION_ROOT = fileURLToPath(new URL('..', import.meta.url));
const BUILD_SCRIPT = path.join(EXTENSION_ROOT, 'build.mjs');
const SYNTHETIC_BINDINGS = fileURLToPath(
  new URL('./fixtures/legal-instrument-bindings.synthetic.json', import.meta.url),
);
// The cross-repository pin: Legal publishes this document and the byte length
// and digest of its canonical form. It is stored verbatim and never edited.
const CONTRACT_VECTOR = fileURLToPath(
  new URL('./fixtures/legal-instrument-bindings.contract-vector.json', import.meta.url),
);
const CONTRACT_VECTOR_BYTE_LENGTH = 979;
const CONTRACT_VECTOR_DIGEST =
  'ba66e07ff67cd341f979791c71b1208ff7d274aa9217692a2e3e8d167eb1f2e9';
const PRIVACY_POLICY_URL = 'https://legal-evidence.example.com/legal/privacy';
const SYNTHETIC_SIGNING_RULE = {
  schema: 'local-packaged-signing-rule/v1',
  source_revision: 'test-fixture-revision',
  static_param: 'test-fixture-static-param',
  format: {
    prefix: 'test-prefix',
    suffix: 'test-suffix',
    checksum_indexes: [0, 7, 13],
    checksum_constant: 17,
  },
};

async function readSyntheticBindings() {
  return JSON.parse(await readFile(SYNTHETIC_BINDINGS, 'utf8'));
}

/** The digest a second party computes from the bindings file alone. */
function fileDigest(bytes) {
  return createHash('sha256').update(bytes).digest('hex');
}

/** The pretty-printed authored-order form the contract does not accept. */
function authoredOrderJson(document) {
  return `${JSON.stringify(document, null, 2)}\n`;
}

async function readBuildMetadata() {
  return JSON.parse(await readFile(path.join(EXTENSION_ROOT, 'dist', 'build-meta.json'), 'utf8'));
}

/** Run a build script and report its exit status and combined output. */
const customerRelease = fileURLToPath(new URL('./fixtures/customer-release.synthetic.json', import.meta.url));

async function runBuild(argumentList, config = customerRelease) {
  try {
    const { stdout, stderr } = await run(process.execPath, [BUILD_SCRIPT, `--customer-release-config=${config}`, ...argumentList], {
      cwd: EXTENSION_ROOT,
    });
    return { code: 0, output: stdout + stderr };
  } catch (error) {
    return { code: error.code ?? 1, output: (error.stdout ?? '') + (error.stderr ?? '') };
  }
}

/** Archives the package step leaves in the extension's dist directory. */
async function packagedArchives() {
  const names = await readdir(path.join(EXTENSION_ROOT, 'dist'));
  return names.filter((name) => /^conversation-analytics-.+\.zip$/.test(name)).sort();
}

async function clearPackagedArchives() {
  for (const name of await packagedArchives()) {
    await rm(path.join(EXTENSION_ROOT, 'dist', name), { force: true });
  }
}

async function withScratchDirectory(body) {
  const directory = await mkdtemp(path.join(tmpdir(), 'ofca-legal-bindings-'));
  try {
    const signingRule = path.join(directory, 'packaged-signing-rule.json');
    await writeFile(signingRule, JSON.stringify(SYNTHETIC_SIGNING_RULE), 'utf8');
    return await body({ directory, signingRule });
  } finally {
    await rm(directory, { force: true, recursive: true });
  }
}

test('release verification requires the Edge executable even for internal qualification', async () => {
  await assert.rejects(run(process.execPath, [
    path.join(EXTENSION_ROOT, 'qualification', 'verify-release.mjs'), '--customer-release-config=unused',
    '--legal-release-bindings=unused', '--privacy-policy-url=unused', '--chromium-min=unused',
    '--chromium-current=unused', '--qualification-report=unused',
  ], { env: { ...process.env, npm_execpath: '' } }), /--edge/);
});

test('one audited Chrome and Edge ZIP and review report reproduce across directories and time zones', async () => {
  await withScratchDirectory(async ({ directory }) => {
    const build = async (cwd, TZ, name) => {
      const out = path.join(directory, name);
      await run(process.execPath, [BUILD_SCRIPT, '--package', '--qualification', '--review-report',
        `--outdir=${out}`, `--customer-release-config=${customerRelease}`, `--legal-release-bindings=${SYNTHETIC_BINDINGS}`,
        `--privacy-policy-url=${PRIVACY_POLICY_URL}`], { cwd, env: { ...process.env, TZ } });
      const archive = path.join(out, (await readdir(out)).find(name => name.endsWith('.zip')));
      const review = path.join(out, 'technical-review.json');
      const bytes = await readFile(archive);
      return { archive, bytes, review, report: JSON.parse(await readFile(review, 'utf8')) };
    };
    const first = await build(EXTENSION_ROOT, 'Pacific/Honolulu', 'negative');
    const second = await build(directory, 'Asia/Tokyo', 'positive');
    assert.ok(first.bytes.equals(second.bytes), 'the complete archive must be byte-identical');
    assert.deepEqual(first.report, second.report);
    const files = unzipSync(first.bytes);
    const { report } = first;
    assert.equal(report.qualification_only, true);
    assert.equal(report.artifact_sha256, createHash('sha256').update(first.bytes).digest('hex'));
    assert.equal(files['technical-review.json'], undefined);
    assert.equal(files['popup.html'], undefined);
    assert.equal(files['popup.js'], undefined);
    assert.deepEqual(Object.keys(report.bundles).sort(), Object.keys(files).filter(name => name.endsWith('.js')).sort());
    assert.equal(report.bundles['background.js'].entry, 'background-read-only.mts');
    assert.ok(report.bundles['setup.js'].inputs.includes('ui/setup-render.mts'));
    assert.ok(!report.bundles['background.js'].inputs.some(name => name.startsWith('ui/')));
    const manifest = JSON.parse(new TextDecoder().decode(files['manifest.json']));
    const source = JSON.parse(await readFile(path.join(EXTENSION_ROOT, 'manifest.json'), 'utf8'));
    const metadata = JSON.parse(Buffer.from(files['build-meta.json']));
    assert.ok(!Object.hasOwn(manifest, 'key'));
    assert.deepEqual({ ...manifest, key: metadata.development_key }, source);
    for (const [name, bytes] of Object.entries(files)) {
      assert.ok((await readFile(path.join(directory, 'negative', name))).equals(bytes), name);
    }
    const extractedDir = path.join(directory, 'unpacked');
    const unpackedId = unpackedExtensionId(extractedDir);
    assert.notEqual(unpackedId, report.extension_id);
    for (const group of ['permissions', 'optional_permissions', 'host_permissions', 'optional_host_permissions']) {
      assert.deepEqual(report.permissions.filter(p => p.group === group).map(p => p.permission), manifest[group]);
    }
    assert.ok(report.permissions.every(p => p.owners.length && p.reason.trim()));
    const pending = report.persistence.find(item => item.owner === 'transport/pending-message-delivery.mts');
    assert.match(pending.removal, /seven days after .*first saves/);
    assert.match(pending.removal, /app confirms receipt/);
    assert.match(pending.removal, /message or chat was deleted/);
    assert.match(pending.removal, /cleanup runs when it reopens/);
    assert.ok(report.reviewer_steps.some(step => step.includes('Not now')));
    assert.ok(report.reviewer_steps.some(step => step.includes('Delete extension data')));
    assert.ok(report.audit.excluded_local_modules.includes('transport/agent-command-service'));
    assert.doesNotMatch(JSON.stringify(report), /"[A-Za-z]:[\\/]|file:\/\//u);
    const sourceRevision = 'a'.repeat(40);
    const smoke = (label, family, major, product) => ({
      label, family, major, product, minimum_chrome_version: '138', installation: 'unpacked', permission_prompt: 'synthetic',
      extension_id: unpackedId, artifact_sha256: report.artifact_sha256,
      source_revision: sourceRevision, result: 'passed',
      scenarios: ['toolbar_listener_registered', label === 'current' ? 'toolbar_opens_setup' : 'options_opens_setup',
        'fresh_install_off', 'legal_ui_choices', 'no_http_during_setup_actions', 'delete_reaccept_same_worker',
        'decline_preview', 'enable_preview', 'synthetic_message', 'worker_restart_preserves_preview', 'delete_preview',
        ...(label === 'edge' ? ['worker_restart_preserves_draft'] : [])],
    });
    const minimum = smoke('minimum', 'chromium', 138, 'Chrome/138.0');
    const current = smoke('current', 'chromium', 145, 'Chromium/145.0');
    const edge = smoke('edge', 'edge', 145, 'Edg/145.0');
    const browsers = { minimum, current, edge };
    const record = results => recordBrowserResults({ path: first.review, artifact: first.archive, browsers: results, sourceRevision, extractedDir });
    await assert.rejects(record({ minimum, current }));
    await assert.rejects(record({ ...browsers, extra: edge }));
    await assert.rejects(record({ ...browsers, minimum: { ...current, label: 'minimum' } }));
    await assert.rejects(record({ ...browsers, current: { ...minimum, label: 'current' } }));
    for (const change of [
      { artifact_sha256: '0'.repeat(64) }, { result: 'failed' }, { label: 'current' }, { family: 'chromium' },
      { product: current.product }, { minimum_chrome_version: '133' }, { major: 146 }, { major: 138, product: 'Edg/138' },
      { source_revision: 'b'.repeat(40) }, { extension_id: 'b'.repeat(32) }, { extension_id: report.extension_id },
      { permission_prompt: 'native' }, { installation: 'store' },
      { scenarios: edge.scenarios.slice(1) }, { scenarios: [...edge.scenarios, 'enable_preview'] },
    ]) {
      await assert.rejects(record({ ...browsers, edge: { ...edge, ...change } }));
    }
    assert.deepEqual(JSON.parse(await readFile(first.review, 'utf8')).browser_results, {});
    await record(browsers);
    const recorded = JSON.parse(await readFile(first.review, 'utf8'));
    assert.equal(recorded.source_revision, sourceRevision);
    assert.deepEqual(recorded.browser_results, browsers);
    assert.ok(first.bytes.equals(await readFile(first.archive)));
  });
});

test('public packaging rejects a missing desktop download with otherwise valid candidate inputs', async () => {
  await withScratchDirectory(async ({ directory }) => {
    const input = path.join(directory, 'missing.json');
    await writeFile(input, JSON.stringify({ schema: 'ofca-customer-release/v1', desktop_app_download_url: '' }));
    const result = await runBuild(['--package', '--desktop-download-config=' + input, `--outdir=${directory}/public`,
      `--legal-release-bindings=${SYNTHETIC_BINDINGS}`, `--privacy-policy-url=${PRIVACY_POLICY_URL}`]);
    assert.notEqual(result.code, 0);
    assert.match(result.output, /desktop_app_download_url_required/);
  });
});

test('public packaging binds the UI and review report to the selected desktop download', async () => {
  await withScratchDirectory(async ({ directory }) => {
    const input = path.join(directory, 'download.json');
    const out = path.join(directory, 'public');
    const select = desktop_app_download_url => writeFile(input,
      JSON.stringify({ schema: 'ofca-customer-release/v1', desktop_app_download_url }));
    const build = (...args) => runBuild([`--desktop-download-config=${input}`, `--outdir=${out}`,
      `--legal-release-bindings=${SYNTHETIC_BINDINGS}`, `--privacy-policy-url=${PRIVACY_POLICY_URL}`, ...args]);
    await select('http://downloads.example.test/setup');
    assert.match((await build('--package')).output, /invalid_desktop_app_download_url/);
    const url = 'https://downloads.example.test/setup';
    await select(url);
    const result = await build('--package', '--review-report');
    assert.equal(result.code, 0, result.output);
    const report = JSON.parse(await readFile(path.join(out, 'technical-review.json'), 'utf8'));
    assert.equal(report.qualification_only, false);
    assert.deepEqual(report.network.filter(item => item.purpose === 'User-opened desktop download'),
      [{ destination: url, purpose: 'User-opened desktop download' }]);
    const file = path.join(out, (await readdir(out)).find(name => name.endsWith('.zip')));
    const entries = unzipSync(await readFile(file));
    assert.ok(new TextDecoder().decode(entries['setup.js']).includes(url));
    assert.ok(!new TextDecoder().decode(entries['background.js']).includes(url));
    const audit = (archive = file) => build('--audit-package', '--artifact=' + archive);
    assert.equal((await audit()).code, 0);
    const modified = path.join(directory, 'other-ui.zip');
    const metadata = JSON.parse(Buffer.from(entries['build-meta.json']));
    const changeSetup = async source => {
      entries['setup.js'] = Buffer.from(source);
      metadata.outputs['setup.js'] = 'sha256:' + fileDigest(entries['setup.js']);
      entries['build-meta.json'] = Buffer.from(JSON.stringify(metadata));
      await writeFile(modified, zipSync(entries));
      return audit(modified);
    };
    const setup = new TextDecoder().decode(entries['setup.js']);
    assert.equal((await changeSetup('// Another UI revision\n' + setup)).code, 0);
    const changed = await changeSetup(setup.replace(url, url + '/other'));
    assert.notEqual(changed.code, 0);
    assert.match(changed.output, /setup\.js desktop download differs/);
    await select(url + '/other');
    const mismatch = await audit();
    assert.notEqual(mismatch.code, 0);
    assert.match(mismatch.output, /desktop download differs from the release configuration/);
  });
});

test('support archive audit binds independently supplied channels including an empty input', async () => {
  await withScratchDirectory(async ({ directory }) => {
    const release = { schema: 'ofca-customer-release/v2', setup_transfer_receiver_url: '',
      hosted_api_origin: 'https://api.example.com', authentication_providers: ['default'] };
    const out = path.join(directory, 'artifact');
    const selected = path.join(directory, 'selected.json');
    const swapped = path.join(directory, 'swapped.json');
    const empty = path.join(directory, 'empty.json');
    const originalChannels = { telegram: 'https://chat.example.com/help', tiktok: 'https://127.0.0.1/' };
    const swapChannels = { whatsapp: 'https://msg.example.com/help' };
    await writeFile(selected, JSON.stringify({ ...release, support_channels: originalChannels }));
    await writeFile(swapped, JSON.stringify({ ...release, support_channels: swapChannels }));
    await writeFile(empty, JSON.stringify(release));
    const invoke = (input, ...args) => run(process.execPath, [BUILD_SCRIPT, `--outdir=${out}`,
      `--customer-release-config=${input}`, `--legal-release-bindings=${SYNTHETIC_BINDINGS}`, ...args],
    { cwd: EXTENSION_ROOT });
    await invoke(selected, '--package', '--qualification', `--privacy-policy-url=${PRIVACY_POLICY_URL}`);
    const archive = path.join(out, (await readdir(out)).find(name => name.endsWith('.zip')));
    const audit = (input, file = archive) => invoke(input, '--audit-package', `--artifact=${file}`);
    assert.match((await audit(selected)).stdout, /Chrome archive audit passed/);
    const entries = unzipSync(await readFile(archive));
    const manifest = JSON.parse(Buffer.from(entries['manifest.json']));
    const build = JSON.parse(Buffer.from(entries['build-meta.json']));
    const keyed = Buffer.from(JSON.stringify({ ...manifest, key: build.development_key }));
    const changed = { ...build, outputs: { ...build.outputs, 'manifest.json': 'sha256:' + fileDigest(keyed) } };
    const disallowed = path.join(directory, 'keyed.zip');
    await writeFile(disallowed, zipSync({ ...entries, 'manifest.json': keyed,
      'build-meta.json': Buffer.from(JSON.stringify(changed)) }));
    await assert.rejects(audit(selected, disallowed), /store manifest must omit key/);
    const wrongKey = { ...build, development_key: Buffer.from('different key').toString('base64') };
    await writeFile(disallowed, zipSync({ ...entries, 'build-meta.json': Buffer.from(JSON.stringify(wrongKey)) }));
    await assert.rejects(audit(selected, disallowed), /development key differs/);
    const config = JSON.parse(Buffer.from(entries['extension-config.json']));
    assert.deepEqual(config.support_channels, { telegram: originalChannels.telegram });
    await assert.rejects(audit(empty), /support projection differs/);
    await assert.rejects(invoke(empty, '--audit'), /support projection differs/);
    assert.match((await invoke(selected, '--audit')).stdout, /artifact audit passed/);

    const metadata = JSON.parse(Buffer.from(entries['build-meta.json']));
    for (const [channels, matching] of [[swapChannels, swapped], [null, empty]]) {
      const replacement = { ...config };
      if (channels) replacement.support_channels = channels;
      else delete replacement.support_channels;
      const bytes = Buffer.from(JSON.stringify(replacement));
      metadata.outputs['extension-config.json'] = 'sha256:' + fileDigest(bytes);
      entries['extension-config.json'] = bytes;
      entries['build-meta.json'] = Buffer.from(JSON.stringify(metadata));
      const modified = path.join(directory, 'modified.zip');
      await writeFile(modified, zipSync(entries));
      await assert.rejects(audit(selected, modified), /support projection differs/);
      assert.match((await audit(matching, modified)).stdout, /Chrome archive audit passed/);
    }
  });
});

test('release bindings reuse the runtime instrument validator', async () => {
  const bindings = await readSyntheticBindings();
  const validated = validateLegalReleaseBindingsDocument(bindings);
  assert.deepEqual(
    Object.keys(validated.instruments).sort(),
    ['extension_privacy_notice', 'privacy_policy', 'risk_disclosure', 'terms_of_service'],
  );

  const missingInstrument = await readSyntheticBindings();
  delete missingInstrument.instruments.risk_disclosure;
  assert.throws(() => validateLegalReleaseBindingsDocument(missingInstrument));

  const missingRenderedHash = await readSyntheticBindings();
  delete missingRenderedHash.instruments.terms_of_service.rendered_sha256;
  assert.throws(() => validateLegalReleaseBindingsDocument(missingRenderedHash));

  const unresolvableOrigin = await readSyntheticBindings();
  unresolvableOrigin.public_origin = 'https://legal.invalid';
  assert.throws(() => validateLegalReleaseBindingsDocument(unresolvableOrigin));
});

test('a production package is refused without Legal release bindings', async () => {
  await withScratchDirectory(async ({ signingRule }) => {
    const result = await runBuild([
      '--package', '--qualification',
      `--privacy-policy-url=${PRIVACY_POLICY_URL}`,
    ]);
    assert.notEqual(result.code, 0, result.output);
    assert.match(result.output, /ADR 0022/);
    assert.match(result.output, /production package must not be created without valid Legal/);
    assert.match(result.output, /--legal-release-bindings=<path>/);
    for (const instrument of [
      'terms_of_service',
      'privacy_policy',
      'extension_privacy_notice',
      'risk_disclosure',
    ]) {
      assert.match(result.output, new RegExp(instrument));
    }
  });
});

test('a production package is refused when Legal release bindings are invalid', async () => {
  await withScratchDirectory(async ({ directory, signingRule }) => {
    const bindings = await readSyntheticBindings();
    delete bindings.instruments.risk_disclosure;
    const bindingsPath = path.join(directory, 'incomplete-bindings.json');
    await writeFile(bindingsPath, JSON.stringify(bindings), 'utf8');

    const result = await runBuild([
      '--package', '--qualification',
      `--privacy-policy-url=${PRIVACY_POLICY_URL}`,
      `--legal-release-bindings=${bindingsPath}`,
    ]);
    assert.notEqual(result.code, 0, result.output);
    assert.match(result.output, /ADR 0022/);
    assert.match(result.output, /are invalid/);
    assert.match(result.output, /legal instruments contains unexpected or missing fields/);
  });
});

test('a production package is created with valid Legal release bindings', async () => {
  await withScratchDirectory(async ({ signingRule }) => {
    const result = await runBuild([
      '--package', '--qualification',
      `--privacy-policy-url=${PRIVACY_POLICY_URL}`,
      `--legal-release-bindings=${SYNTHETIC_BINDINGS}`,
    ]);
    assert.equal(result.code, 0, result.output);
    assert.match(result.output, /Chrome package created/);
  });
});

async function readBuiltBackground() {
  return readFile(path.join(EXTENSION_ROOT, 'dist', 'background.js'), 'utf8');
}

test('a packaged build binds the runtime to the verified instruments', async () => {
  await withScratchDirectory(async ({ signingRule }) => {
    const result = await runBuild([
      '--package', '--qualification',
      `--privacy-policy-url=${PRIVACY_POLICY_URL}`,
      `--legal-release-bindings=${SYNTHETIC_BINDINGS}`,
    ]);
    assert.equal(result.code, 0, result.output);

    const source = await readBuiltBackground();
    const bindings = await readSyntheticBindings();
    assert.doesNotMatch(
      source,
      /__OFCA_TEST_LEGAL_RELEASE_BINDINGS__/,
      'the packaged background must not read the unbound test seam',
    );
    auditLegalBindingLiterals(source, {
      canonical: canonicalLegalBindingsJson(bindings),
      digest: fileDigest(await readFile(SYNTHETIC_BINDINGS)),
    });
  });
});

test('a development build leaves the runtime unbound', async () => {
  await withScratchDirectory(async () => {
    const result = await runBuild([]);
    assert.equal(result.code, 0, result.output);

    const source = await readBuiltBackground();
    const bindings = await readSyntheticBindings();
    assert.match(
      source,
      /__OFCA_TEST_LEGAL_RELEASE_BINDINGS__/,
      'an unbound build must compile the fail-closed module verbatim',
    );
    assert.ok(!source.includes(bindings.legal_repository_revision));
  });
});

test('the recorded digest is the digest of the bindings file as fetched', async () => {
  await withScratchDirectory(async ({ signingRule }) => {
    const result = await runBuild([
      '--package', '--qualification',
      `--privacy-policy-url=${PRIVACY_POLICY_URL}`,
      `--legal-release-bindings=${SYNTHETIC_BINDINGS}`,
    ]);
    assert.equal(result.code, 0, result.output);

    const metadata = await readBuildMetadata();
    assert.deepEqual(
      Object.keys(metadata.legal_bindings).sort(),
      ['legal_bindings_digest', 'schema', 'source_revision'],
    );
    assert.equal(
      metadata.legal_bindings.legal_bindings_digest,
      fileDigest(await readFile(SYNTHETIC_BINDINGS)),
    );

    const bindings = await readSyntheticBindings();
    const recorded = JSON.stringify(metadata);
    const carried = [];
    for (const [name, instrument] of Object.entries(bindings.instruments)) {
      for (const field of ['version', 'rendered_sha256', 'public_url', 'locale']) {
        if (recorded.includes(JSON.stringify(instrument[field]))) carried.push(`${name}.${field}`);
      }
    }
    if (recorded.includes(JSON.stringify(bindings.public_origin))) carried.push('public_origin');
    assert.deepEqual(carried, [], 'the artifact must record no instrument value');
  });
});

/** Rebuild a value with every object's members in the opposite order. */
function withReversedMembers(value) {
  if (Array.isArray(value)) return value.map(withReversedMembers);
  if (value === null || typeof value !== 'object') return value;
  return Object.fromEntries(
    Object.entries(value)
      .reverse()
      .map(([name, member]) => [name, withReversedMembers(member)]),
  );
}

test('the canonical serializer matches the Legal contract vector', async () => {
  const vector = await readFile(CONTRACT_VECTOR);
  const document = JSON.parse(vector.toString('utf8'));
  const drift = 'the Legal release bindings canonicalizer has drifted from the Legal contract';
  assert.equal(vector.length, CONTRACT_VECTOR_BYTE_LENGTH, drift);
  // Serializing the document and its member-reversed twin must both land on the
  // published bytes, so the vector pins the sorting rule and not just the text.
  for (const candidate of [document, withReversedMembers(document)]) {
    const canonical = Buffer.from(canonicalLegalBindingsJson(candidate), 'utf8');
    assert.equal(canonical.length, CONTRACT_VECTOR_BYTE_LENGTH, drift);
    assert.equal(Buffer.compare(vector, canonical), 0, drift);
    assert.equal(fileDigest(canonical), CONTRACT_VECTOR_DIGEST, drift);
  }
});

test('the canonical serializer sorts members and keeps array order', () => {
  assert.equal(
    canonicalLegalBindingsJson({ b: 1, a: [3, 1, 2], A: null, 'å': true }),
    '{"A":null,"a":[3,1,2],"b":1,"\\u00e5":true}',
  );
  assert.throws(() => canonicalLegalBindingsJson({ value: Number.POSITIVE_INFINITY }));
});

test('a production package is refused when the bindings members are reordered', async () => {
  await withScratchDirectory(async ({ directory, signingRule }) => {
    // The same bindings validate to the same object either way, so only the
    // stored bytes distinguish them, and only the canonical order is stored.
    const bindings = await readSyntheticBindings();
    const reordered = JSON.stringify({
      instruments: bindings.instruments,
      public_origin: bindings.public_origin,
      activation_schema: bindings.activation_schema,
      legal_repository_revision: bindings.legal_repository_revision,
      schema: bindings.schema,
    });
    const reorderedPath = path.join(directory, 'reordered-bindings.json');
    await writeFile(reorderedPath, reordered, 'utf8');

    const result = await runBuild([
      '--package', '--qualification',
      `--privacy-policy-url=${PRIVACY_POLICY_URL}`,
      `--legal-release-bindings=${reorderedPath}`,
    ]);
    assert.notEqual(result.code, 0, result.output);
    assert.match(result.output, /are not canonical JSON/);
  });
});

test('a production package is refused when the bindings file is pretty-printed', async () => {
  await withScratchDirectory(async ({ directory, signingRule }) => {
    const bindingsPath = path.join(directory, 'pretty-bindings.json');
    await writeFile(bindingsPath, authoredOrderJson(await readSyntheticBindings()), 'utf8');

    const result = await runBuild([
      '--package', '--qualification',
      `--privacy-policy-url=${PRIVACY_POLICY_URL}`,
      `--legal-release-bindings=${bindingsPath}`,
    ]);
    assert.notEqual(result.code, 0, result.output);
    assert.match(result.output, /are not canonical JSON/);
  });
});

test('an archive that fails its own audit is not left behind', async () => {
  // The CLI rejects unbound release builds before they reach the writer.
  // Exercise the writer independently on a legitimate unbound development build.
  await withScratchDirectory(async ({ directory }) => {
    const config = path.join(directory, 'development.json');
    const release = JSON.parse(await readFile(customerRelease, 'utf8'));
    await writeFile(config, JSON.stringify({ ...release, hosted_api_origin: '', setup_transfer_receiver_url: '' }));
    const result = await runBuild([`--privacy-policy-url=${PRIVACY_POLICY_URL}`], config);
    assert.equal(result.code, 0, result.output);
    await clearPackagedArchives();
    const metadata = await readBuildMetadata();
    await assert.rejects(packageChromeArtifact(metadata, null, null, {}), /The artifact records none/);
    assert.deepEqual(await packagedArchives(), [], 'a refused package left an archive behind');
  });
});

test('a development build stays permitted without Legal release bindings', async () => {
  const result = await runBuild([]);
  assert.equal(result.code, 0, result.output);
  assert.match(result.output, /Deterministic extension build and audit passed/);
});
