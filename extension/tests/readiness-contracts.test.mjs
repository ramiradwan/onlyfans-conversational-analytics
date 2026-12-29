import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { zipSync } from 'fflate';
import { legalBindingsModuleSource } from '../build.mjs';
import { auditLegalBindingLiterals, extractStringConstant } from '../qualification/legal-binding-literals.mjs';
import { readArchiveEntries } from '../qualification/archive-entries.mjs';
import { browserIdentity } from '../qualification/browser-smoke.mjs';
import { RELEASE_SCENARIOS, validateAcceptanceEvidence } from '../qualification/acceptance-evidence.mjs';

const manifest = JSON.parse(await readFile(new URL('../manifest.json', import.meta.url), 'utf8'));
const packageDocument = JSON.parse(await readFile(new URL('../package.json', import.meta.url), 'utf8'));

test('release manifest and package agree on the desktop sign-in compatibility floor and version', () => {
  assert.equal(manifest.minimum_chrome_version, '138');
  assert.equal(manifest.version, packageDocument.version);
  assert.deepEqual(manifest.optional_host_permissions, [
    'https://onlyfans.com/*',
  ]);
});

test('Legal literal audit rejects changed bytes, duplicate declarations and executable expressions', () => {
  const canonical = '{"disclosure":"reviewed"}';
  const digest = createHash('sha256').update(canonical).digest('hex');
  const expected = { canonical, digest };
  const source = legalBindingsModuleSource(expected);
  auditLegalBindingLiterals(source, expected);
  assert.throws(() => auditLegalBindingLiterals(source.replace(digest, 'a'.repeat(64)), expected));
  assert.throws(() => auditLegalBindingLiterals(source, { ...expected, canonical: '{}' }));
  assert.throws(() => auditLegalBindingLiterals(`${source}\nconst LEGAL_RELEASE_BINDINGS_B64 = "";`, expected));
  assert.throws(() => extractStringConstant('const LEGAL_RELEASE_BINDINGS_B64 = (() => "danger")();', 'LEGAL_RELEASE_BINDINGS_B64'));
});

test('release extraction rejects traversal, Windows drive and stream paths, and unexpected entries', () => {
  const bytes = new TextEncoder().encode('example');
  for (const name of ['../escape', '/absolute', 'C:/escape', 'safe:stream', 'a/../escape', 'a\\escape']) {
    assert.throws(() => readArchiveEntries(zipSync({ [name]: bytes })), name);
  }
  assert.throws(() => readArchiveEntries(zipSync({ 'unexpected.js': bytes }), ['manifest.json']));
  assert.throws(() => readArchiveEntries(zipSync({ 'manifest.json': bytes }), ['manifest.json', 'setup.js']));
  // fflate's plain-object return must not hide entries through __proto__ assignment.
  const hidden = Buffer.from(zipSync({ '__prot0__': bytes, 'manifest.json': bytes }, { level: 0 }));
  let offset = 0;
  while ((offset = hidden.indexOf('__prot0__', offset)) !== -1) {
    hidden.write('__proto__', offset);
    offset += 9;
  }
  assert.throws(() => readArchiveEntries(hidden), /decoder omitted an entry/);
});

test('the Edge major comes from Edg, even when CDP reports a different Chromium version', () => {
  const product = 'HeadlessChrome/145.0.0.0';
  assert.deepEqual(browserIdentity({ product, userAgent: 'Chrome/145.0.0.0 Safari/537.36 Edg/146.0.1.2' }),
    { family: 'edge', major: 146, product: 'Edg/146.0.1.2' });
  assert.deepEqual(browserIdentity({ product, userAgent: 'Chrome/145.0.0.0 Safari/537.36' }),
    { family: 'chromium', major: 145, product });
  assert.throws(() => browserIdentity({ product: 'Unknown/145.0' }));
});

