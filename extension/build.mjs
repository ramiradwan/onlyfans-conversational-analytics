import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import {
  copyFile,
  mkdir,
  readFile,
  rm,
  stat,
  writeFile,
} from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { isDeepStrictEqual } from 'node:util';

import { build } from 'esbuild';
import { zipSync } from 'fflate';
import { validatePackagedSigningRule } from 'local-authenticated-read-connector/browser-signing';
import { auditActivationDisclosures, auditLegalBindingLiterals } from './qualification/legal-binding-literals.mjs';
import { readArchiveEntries } from './qualification/archive-entries.mjs';
import { signingPublicationTrust, SIGNING_PUBLICATION_TRUST_SHA256, SIGNING_PUBLICATION_TRUST_B64 } from './runtime/signing-publication-trust.mts';
import { SIGNER_RELEASE, signerReleaseFiles, auditInstalledSigner, auditSignerMetadata } from './qualification/signer-release.mjs';
import { auditPackagedSnow, SNOW_WASM_FILE } from './qualification/companion-snow-release.mjs';
import { customerReleaseConfig, requireCustomerRelease, validateCustomerReleaseConfig } from './runtime/customer-release-config.mts';
import { deriveExtensionId } from './qualification/extension-id.mjs';
import { writeTechnicalReview } from './qualification/technical-review.mjs';
import { projectSupportChannels } from './ui/support-channels.mts';

import { canonicalLegalBindingsJson } from '../tools/legal-release-bindings/canonical-json.mjs';
import {
  EDITION_BINDINGS_SCHEMA,
  LEGAL_INSTRUMENT_BINDINGS_SCHEMA,
  LEGAL_INSTRUMENT_NAMES,
  validateLegalInstrumentBindings,
} from './runtime/legal-instruments.mts';

const ROOT = path.dirname(fileURLToPath(import.meta.url));
const DIST = path.resolve(argumentValue('--outdir') ?? path.join(ROOT, 'dist'));
const SOURCE_MANIFEST = JSON.parse(await readFile(path.join(ROOT, 'manifest.json'), 'utf8'));
assert.equal(SOURCE_MANIFEST.minimum_chrome_version, '138');
const CHROME_TARGET = `chrome${SOURCE_MANIFEST.minimum_chrome_version}`;
const SIGNER_PACKAGE = SIGNER_RELEASE.package;
const SIGNER_VERSION = SIGNER_RELEASE.version;
const SIGNER_SPEC = `file:vendor/${SIGNER_RELEASE.archive}`;
const SIGNER_TARBALL = path.join(ROOT, 'vendor', SIGNER_RELEASE.archive);
const SIGNER_ROOT = path.join(ROOT, 'node_modules', SIGNER_PACKAGE);
let verifiedSignerFiles = null;
let verifiedSnow = null;
const SIGNER_ENTRY = fileURLToPath(import.meta.resolve(`${SIGNER_PACKAGE}/browser-signing`));
const OBSERVATIONS_ENTRY = fileURLToPath(import.meta.resolve(`${SIGNER_PACKAGE}/observations`));
const SIGNING_RULE_FILE = 'packaged-signing-rule.json';
const PUBLICATION_TRUST_FILE = 'signing-publication-trust.json';
const PARAMETER_RELEASE_FILE = 'signing-parameter-release.json';
const COMPANION_TRUST_FILE = 'companion-grant-trust.json';
const COMPANION_TRUST_SOURCE = path.join(ROOT, '../contracts/production/grant-profile-v1/trust-set.json');
const BUILD_METADATA_FILE = 'build-meta.json';
const BUILD_METADATA_SCHEMA = 'ofca-extension-build/v4';
const EXPECTED_EXTENSION_ID = 'mldllkjpnnjhdccpofhebhlhigpefcba';
const READ_ONLY_CAPABILITIES = Object.freeze([
  'capture.chats',
  'capture.messages',
  'capture.presence',
  'history.sync',
]);
const EXPECTED_PERMISSIONS = Object.freeze([
  'alarms',
  'scripting',
  'storage',
  'unlimitedStorage',
]);
const EXPECTED_OPTIONAL_PERMISSIONS = Object.freeze(['webRequest']);
const EXPECTED_OPTIONAL_HOST_PERMISSIONS = Object.freeze([
  'https://onlyfans.com/*',
]);
// The hosted origin is only the sign-in popup's navigation target. No manifest
// value names it: no host access, no external messaging and no connect-src.
let workspaceHostedOrigin = null;
const downloadPath = argumentValue('--desktop-download-config');
if (process.argv.includes('--desktop-download-config') && !downloadPath) throw Error('Missing desktop download file');
export const desktopDownload = downloadPath === null
  ? customerReleaseConfig
  : validateCustomerReleaseConfig(await readJson(path.resolve(downloadPath)));
const EXPECTED_HOST_PERMISSIONS = Object.freeze(['http://bridge.localhost/*']);
const EXPECTED_EXTERNAL_MATCHES = Object.freeze(['http://bridge.localhost:17871/*']);
const EXPECTED_EXTENSION_CSP = "script-src 'self' 'wasm-unsafe-eval'; object-src 'self'; connect-src 'self' ws://127.0.0.1:17871; frame-ancestors 'none';";
const FORBIDDEN_PERMISSIONS = Object.freeze([
  'cookies',
  'debugger',
  'identity.email',
  'nativeMessaging',
  'offscreen',
  'tabs',
  'webRequestBlocking',
]);
// Browser-visible names stay fixed when their source files move to TypeScript.
export const BROWSER_ENTRIES = Object.freeze({
  'background.js': 'background-read-only.mts',
  'content.js': 'content.mts',
  'page-hook.js': 'page-hook.mts',
  'page-hook-mode-identity.js': 'page-hook-mode-identity.mts',
  'page-hook-mode-preview.js': 'page-hook-mode-preview.mts',
  'page-hook-mode-full.js': 'page-hook-mode-full.mts',
  'setup.js': 'setup.mts',
  'options.js': 'options.mts',
});
const SCRIPT_FILES = Object.freeze(Object.keys(BROWSER_ENTRIES));
const NOTICE_FILE = 'THIRD_PARTY_NOTICES.txt';
const ICON_FILES = Object.freeze(['icons/icon48.png', 'icons/icon128.png']);
const STATIC_UI_FILES = Object.freeze(['popup.css', 'setup.html', 'setup.css', 'options.html', 'signing-helper.html', 'sign-in-waiting.html']);
const UI_FILES = Object.freeze([...STATIC_UI_FILES, 'extension-config.json']);
const TEXT_ENCODER = new TextEncoder();
const TEXT_DECODER = new TextDecoder();
// fflate serializes local date fields into DOS time, with 1980 as the first legal year.
const ZIP_TIMESTAMP = new Date(1980, 0, 1, 0, 0, 0);

function sha256Hex(value) {
  return createHash('sha256').update(value).digest('hex');
}

function sha256(value) {
  return `sha256:${sha256Hex(value)}`;
}

function sha512Integrity(value) {
  return `sha512-${createHash('sha512').update(value).digest('base64')}`;
}

function stableJson(value) {
  return `${JSON.stringify(value, null, 2)}\n`;
}

/**
 * Canonical serialization for a Legal instrument bindings document, shared
 * with the release gate that verifies a fetched document before packaging.
 */
export { canonicalLegalBindingsJson, deriveExtensionId, projectSupportChannels };

function outputBytes(result, filename) {
  const suffix = `/${filename}`;
  const output = result.outputFiles.find((candidate) => (
    candidate.path.replaceAll('\\', '/').endsWith(suffix)
  ));
  if (!output) throw new Error(`esbuild did not produce ${filename}`);
  return output.contents;
}