test('workspace smoke evidence cannot promote a release without exact-ZIP production acceptance', () => {
  const chrome = 'a'.repeat(32), edge = 'b'.repeat(32);
  const expected = { artifactDigest: 'a'.repeat(64), sourceRevision: 'b'.repeat(40), currentMajor: 145,
    edgeMajor: 145, storeExtensions: { [chrome]: 'chrome', [edge]: 'edge' } };
  const valid = {
    schema: 'ofca-extension-release-acceptance/v3', artifact_sha256: expected.artifactDigest,
    source_revision: expected.sourceRevision, companion_transport: 'ws://127.0.0.1:17871/ws/agent',
    cryptographic_session: 'Noise_KK_25519_ChaChaPoly_SHA256', pairing: 'verified_grants_and_comparison',
    ambient_credentials: 'absent', authentication: 'verified', permission_prompt: 'native',
    bypasses_used: false, companion_version: 'test-version', tester: 'test reviewer', performed_at: '2026-09-11T00:00:00Z',
    browsers: [['chrome', 138, chrome], ['chrome', 145, chrome], ['edge', 145, edge]].map(
      ([family, major, extension_id]) => ({ family, major, extension_id, installation: 'store',
        scenarios: RELEASE_SCENARIOS.map(id => ({ id, result: 'passed', evidence: `local-report:${family}:${major}:${id}` })) })),
  };
  validateAcceptanceEvidence(valid, expected);
  const liveScenario = 'scoped_live_history_deduplication_and_reconstruction';
  assert.ok(RELEASE_SCENARIOS.includes(liveScenario), 'release acceptance must require scoped live history');
  for (const browserIndex of [0, 1, 2]) {
    const withoutLiveHistory = structuredClone(valid);
    withoutLiveHistory.browsers[browserIndex].scenarios = withoutLiveHistory.browsers[browserIndex].scenarios
      .filter(({ id }) => id !== liveScenario);
    assert.throws(() => validateAcceptanceEvidence(withoutLiveHistory, expected), new RegExp(liveScenario));
    const withoutLiveRecord = structuredClone(valid);
    withoutLiveRecord.browsers[browserIndex].scenarios.find(({ id }) => id === liveScenario).evidence = '';
    assert.throws(() => validateAcceptanceEvidence(withoutLiveRecord, expected), new RegExp(liveScenario));
  }
  assert.throws(() => validateAcceptanceEvidence({ ...valid, artifact_sha256: 'c'.repeat(64) }, expected));
  assert.throws(() => validateAcceptanceEvidence({ ...valid, bypasses_used: true }, expected));
  assert.throws(() => validateAcceptanceEvidence({ ...valid, pairing: 'first_listener' }, expected));
  assert.throws(() => validateAcceptanceEvidence({ ...valid, ambient_credentials: 'present' }, expected));
  assert.throws(() => validateAcceptanceEvidence({ ...valid, cryptographic_session: 'plaintext' }, expected));
  assert.throws(() => validateAcceptanceEvidence({ ...valid, browsers: [...valid.browsers, valid.browsers[0]] }, expected));
  assert.throws(() => validateAcceptanceEvidence(valid, { ...expected, currentMajor: 138 }));
  assert.throws(() => validateAcceptanceEvidence(valid, { ...expected, edgeMajor: 146 }));
  assert.throws(() => validateAcceptanceEvidence({ ...valid, source_revision: 'c'.repeat(40) }, expected));
  assert.throws(() => validateAcceptanceEvidence({ ...valid, permission_prompt: 'synthetic' }, expected));
  assert.throws(() => validateAcceptanceEvidence({ ...valid, schema: 'ofca-extension-release-acceptance/v2' }, expected));
  assert.throws(() => validateAcceptanceEvidence({ ...valid, browsers: valid.browsers.slice(0, 2) }, expected));

  const [minimum, current, installedEdge] = valid.browsers;
  assert.throws(() => validateAcceptanceEvidence({ ...valid, browsers: [{ ...minimum, major: 137 }, current, installedEdge] }, expected));
  const [first, ...others] = installedEdge.scenarios;
  for (const change of [
    { family: 'chrome' }, { extension_id: chrome }, { extension_id: 'c'.repeat(32) }, { installation: 'unpacked' },
    { permission_prompt: 'synthetic' }, { artifact_sha256: 'c'.repeat(64) }, { source_revision: 'c'.repeat(40) },
    { scenarios: [others[0], ...others] }, { scenarios: [first, first, ...others] },
    { scenarios: [{ ...first, result: 'failed' }, ...others] },
    { scenarios: [...installedEdge.scenarios, { ...first, id: 'extra' }] },
  ]) {
    const browsers = [minimum, current, { ...installedEdge, ...change }];
    assert.throws(() => validateAcceptanceEvidence({ ...valid, browsers }, expected));
  }
  const browsers = [{ ...installedEdge, major: 146 }, current, minimum];
  validateAcceptanceEvidence({ ...valid, browsers }, { ...expected, edgeMajor: 146 });
});