function argumentValue(name) {
  const prefix = `${name}=`;
  const inline = process.argv.find((argument) => argument.startsWith(prefix));
  if (inline !== undefined) return inline.slice(prefix.length);
  const index = process.argv.indexOf(name);
  return index === -1 ? null : process.argv[index + 1] ?? null;
}

async function readJson(filename) {
  return JSON.parse(await readFile(filename, 'utf8'));
}

export function validateExtensionConfig(document, { requirePrivacyPolicy = false } = {}) {
  const { support_channels, ...config } = document;
  assert.deepEqual(
    Object.keys(config).sort(),
    ['dashboard_url', 'history_settings_url', 'privacy_policy_url', 'schema'],
    'extension configuration contains unexpected fields',
  );
  assert.equal(document.schema, 'ofca-extension-config/v1');
  assert.equal(document.dashboard_url, 'http://bridge.localhost:17871/');
  assert.equal(document.history_settings_url, 'http://bridge.localhost:17871/settings');
  assert.equal(typeof document.privacy_policy_url, 'string');
  const channels = projectSupportChannels(support_channels);
  assert.ok(!Object.hasOwn(document, 'support_channels') || isDeepStrictEqual(support_channels, channels),
    'extension configuration contains invalid support channels');
  if (Object.keys(channels).length) config.support_channels = channels;
  if (document.privacy_policy_url === '') {
    if (requirePrivacyPolicy) throw new Error('Chrome package requires a privacy policy URL.');
    return Object.freeze(config);
  }
  const privacyUrl = new URL(document.privacy_policy_url);
  assert.equal(privacyUrl.protocol, 'https:', 'privacy policy URL must use HTTPS');
  assert.equal(privacyUrl.username, '', 'privacy policy URL must not contain credentials');
  assert.equal(privacyUrl.password, '', 'privacy policy URL must not contain credentials');
  assert.equal(privacyUrl.hostname.endsWith('.invalid'), false, 'privacy policy URL is invalid');
  return Object.freeze({ ...config, privacy_policy_url: privacyUrl.href });
}

async function loadExtensionConfig({ requirePrivacyPolicy, supportChannels }) {
  const document = await readJson(path.join(ROOT, 'extension-config.json'));
  const privacyPolicyArgument = argumentValue('--privacy-policy-url');
  const effective = privacyPolicyArgument === null
    ? document
    : { ...document, privacy_policy_url: privacyPolicyArgument };
  return validateExtensionConfig({ ...effective, support_channels: supportChannels }, { requirePrivacyPolicy });
}

export function validateSigningRuleDocument(document) {
  return validatePackagedSigningRule(document);
}

async function loadSigningRule() {
  assert.equal(argumentValue('--packaged-signing-rule'), null,
    'Dynamic signing mode rejects raw packaged-rule overrides');
  const publicTrust = await readJson(path.join(ROOT, '../app/security/signing-publication-trust.json'));
  assert.deepEqual(publicTrust, signingPublicationTrust);
  assert.equal(sha256Hex(Buffer.from(canonicalTrustJson(publicTrust))), SIGNING_PUBLICATION_TRUST_SHA256,
    'Production signing trust differs from the reviewed public root');
  const release = await readJson(path.join(ROOT, '../app/core/signing-parameter-release.json'));
  assert.deepEqual(release, { schema: 'ofca-signing-parameter-release/v1', origin: 'https://updates.dipsy.fi',
    base_path: '/signing-parameters/v1/', trust_sha256: SIGNING_PUBLICATION_TRUST_SHA256 });
  return null;
}
function canonicalTrustJson(value) {
  if (Array.isArray(value)) return '[' + value.map(canonicalTrustJson).join(',') + ']';
  if (value && typeof value === 'object') return '{' + Object.keys(value).sort().map(key => JSON.stringify(key) + ':' + canonicalTrustJson(value[key])).join(',') + '}';
  return JSON.stringify(value);
}
const signingParametersMetadata = Object.freeze({ schema: 'ofca-signing-parameter-consumer/v1', mode: 'verified',
  engine: 'onlyfans-sha1-checksum/v1', parameter_schema: 'local-packaged-signing-rule/v1',
  trust_sha256: SIGNING_PUBLICATION_TRUST_SHA256, distribution_origin: 'https://updates.dipsy.fi',
  distribution_base_path: '/signing-parameters/v1/' });

const LEGAL_RELEASE_BINDINGS_ARGUMENT = '--legal-release-bindings';

const LEGAL_RELEASE_BINDINGS_RULE = 'ADR 0022: a production package must not be created '
  + 'without valid Legal release bindings.';

export function validateLegalReleaseBindingsDocument(document) {
  return validateLegalInstrumentBindings(document);
}

/**
 * Resolve the Legal instrument bindings named on the command line.
 *
 * Only a production package requires them; the Extension already fails closed
 * without a binding. A supplied document is validated by the runtime validator
 * in every mode. The return value carries the canonical bytes the digest was
 * taken over, so the bytes the build embeds in the runtime module are the same
 * bytes it verified and recorded.
 */
async function verifyLegalReleaseBindings({ required }) {
  const filename = argumentValue(LEGAL_RELEASE_BINDINGS_ARGUMENT);
  if (filename === null || filename.length === 0) {
    if (required) {
      throw new Error(
        `${LEGAL_RELEASE_BINDINGS_RULE} Supply `
        + `${LEGAL_RELEASE_BINDINGS_ARGUMENT}=<path> naming an `
        + `${LEGAL_INSTRUMENT_BINDINGS_SCHEMA} or ${EDITION_BINDINGS_SCHEMA} document that carries the controlling `
        + 'Legal revision, the activation schema blob, the HTTPS public origin, and the '
        + 'version, rendered SHA-256, public route and locale of '
        + `${LEGAL_INSTRUMENT_NAMES.join(', ')}.`,
      );
    }
    return null;
  }
  const resolved = path.resolve(filename);
  let fetched;
  let document;
  try {
    fetched = await readFile(resolved);
    document = JSON.parse(fetched.toString('utf8'));
  } catch (error) {
    throw new Error(`Legal release bindings are unreadable at ${resolved}: ${error.message}`);
  }
  let bindings;
  try {
    bindings = validateLegalReleaseBindingsDocument(document);
  } catch (error) {
    const prefix = required ? `${LEGAL_RELEASE_BINDINGS_RULE} ` : '';
    throw new Error(
      `${prefix}Legal release bindings at ${resolved} are invalid: ${error.message}`,
    );
  }
  // The recorded digest covers the document as fetched, so a second party
  // recomputes it from the file alone and it does not move when the validator
  // changes. The stored bytes must already be the contract's canonical form,
  // which is what makes the two computations agree.
  const canonical = canonicalLegalBindingsJson(document);
  const canonicalBytes = TEXT_ENCODER.encode(canonical);
  assert.equal(
    Buffer.compare(fetched, Buffer.from(canonicalBytes)),
    0,
    `Legal release bindings at ${resolved} are not canonical JSON`,
  );
  return Object.freeze({
    document: bindings,
    canonical,
    digest: sha256Hex(canonicalBytes),
  });
}

/** Reduce verified bindings to the release state the artifact records. */
function legalBindingsMetadata(legalBindings) {
  if (legalBindings === null) return null;
  return {
    schema: legalBindings.document.schema,
    source_revision: legalBindings.document.legal_repository_revision,
    legal_bindings_digest: legalBindings.digest,
  };
}

export function signerWrapperSource(signingRule) {
  assert.equal(signingRule, null, 'Dynamic signing mode rejects unsigned rules');
  return [
    "import * as signerModule from 'packaged-signer-implementation';",
    "export * from 'packaged-signer-implementation';",
    'export async function createChromeBrowserSigningProvider(options = {}) {',
    "  if (Object.hasOwn(options, 'packagedRule') || !signerModule.isVerifiedSigningParameterSource(options.parameterSource)) {",
    "    throw new TypeError('A worker-owned verified signing parameter source is required.');",
    '  }',
    '  return signerModule.createChromeBrowserSigningProvider({',
    '    ...options,',
    "    captureMode: 'observe-only',",
    '  });',
    '}',
    '',
  ].join('\n');
}

const LEGAL_BINDINGS_MODULE = /(^|[\\/])runtime[\\/]legal-release-bindings\.m?[jt]s$/;

/**
 * Source of the runtime binding module the background service worker imports.
 *
 * ADR 0022 makes the runtime bindings a release input, so a build that supplies
 * a verified document replaces the checked-in module, which returns null and
 * fails activation closed. The embedded text is the canonical document the
 * digest was taken over, so the two compilations of the determinism check agree
 * and the bytes that ship are the bytes that were verified. The activation
 * controller validates the document again on read.
 */
export function legalBindingsModuleSource(legalBindings) {
  return [
    `const LEGAL_RELEASE_BINDINGS_B64 = ${JSON.stringify(Buffer.from(legalBindings.canonical, 'utf8').toString('base64'))};`,
    `export const LEGAL_RELEASE_BINDINGS_SHA256 = ${JSON.stringify(legalBindings.digest)};`,
    'export function legalReleaseBindings() {',
    '  if (!/^[a-f0-9]{64}$/.test(LEGAL_RELEASE_BINDINGS_SHA256)) {',
    "    throw new Error('Invalid Legal release binding digest');",
    '  }',
    '  const bytes = Uint8Array.from(atob(LEGAL_RELEASE_BINDINGS_B64), (character) => character.charCodeAt(0));',
    '  return JSON.parse(new TextDecoder().decode(bytes));',
    '}',
    '',
  ].join('\n');
}

function legalBindingsPlugin(legalBindings) {
  return {
    name: 'legal-release-bindings',
    setup(context) {
      context.onLoad(
        { filter: LEGAL_BINDINGS_MODULE },
        () => ({ contents: legalBindingsModuleSource(legalBindings), loader: 'js' }),
      );
    },
  };
}

function packagedSignerPlugin(signingRule) {
  return {
    name: 'packaged-signer-rule',
    setup(context) {
      context.onLoad(
        { filter: /[\\/]node_modules[\\/]local-authenticated-read-connector[\\/].*\.js$/ },
        async ({ path: filename }) => {
          const relative = path.relative(SIGNER_ROOT, filename).replaceAll('\\', '/');
          const expected = verifiedSignerFiles?.get(relative);
          assert.ok(expected, 'signer compilation requested a file outside the reviewed archive');
          const actual = await readFile(filename);
          assert.equal(Buffer.compare(actual, expected), 0, `signer source changed before compilation: ${relative}`);
          return { contents: expected.toString('utf8'), loader: 'js', resolveDir: path.dirname(filename) };
        },
      );
      context.onResolve(
        { filter: /^local-authenticated-read-connector\/browser-signing$/ },
        () => ({ path: 'packaged-signer-rule', namespace: 'packaged-signer-rule' }),
      );
      context.onResolve(
        { filter: /^packaged-signer-implementation$/, namespace: 'packaged-signer-rule' },
        () => ({ path: SIGNER_ENTRY }),
      );
      context.onLoad(
        { filter: /.*/, namespace: 'packaged-signer-rule' },
        () => ({ contents: signerWrapperSource(signingRule), loader: 'js' }),
      );
    },
  };
}

const EXCLUDED_MODULES = Object.freeze([
  'background',
  'protocol/index', 'protocol/types', 'protocol/validation', 'protocol/authoring-capabilities',
  'transport/agent-command-service', 'transport/agent-config-client', 'transport/agent-runtime',
  'transport/agent-websocket', 'transport/capture-ingestion', 'transport/delivery-capture-ingestion',
  'transport/chrome-adapter', 'transport/chrome-adapter-core', 'transport/read-only-chrome-adapter',
  'transport/config-http-adapter', 'transport/read-only-config-http-adapter', 'transport/secure-local-fetch',
  'transport/durable-outbox', 'transport/history-coordinator', 'transport/indexeddb-ingestion-storage',
  'transport/signer-normalization',
]);
const CONNECTOR_PREFIX = `node_modules/${SIGNER_PACKAGE}/`;
const SIGNER_WRAPPER = 'packaged-signer-rule:packaged-signer-rule';
const SNOW_GLUE = 'vendor/companion-snow/ofca_snow_wasm.js';

// The passive parser shares pure response modules with history. Never allow
// the provider, browser host, or storage into an unprivileged bundle.
const PASSIVE_CONNECTOR_FILES = new Set([
  'src/observations.js', 'src/errors.js',
  ...['operations', 'message-continuation', 'response', 'canonical-page', 'validation-limits',
    'diagnostics', 'history-evidence', 'history-event-kind', 'history-source', 'history-reply',
    'history-observations', 'history-normalization'].map((name) => `src/signing/${name}.js`),
]);

// esbuild reports paths relative to ROOT. Only pinned third-party inputs may supply JavaScript.
export function auditBrowserGraph(output, inputNames) {
  assert.ok(Object.hasOwn(BROWSER_ENTRIES, output), `unknown browser bundle: ${output}`);
  const entry = BROWSER_ENTRIES[output];
  const worker = output === 'background.js';
  const inputs = new Set(inputNames.map(name => name.replaceAll('\\', '/')));
  assert.ok(inputs.has(entry), `${output} omitted its source entry ${entry}`);
  const sources = [];
  const modules = new Set();
  for (const name of inputs) {
    if (name === 'desktop-download.json') {
      assert.ok(output === 'setup.js' || output === 'options.js', 'desktop download input belongs to the UI');
      continue;
    }
    if (name === SIGNER_WRAPPER || name === SNOW_GLUE) {
      assert.ok(worker, `passive bundle ${output} includes worker input: ${name}`);
      continue;
    }
    if (name.startsWith(CONNECTOR_PREFIX)) {
      // The connector plugin checks each JS file against the pinned archive.
      const file = name.slice(CONNECTOR_PREFIX.length);
      assert.match(file, /^src\/(?:[\w-]+\/)*[\w-]+\.js$/u, `unexpected connector path: ${name}`);
      assert.ok(worker || PASSIVE_CONNECTOR_FILES.has(file), `unreviewed passive connector module: ${file}`);
      continue;
    }
    const module = name.replace(/\.mts$/u, '');
    const allowed = name === entry || module === '../shared/browser-tasks/wire'
      || /^(?:capture|contracts|protocol|runtime|transport|ui)\/(?:[\w-]+\/)*[\w-]+$/u.test(module);
    const excluded = worker && module.startsWith('ui/') || EXCLUDED_MODULES.some(id => module === id || module.endsWith(`/${id}`))
      || /(?:^|\/)(?:qa|qualification|test-fixtures|tests|tools|vendor|node_modules)\//u.test(module);
    assert.ok(allowed && module !== name && !excluded, `${output} includes forbidden module: ${name}`);
    assert.ok(!modules.has(module), `${output} includes two sources for ${module}`);
    modules.add(module);
    sources.push(name);
  }
  if (worker) {
    for (const required of ['background-read-only', 'runtime/packaged-snow', 'runtime/desktop-port', 'runtime/browser-surface']) {
      assert.ok(modules.has(required), `background omitted ${required}`);
    }
    for (const required of [SNOW_GLUE, SIGNER_WRAPPER, `${CONNECTOR_PREFIX}src/signing/index.js`]) {
      assert.ok(inputs.has(required), `background omitted ${required}`);
    }
  }
  if (output === 'page-hook.js') {
    assert.ok(inputs.has(`${CONNECTOR_PREFIX}src/observations.js`), 'page hook omitted the observations parser');
  }
  return Object.freeze(sources.sort());
}

async function compileOnce(signingRule, legalBindings) {
  // An unbound build compiles the checked-in module verbatim, so the path that
  // fails activation closed is the one development actually exercises.
  const plugins = legalBindings === null
    ? [packagedSignerPlugin(signingRule)]
    : [packagedSignerPlugin(signingRule), legalBindingsPlugin(legalBindings)];
  plugins.push({ name: 'release-configuration', setup(context) {
    context.onLoad({ filter: /[\\/]desktop-download\.json$/ }, () => ({
      contents: JSON.stringify(desktopDownload, null, 2), loader: 'json',
    }));
    context.onLoad({ filter: /[\\/]runtime[\\/]onboarding-release-config\.m?[jt]s$/ }, () => ({
      contents: `export const onboardingHostedOrigin = ${JSON.stringify(workspaceHostedOrigin)};`, loader: 'js',
    }));
  } });
  const common = {
    absWorkingDir: ROOT,
    bundle: true,
    charset: 'utf8',
    legalComments: 'none',
    logLevel: 'silent',
    metafile: true,
    minify: false,
    platform: 'browser',
    plugins,
    sourcemap: false,
    target: [CHROME_TARGET],
    treeShaking: true,
    write: false,
  };
  return new Map(await Promise.all(Object.entries(BROWSER_ENTRIES).map(async ([output, source]) => {
    const bundle = await build({
      ...common,
      entryPoints: [source],
      format: output === 'background.js' ? 'esm' : 'iife',
      outfile: path.join(DIST, output),
    });
    const sources = auditBrowserGraph(output, Object.keys(bundle.metafile.inputs));
    return [output, { sources, inputs: Object.keys(bundle.metafile.inputs).map(name => name.replaceAll('\\', '/')).sort(),
      bytes: outputBytes(bundle, output) }];
  })));
}

function verifyIdenticalBuilds(first, second) {
  assert.deepEqual([...first.keys()], [...second.keys()]);
  for (const [filename, { bytes, sources }] of first) {
    assert.deepEqual(sources, second.get(filename).sources);
    assert.equal(
      sha256(bytes),
      sha256(second.get(filename).bytes),
      `${filename} was not byte-for-byte deterministic`,
    );
  }
}

function auditManifest(manifest) {
  assert.equal(manifest.manifest_version, 3);
  assert.equal(manifest.minimum_chrome_version, SOURCE_MANIFEST.minimum_chrome_version);
  assert.equal(manifest.version, SOURCE_MANIFEST.version);
  assert.equal(manifest.name, 'Conversation Analytics');
  assert.equal(deriveExtensionId(manifest.key), EXPECTED_EXTENSION_ID);
  assert.deepEqual(manifest.permissions, EXPECTED_PERMISSIONS);
  assert.deepEqual(manifest.optional_permissions, EXPECTED_OPTIONAL_PERMISSIONS);
  assert.deepEqual(manifest.host_permissions, EXPECTED_HOST_PERMISSIONS);
  assert.deepEqual(manifest.optional_host_permissions, EXPECTED_OPTIONAL_HOST_PERMISSIONS);
  assert.deepEqual(manifest.externally_connectable, { matches: EXPECTED_EXTERNAL_MATCHES });
  if (workspaceHostedOrigin) assert.equal(JSON.stringify(manifest).includes(workspaceHostedOrigin), false, 'The manifest names the hosted origin');
  assert.deepEqual(manifest.web_accessible_resources, [
    { resources: ['setup.html'], matches: ['http://bridge.localhost/*'] },
  ]);
  assert.equal(manifest.background?.service_worker, 'background.js');
  assert.equal(manifest.background?.type, 'module');
  assert.equal(manifest.content_scripts, undefined);
  assert.equal(manifest.action?.default_popup, undefined);
  assert.deepEqual(manifest.options_ui, { page: 'options.html', open_in_tab: true });
  const declared = new Set([
    ...(manifest.permissions ?? []),
    ...(manifest.optional_permissions ?? []),
  ]);
  for (const permission of FORBIDDEN_PERMISSIONS) {
    assert.equal(declared.has(permission), false, `forbidden permission declared: ${permission}`);
  }
  const policy = manifest.content_security_policy?.extension_pages ?? '';
  assert.equal(policy, EXPECTED_EXTENSION_CSP);
  assert.equal(policy.includes("script-src 'self'"), true);
  assert.equal(policy.includes("object-src 'self'"), true);
  assert.equal(policy.includes("'unsafe-eval'"), false);
}

const FORBIDDEN_EXECUTABLE_PATTERNS = Object.freeze([
  Object.freeze({ name: 'eval', expression: /\beval\s*\(/ }),
  Object.freeze({ name: 'Function constructor', expression: /\b(?:new\s+)?Function\s*\(/ }),
  Object.freeze({ name: 'Function source inspection', expression: /Function\.prototype\.toString/ }),
  Object.freeze({ name: 'runtime discovery', expression: /runtime[-_ ]?discovery/i }),
  Object.freeze({ name: 'runtime inspection', expression: /inspectSigningRuntime|discoverSigningRulesInPage|deriveSigningGeneration/ }),
  Object.freeze({ name: 'webpack runtime', expression: /webpackChunk|__webpack_require__/ }),
  Object.freeze({ name: 'module factory execution', expression: /module[-_ ]?factor(?:y|ies)|executeModuleFactory/i }),
  Object.freeze({ name: 'remote importScripts', expression: /\bimportScripts\s*\(\s*['"`]https?:\/\//i }),
  Object.freeze({ name: 'remote dynamic import', expression: /\bimport\s*\(\s*['"`]https?:\/\//i }),
  Object.freeze({ name: 'remote static import', expression: /\bfrom\s*['"`]https?:\/\//i }),
  Object.freeze({ name: 'remote signing rule', expression: /(?:remote|download|fetch|load)[A-Za-z0-9_$]*(?:signing|signer)[A-Za-z0-9_$]*(?:rule|logic|code)/i }),
  Object.freeze({ name: 'signing rule URL', expression: /(?:signing|signer)[A-Za-z0-9_$]*(?:rule|logic|code)[A-Za-z0-9_$]*url/i }),
  Object.freeze({ name: 'signing rule fallback', expression: /(?:fallback[A-Za-z0-9_$]*(?:signing|signer)|(?:signing|signer)[A-Za-z0-9_$]*fallback)/i }),
]);
const FORBIDDEN_READ_ONLY_PATTERNS = Object.freeze([
  Object.freeze({ name: 'command execution frame', expression: /['"`]command\.execute['"`]/ }),
  Object.freeze({ name: 'command result frame', expression: /['"`]command\.result(?:\.ack)?['"`]/ }),
  Object.freeze({ name: 'command capability', expression: /['"`]command\.message\.send['"`]/ }),
  Object.freeze({ name: 'message mutation action', expression: /['"`]message\.send['"`]/ }),
  Object.freeze({ name: 'page mutation channel', expression: /_OF_BACKEND_|send_ws_message|send_fetch_command/i }),
]);

export function auditExecutableSource(filename, source) {
  for (const { name, expression } of FORBIDDEN_EXECUTABLE_PATTERNS) {
    assert.equal(
      expression.test(source),
      false,
      `${filename} contains forbidden ${name}`,
    );
  }
}

export function auditReadOnlyExecutable(filename, source) {
  for (const { name, expression } of FORBIDDEN_READ_ONLY_PATTERNS) {
    assert.equal(expression.test(source), false, `${filename} contains forbidden ${name}`);
  }
}

export function auditReadOnlyBackground(source) {
  auditReadOnlyExecutable('background.js', source);
  const capabilityList = READ_ONLY_CAPABILITIES
    .map((capability) => `\\s*["']${capability.replaceAll('.', '\\.')}["']\\s*`)
    .join(',');
  assert.match(
    source,
    new RegExp(`READ_ONLY_CAPABILITIES\\s*=\\s*Object\\.freeze\\(\\[${capabilityList}\\]\\)`),
    'background.js does not bind the exact read-only configuration capability set',
  );
  assert.match(source, /capabilities:\s*READ_ONLY_CAPABILITIES/);
  assert.match(source, /capabilities:\s*this\.capabilities/);
}

function occurrences(source, value) {
  if (value.length === 0) return 0;
  return source.split(value).length - 1;
}

export function auditSigningRuleBinding(source, signingRule) {
  assert.equal(signingRule, null, 'Dynamic builds cannot contain unsigned rule overrides');
  assert.match(source, /isVerifiedSigningParameterSource/);
  assert.match(source, /createVerifiedSigningParameterSource/);
  assert.match(source, /worker-owned verified signing parameter source/);
  assert.doesNotMatch(source, /PACKAGED_SIGNING_RULE_B64|packagedRule:\s*PACKAGED_SIGNING_RULE/);
  assert.equal(occurrences(source, SIGNING_PUBLICATION_TRUST_B64), 1, 'Production public trust must be bound once');
}

async function auditDependencyLock() {
  const archiveBytes = await readFile(SIGNER_TARBALL);
  verifiedSignerFiles = signerReleaseFiles(archiveBytes);
  await auditInstalledSigner({ files: verifiedSignerFiles, root: SIGNER_ROOT, entry: SIGNER_ENTRY });
  assert.equal(OBSERVATIONS_ENTRY, path.join(SIGNER_ROOT, 'src/observations.js'),
    'unexpected observations export');
  const packageDocument = await readJson(path.join(ROOT, 'package.json'));
  assert.equal(packageDocument.version, SOURCE_MANIFEST.version, 'package and manifest versions differ');
  assert.equal(packageDocument.dependencies?.[SIGNER_PACKAGE], SIGNER_SPEC);
  assert.equal(packageDocument.dependencies?.[packageDocument.name], undefined);
  assert.equal(packageDocument.devDependencies?.esbuild, '0.25.6');
  assert.equal(packageDocument.devDependencies?.fflate, '0.8.3');

  const lock = await readJson(path.join(ROOT, 'package-lock.json'));
  const root = lock.packages?.[''];
  const signer = lock.packages?.[`node_modules/${SIGNER_PACKAGE}`];
  assert.equal(root?.dependencies?.[SIGNER_PACKAGE], SIGNER_SPEC);
  assert.equal(root?.dependencies?.[packageDocument.name], undefined);
  assert.equal(lock.packages?.[`node_modules/${packageDocument.name}`], undefined);
  assert.equal(root?.devDependencies?.fflate, '0.8.3');
  assert.equal(signer?.version, SIGNER_VERSION);
  assert.equal(signer?.resolved, SIGNER_SPEC);
  assert.equal(signer?.integrity, sha512Integrity(archiveBytes));

  const installed = await readJson(path.join(
    ROOT,
    'node_modules',
    SIGNER_PACKAGE,
    'package.json',
  ));
  assert.equal(installed.version, SIGNER_VERSION);
}

function normalizeArchiveName(name) {
  const normalized = name.replaceAll('\\', '/');
  assert.equal(normalized.startsWith('/'), false, 'archive contains an absolute path');
  assert.equal(normalized.includes('../'), false, 'archive contains a parent path');
  assert.equal(normalized.endsWith('/'), false, 'archive contains a directory entry');
  return normalized;
}

function directoryView() {
  return Object.freeze({
    async read(filename) {
      return readFile(path.join(DIST, filename));
    },
  });
}

function archiveView(entries) {
  const normalized = new Map();
  for (const [name, bytes] of Object.entries(entries)) {
    const filename = normalizeArchiveName(name);
    assert.equal(normalized.has(filename), false, `duplicate archive entry: ${filename}`);
    normalized.set(filename, bytes);
  }
  return Object.freeze({
    names: Object.freeze([...normalized.keys()].sort()),
    async read(filename) {
      const bytes = normalized.get(filename);
      if (bytes === undefined) throw new Error(`archive is missing ${filename}`);
      return bytes;
    },
  });
}

async function jsonFromView(view, filename) {
  return JSON.parse(TEXT_DECODER.decode(await view.read(filename)));
}

async function auditArtifactView(view, {
  expectedSupportChannels,
  expectedSigningRule = null,
  expectedLegalBindings = null,
  requirePrivacyPolicy = false,
  requireSigningRule = false,
  requireLegalBindings = false,
  storeArchive = false,
}) {
  const manifest = await jsonFromView(view, 'manifest.json');
  const metadata = await jsonFromView(view, BUILD_METADATA_FILE);
  if (requireLegalBindings) {
    assert.notEqual(
      metadata.legal_bindings,
      null,
      `${LEGAL_RELEASE_BINDINGS_RULE} The artifact records none.`,
    );
  }
  if (storeArchive || Object.hasOwn(metadata, 'development_key')) {
    assert.ok(!Object.hasOwn(manifest, 'key'), 'store manifest must omit key');
    assert.equal(metadata.development_key, SOURCE_MANIFEST.key, 'development key differs');
    assert.deepEqual({ ...manifest, key: metadata.development_key }, SOURCE_MANIFEST);
    auditManifest(SOURCE_MANIFEST);
  } else {
    auditManifest(manifest);
  }

  assert.equal(metadata.schema, BUILD_METADATA_SCHEMA);
  auditSignerMetadata(metadata);
  assert.equal(metadata.extension_id, EXPECTED_EXTENSION_ID);
  assert.equal(metadata.target, CHROME_TARGET);
  assert.equal(metadata.extension_version, manifest.version);
  assert.equal(metadata.determinism_verified, true);
  assert.equal(metadata.workspace_hosted_origin, workspaceHostedOrigin);
  verifiedSnow = await auditPackagedSnow();
  assert.deepEqual(metadata.companion_snow, verifiedSnow.release);
  const snowBytes = await view.read(SNOW_WASM_FILE);
  assert.equal(sha256Hex(snowBytes), verifiedSnow.release.outputs[SNOW_WASM_FILE]);
  assert.equal(metadata.outputs[SNOW_WASM_FILE], sha256(snowBytes));
  const trustBytes = await view.read(COMPANION_TRUST_FILE);
  assert.equal(sha256(trustBytes), sha256(await readFile(COMPANION_TRUST_SOURCE)));
  assert.equal(metadata.outputs[COMPANION_TRUST_FILE], sha256(trustBytes));

  const publicationTrustBytes = await view.read(PUBLICATION_TRUST_FILE);
  const publicationTrust = JSON.parse(TEXT_DECODER.decode(publicationTrustBytes));
  assert.equal(sha256Hex(Buffer.from(canonicalTrustJson(publicationTrust))), SIGNING_PUBLICATION_TRUST_SHA256);
  assert.deepEqual(publicationTrust, signingPublicationTrust);
  assert.equal(metadata.outputs[PUBLICATION_TRUST_FILE], sha256(publicationTrustBytes));
  const parameterReleaseBytes = await view.read(PARAMETER_RELEASE_FILE);
  assert.deepEqual(JSON.parse(TEXT_DECODER.decode(parameterReleaseBytes)), {
    schema: 'ofca-signing-parameter-release/v1', origin: 'https://updates.dipsy.fi',
    base_path: '/signing-parameters/v1/', trust_sha256: SIGNING_PUBLICATION_TRUST_SHA256 });
  assert.equal(metadata.outputs[PARAMETER_RELEASE_FILE], sha256(parameterReleaseBytes));
  let artifactSigningRule = null;
  if (metadata.signing_rule !== null) {
    const bytes = await view.read(SIGNING_RULE_FILE);
    const document = validateSigningRuleDocument(JSON.parse(TEXT_DECODER.decode(bytes)));
    const canonicalBytes = TEXT_ENCODER.encode(stableJson(document));
    assert.equal(
      Buffer.compare(Buffer.from(bytes), Buffer.from(canonicalBytes)),
      0,
      'packaged signing rule is not canonical JSON',
    );
    artifactSigningRule = Object.freeze({
      document,
      bytes: canonicalBytes,
      digest: sha256(canonicalBytes),
    });
    assert.deepEqual(metadata.signing_rule, {
      schema: document.schema,
      source_revision: document.source_revision,
      sha256: artifactSigningRule.digest,
    });
  }
  assert.equal(artifactSigningRule, null, 'Dynamic consumer must contain no unsigned rule');
  assert.deepEqual(metadata.signing_parameters, signingParametersMetadata);
  if (expectedSigningRule !== null) {
    assert.notEqual(artifactSigningRule, null);
    assert.equal(artifactSigningRule.digest, expectedSigningRule.digest);
    assert.deepEqual(artifactSigningRule.document, expectedSigningRule.document);
  }

  // The artifact records which document was verified rather than the instrument
  // values; the values themselves are read back out of the built background
  // below, because a recorded digest does not prove the runtime is bound.
  if (metadata.legal_bindings !== null) {
    assert.equal(
      typeof metadata.legal_bindings,
      'object',
      'recorded Legal bindings must be an object',
    );
    assert.deepEqual(
      Object.keys(metadata.legal_bindings).sort(),
      ['legal_bindings_digest', 'schema', 'source_revision'],
      'recorded Legal bindings must carry schema, source revision and digest',
    );
    assert.ok([LEGAL_INSTRUMENT_BINDINGS_SCHEMA, EDITION_BINDINGS_SCHEMA].includes(metadata.legal_bindings.schema),
      'unsupported Legal bindings schema');
    assert.match(
      metadata.legal_bindings.legal_bindings_digest,
      /^[0-9a-f]{64}$/,
      'the recorded Legal bindings digest must be bare lowercase hexadecimal',
    );
  }
  if (expectedLegalBindings !== null) {
    assert.deepEqual(metadata.legal_bindings, legalBindingsMetadata(expectedLegalBindings));
  }

  for (const filename of SCRIPT_FILES) {
    const bytes = await view.read(filename);
    assert.equal(metadata.outputs[filename], sha256(bytes));
    const source = TEXT_DECODER.decode(bytes);
    auditExecutableSource(filename, source);
    auditReadOnlyExecutable(filename, source);
    if (filename === 'setup.js' || filename === 'options.js') {
      // A tagged ZIP can be audited from a later checkout. Read the bundled
      // JSON literal without executing the script or rebuilding current UI.
      const downloads = [...source.matchAll(
        /schema: "ofca-customer-release\/v1",\s*desktop_app_download_url: ("[^"\r\n]*")\s*\}/gu,
      )];
      assert.equal(downloads.length, 1, filename + ' must contain one desktop download configuration');
      assert.equal(JSON.parse(downloads[0][1]), desktopDownload.desktop_app_download_url,
        filename + ' desktop download differs from the release configuration');
    }
    if (filename === 'background.js') {
      auditReadOnlyBackground(source);
      if (expectedLegalBindings !== null) {
        // A verified document that never reaches the bundle leaves every
        // activation action refusing, so this reads the built background
        // instead of trusting the recorded state.
        assert.doesNotMatch(
          source,
          /__OFCA_TEST_LEGAL_RELEASE_BINDINGS__/,
          'the built background carries the unbound Legal release bindings module',
        );
        auditLegalBindingLiterals(source, expectedLegalBindings);
      }
      assert.match(source, /createChromeBrowserSigningProvider/);
      assert.match(source, /ofca_snow_wasm_bg\.wasm/);
      assert.match(source, /companion-grant-trust\.json/);
      assert.match(source, /signer-state/);
      assert.match(source, /browser-signing-read\/v1/);
      assert.match(source, /active_account_partition_v5/);
      assert.match(source, /ofca-companion-pairing\/v1/);
      assert.match(source, /session\.authorization/);
      assert.match(source, /agent\.authenticate/);
      assert.doesNotMatch(source, /ofca_full_storage_bootstrap_v1|ofca\.brain\.bind/);
      assert.match(source, /ofca-idb-aesgcm\/v1/);
      assert.match(source, /agent\.storage\.unseal/);
      assert.doesNotMatch(source, /pairing_auth_ticket/);
      assert.doesNotMatch(source, /browser_signing_state_v2:/);
      assert.doesNotMatch(source, /bridge-clean-dev-ticket|DEV_AUTH_TICKET|DEV_ACCOUNT_ID/);
      assert.doesNotMatch(source, /dev-creator-account/);
      auditSigningRuleBinding(source, artifactSigningRule, { required: requireSigningRule });
    }
  }

  const workspace = TEXT_DECODER.decode(await view.read('setup.html'));
  auditActivationDisclosures(workspace);
  assert.match(workspace, /id="messages-count"/);
  const setup = TEXT_DECODER.decode(await view.read('setup.js'));
  assert.ok(setup.includes('Counts include only messages that loaded in this browser for the most recent creator account.'),
    'Preview must explain the scope of its counts');
  assert.doesNotMatch(workspace, /id="delete-local-data"/);
  assert.equal(workspace.match(/<footer class="onboarding-footer">[\s\S]*?<\/footer>/u)?.[0].replace(/>\s+</gu, '><'), [
    '<footer class="onboarding-footer">',
    '<span>Use only with a creator account you are authorized to analyze.</span>',
    '<span>Independent software. It is not affiliated with or endorsed by OnlyFans.</span>',
    '<a id="privacy-link" href="#" aria-disabled="true">Privacy information unavailable</a>',
    '</footer>',
  ].join(''));

  const extensionConfig = validateExtensionConfig(
    await jsonFromView(view, 'extension-config.json'),
    { requirePrivacyPolicy },
  );
  assert.ok(isDeepStrictEqual(extensionConfig.support_channels ?? {}, expectedSupportChannels),
    'extension support projection differs from the customer release input');
  assert.equal(metadata.privacy_policy_configured, extensionConfig.privacy_policy_url !== '');
  if (expectedLegalBindings?.document.schema === EDITION_BINDINGS_SCHEMA && requirePrivacyPolicy) {
    const { public_origin, instruments } = expectedLegalBindings.document;
    assert.equal(extensionConfig.privacy_policy_url, public_origin + instruments.privacy_policy.public_url,
      'privacy policy URL differs from the verified edition');
  }

  for (const filename of UI_FILES) {
    assert.equal(metadata.outputs[filename], sha256(await view.read(filename)));
  }
  for (const filename of ICON_FILES) {
    const bytes = await view.read(filename);
    assert.ok(bytes.length > 0, `${filename} is empty`);
    assert.equal(metadata.outputs[filename], sha256(bytes));
  }
  const noticeBytes = await view.read(NOTICE_FILE);
  const notice = TEXT_DECODER.decode(noticeBytes);
  assert.match(notice, /local-authenticated-read-connector/);
  assert.match(notice, /MIT License/);
  assert.match(notice, /snow 0\.10\.0/);
  assert.equal(metadata.outputs[NOTICE_FILE], sha256(noticeBytes));
  assert.equal(metadata.outputs['manifest.json'], sha256(await view.read('manifest.json')));

  const expectedOutputNames = [
    ...SCRIPT_FILES,
    ...UI_FILES,
    'manifest.json',
    ...ICON_FILES,
    NOTICE_FILE,
    SNOW_WASM_FILE,
    COMPANION_TRUST_FILE,
    PUBLICATION_TRUST_FILE,
    PARAMETER_RELEASE_FILE,
    ...(artifactSigningRule === null ? [] : [SIGNING_RULE_FILE]),
  ].sort();
  assert.deepEqual(Object.keys(metadata.outputs).sort(), expectedOutputNames);
  return metadata;
}

async function auditDirectory(
  expectedSigningRule = null,
  { requirePrivacyPolicy = false, expectedLegalBindings = null, expectedSupportChannels } = {},
) {
  await auditDependencyLock();
  return auditArtifactView(directoryView(), {
    expectedSigningRule,
    expectedLegalBindings,
    expectedSupportChannels,
    requirePrivacyPolicy,
  });
}

export async function auditChromeArchive(
  filename,
  expectedSigningRule,
  expectedLegalBindings,
  expectedSupportChannels,
) {
  await auditDependencyLock();
  assert.equal(expectedSigningRule, null, 'Dynamic archive refuses raw signing rules');
  const bytes = await readFile(filename);
  const view = archiveView(readArchiveEntries(bytes));
  const metadata = await auditArtifactView(view, {
    storeArchive: true,
    expectedSigningRule,
    expectedLegalBindings,
    expectedSupportChannels,
    requirePrivacyPolicy: true,
    requireSigningRule: true,
    requireLegalBindings: true,
  });
  const expectedNames = [...Object.keys(metadata.outputs), BUILD_METADATA_FILE].sort();
  assert.deepEqual(view.names, expectedNames, 'archive contains missing or unexpected files');
  return { metadata, digest: sha256(bytes) };
}

async function writeArtifact(compiled, signingRule, extensionConfig, legalBindings, storePackage) {
  const sourceManifest = await readJson(path.join(ROOT, 'manifest.json'));
  auditManifest(sourceManifest);
  // An output option must never turn a build into deletion of an arbitrary tree.
  // Reuse only a directory owned by a prior build; candidates start empty.
  assert.notEqual(DIST, ROOT, 'build output must not be the source directory');
  const relativeRoot = path.relative(DIST, ROOT);
  assert.ok(relativeRoot.startsWith('..') || path.isAbsolute(relativeRoot), 'build output must not contain source');
  const { readdir } = await import('node:fs/promises');
  const existing = await readdir(DIST).catch((error) => {
    if (error.code === 'ENOENT') return [];
    throw error;
  });
  if (existing.length > 0) {
    const previous = await readJson(path.join(DIST, BUILD_METADATA_FILE));
    assert.equal(previous.schema, BUILD_METADATA_SCHEMA, 'output directory is not an extension build');
    assert.deepEqual(existing.sort(), [...new Set([
      ...Object.keys(previous.outputs).map((name) => name.split('/')[0]),
      BUILD_METADATA_FILE,
      ...existing.filter((name) => /^conversation-analytics-[0-9.]+\.zip$/.test(name)),
      ...existing.filter((name) => name === 'release' || name === 'technical-review.json'),
    ])].sort(), 'output directory contains unrelated files');
    // Preserve promoted releases and delete only known previous output files.
    if (existing.includes('technical-review.json')) {
      const review = path.join(DIST, 'technical-review.json');
      assert.equal((await readJson(review)).schema, 'ofca-extension-technical-review/v1');
      await rm(review);
    }
    for (const filename of Object.keys(previous.outputs)) {
      assert.ok(!path.isAbsolute(filename) && !filename.includes('..') && !filename.includes('\\'));
      await rm(path.join(DIST, filename), { force: true });
    }
    for (const name of existing.filter((name) => /^conversation-analytics-[0-9.]+\.zip$/.test(name))) {
      await rm(path.join(DIST, name), { force: true });
    }
    await rm(path.join(DIST, BUILD_METADATA_FILE), { force: true });
  }
  await mkdir(path.join(DIST, 'icons'), { recursive: true });

  for (const [filename, { bytes }] of compiled) {
    await writeFile(path.join(DIST, filename), bytes);
  }
  for (const filename of STATIC_UI_FILES) {
    await copyFile(path.join(ROOT, filename), path.join(DIST, filename));
  }
  await writeFile(
    path.join(DIST, 'extension-config.json'),
    stableJson(extensionConfig),
    'utf8',
  );
  // Edge rejects a development key in the store manifest. Keep the unpacked build and ZIP identical.
  const { key, ...storeManifest } = sourceManifest;
  await writeFile(path.join(DIST, 'manifest.json'), stableJson(storePackage ? storeManifest : sourceManifest), 'utf8');
  for (const filename of ICON_FILES) {
    await copyFile(path.join(ROOT, filename), path.join(DIST, filename));
    const details = await stat(path.join(DIST, filename));
    assert.ok(details.size > 0, `${filename} is empty`);
  }
  const signerLicense = verifiedSignerFiles.get('LICENSE').toString('utf8');
  const notice = [
    `${SIGNER_PACKAGE}@${SIGNER_VERSION}`,
    '',
    signerLicense.trim(),
    '',
    verifiedSnow.files.get('THIRD_PARTY_NOTICES.txt').toString('utf8').trim(),
    '',
  ].join('\n');
  await writeFile(path.join(DIST, NOTICE_FILE), notice, 'utf8');
  await writeFile(path.join(DIST, SNOW_WASM_FILE), verifiedSnow.files.get(SNOW_WASM_FILE));
  await copyFile(COMPANION_TRUST_SOURCE, path.join(DIST, COMPANION_TRUST_FILE));
  await copyFile(path.join(ROOT, '../app/security/signing-publication-trust.json'), path.join(DIST, PUBLICATION_TRUST_FILE));
  await copyFile(path.join(ROOT, '../app/core/signing-parameter-release.json'), path.join(DIST, PARAMETER_RELEASE_FILE));
  if (signingRule !== null) {
    await writeFile(path.join(DIST, SIGNING_RULE_FILE), signingRule.bytes);
  }

  const outputNames = [
    ...SCRIPT_FILES,
    ...UI_FILES,
    'manifest.json',
    ...ICON_FILES,
    NOTICE_FILE,
    SNOW_WASM_FILE,
    COMPANION_TRUST_FILE,
    PUBLICATION_TRUST_FILE,
    PARAMETER_RELEASE_FILE,
    ...(signingRule === null ? [] : [SIGNING_RULE_FILE]),
  ];
  const outputs = {};
  for (const filename of outputNames) {
    outputs[filename] = sha256(await readFile(path.join(DIST, filename)));
  }
  const metadata = {
    schema: BUILD_METADATA_SCHEMA,
    extension_version: sourceManifest.version,
    extension_id: deriveExtensionId(key),
    ...(storePackage ? { development_key: key } : {}),
    signer: `${SIGNER_PACKAGE}@${SIGNER_VERSION}`,
    signer_tarball: sha256(await readFile(SIGNER_TARBALL)),
    signer_release: SIGNER_RELEASE,
    companion_snow: verifiedSnow.release,
    signing_parameters: signingParametersMetadata,
    signing_rule: signingRule === null ? null : {
      schema: signingRule.document.schema,
      source_revision: signingRule.document.source_revision,
      sha256: signingRule.digest,
    },
    legal_bindings: legalBindingsMetadata(legalBindings),
    target: CHROME_TARGET,
    determinism_verified: true,
    privacy_policy_configured: extensionConfig.privacy_policy_url !== '',
    workspace_hosted_origin: workspaceHostedOrigin,
    outputs,
  };
  await writeFile(path.join(DIST, BUILD_METADATA_FILE), stableJson(metadata), 'utf8');
  return metadata;
}

async function writeChromeArchive(metadata) {
  const filename = path.join(
    DIST,
    `conversation-analytics-${metadata.extension_version}.zip`,
  );
  const archive = {};
  const names = [...Object.keys(metadata.outputs), BUILD_METADATA_FILE].sort();
  for (const name of names) {
    archive[name] = [await readFile(path.join(DIST, name)), { mtime: ZIP_TIMESTAMP }];
  }
  await writeFile(filename, zipSync(archive, { level: 9 }));
  return filename;
}

export async function packageChromeArtifact(metadata, signingRule, legalBindings, expectedSupportChannels, {
  qualification = false,
} = {}) {
  const filename = await writeChromeArchive(metadata);
  try {
    const { digest } = await auditChromeArchive(filename, signingRule, legalBindings, expectedSupportChannels);
    if (!qualification) requireCustomerRelease(desktopDownload);
    return { filename, digest };
  } catch (error) {
    // A refused package must never be mistaken for a release candidate.
    await rm(filename, { force: true });
    throw error;
  }
}

export async function compileBrowserBundles(signingRule = null, legalBindings = null) {
  await auditDependencyLock();
  verifiedSnow = await auditPackagedSnow();
  const first = await compileOnce(signingRule, legalBindings);
  const second = await compileOnce(signingRule, legalBindings);
  verifyIdenticalBuilds(first, second);
  return first;
}

async function buildArtifact(
  signingRule,
  extensionConfig,
  legalBindings,
  { storePackage, expectedSupportChannels },
) {
  const compiled = await compileBrowserBundles(signingRule, legalBindings);
  const metadata = await writeArtifact(compiled, signingRule, extensionConfig, legalBindings, storePackage);
  await auditDirectory(signingRule, {
    requirePrivacyPolicy: storePackage,
    expectedLegalBindings: legalBindings,
    expectedSupportChannels,
  });
  return { metadata, compiled };
}

export function validateOnboardingReleaseConfig(document, { required = false } = {}) {
  // The desktop owns account passkey settings. The Agent projects only the hosted origin here.
  assert.deepEqual(Object.keys(document).filter(key => key !== 'support_channels' && key !== 'account_passkey').sort(),
    ['authentication_providers', 'hosted_api_origin', 'schema', 'setup_transfer_receiver_url']);
  assert.equal(document.schema, 'ofca-customer-release/v2');
  const providers = document.authentication_providers;
  assert.ok(Array.isArray(providers) && providers.length > 0
    && new Set(providers).size === providers.length && providers.includes('default')
    && providers.every(provider => ['google', 'microsoft-personal', 'telegram', 'tiktok', 'default'].includes(provider)),
  'Customer authentication providers must be distinct approved choices and include default');
  if (document.hosted_api_origin === '') {
    assert.equal(document.setup_transfer_receiver_url, '', 'Setup transfer requires a hosted API origin');
    assert.equal(required, false, 'Full onboarding packaging requires a hosted release origin');
    return null;
  }
  assert.equal(typeof document.setup_transfer_receiver_url, 'string');
  assert.equal(typeof document.hosted_api_origin, 'string');
  for (const value of [document.hosted_api_origin, document.setup_transfer_receiver_url]) {
    assert.ok(!/[\s\\\u0000-\u001f]/.test(value), 'Release URLs must not contain whitespace or backslashes');
  }
  const api = new URL(document.hosted_api_origin);
  const receiver = document.setup_transfer_receiver_url === '' ? null : new URL(document.setup_transfer_receiver_url);
  for (const value of [api, ...(receiver ? [receiver] : [])]) {
    assert.equal(value.protocol, 'https:');
    assert.ok(!value.username && !value.password && !value.search && !value.hash
      && !value.hostname.endsWith('.invalid') && !value.hostname.includes('*'));
  }
  assert.equal(api.pathname, '/');
  if (required) {
    assert.ok(!api.hostname.endsWith('.'), 'Use the canonical sign-in hostname');
  }
  if (receiver) {
    assert.equal(receiver.pathname, '/public/onboarding/setup');
    assert.equal(receiver.origin, api.origin, 'Setup transfer must use the configured API origin');
  }
  return api.origin;
}

async function main() {
  const release = await readJson(path.resolve(argumentValue('--customer-release-config')
    ?? path.join(ROOT, '../app/core/customer-release.json')));
  workspaceHostedOrigin = validateOnboardingReleaseConfig(release,
    { required: process.argv.includes('--package') || process.argv.includes('--audit-package') });
  const expectedSupportChannels = projectSupportChannels(release.support_channels);
  if (process.argv.includes('--audit-package')) {
    const signingRule = await loadSigningRule({ required: true });
    const legalBindings = await verifyLegalReleaseBindings({ required: true });
    const artifactArgument = argumentValue('--artifact');
    if (artifactArgument === null || artifactArgument.length === 0) {
      throw new Error('Chrome archive audit requires --artifact=<path>.');
    }
    const result = await auditChromeArchive(
      path.resolve(artifactArgument),
      signingRule,
      legalBindings,
      expectedSupportChannels,
    );
    process.stdout.write(`Chrome archive audit passed (${result.digest}).\n`);
    return;
  }
  if (process.argv.includes('--audit')) {
    const signingRule = await loadSigningRule({ required: false });
    const legalBindings = await verifyLegalReleaseBindings({ required: false });
    await auditDirectory(signingRule, { expectedLegalBindings: legalBindings, expectedSupportChannels });
    process.stdout.write('Extension artifact audit passed.\n');
    return;
  }

  const packageRequested = process.argv.includes('--package');
  if (packageRequested && !process.argv.includes('--qualification')) requireCustomerRelease(desktopDownload);
  const signingRule = await loadSigningRule({ required: packageRequested });
  const legalBindings = await verifyLegalReleaseBindings({ required: packageRequested });
  const extensionConfig = await loadExtensionConfig({
    requirePrivacyPolicy: packageRequested,
    supportChannels: expectedSupportChannels,
  });
  const { metadata, compiled } = await buildArtifact(signingRule, extensionConfig, legalBindings, {
    storePackage: packageRequested,
    expectedSupportChannels,
  });
  if (packageRequested) {
    const qualification = process.argv.includes('--qualification');
    const { filename, digest } = await packageChromeArtifact(metadata, signingRule, legalBindings, expectedSupportChannels, { qualification });
    const report = process.argv.includes('--review-report') ? path.join(DIST, 'technical-review.json') : argumentValue('--review-report');
    if (report) await writeTechnicalReview({
      path: path.resolve(report), filename, digest, entries: BROWSER_ENTRIES, compiled, qualification,
      excludedModules: EXCLUDED_MODULES, customerReleaseConfig: desktopDownload,
    });
    process.stdout.write(`Chrome package created: ${filename} (${digest}).\n`);
    return;
  }
  process.stdout.write('Deterministic extension build and audit passed.\n');
}

const invokedDirectly = process.argv[1] !== undefined
  && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (invokedDirectly) await main();
