import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import {
  auditExecutableSource,
  auditReadOnlyBackground,
  auditBrowserGraph,
  BROWSER_ENTRIES,
  auditSigningRuleBinding,
  deriveExtensionId,
  signerWrapperSource,
  validateExtensionConfig,
  validateOnboardingReleaseConfig,
  validateSigningRuleDocument,
  projectSupportChannels,
} from '../build.mjs';

test('only the reviewed pure connector graph may load on the page', () => {
  const root = 'node_modules/local-authenticated-read-connector/src/';
  const entry = BROWSER_ENTRIES['page-hook.js'];
  const inputs = [entry, root + 'observations.js', root + 'signing/response.js'];
  auditBrowserGraph('page-hook.js', inputs);
  assert.throws(() => auditBrowserGraph('page-hook.js', [entry]), /omitted the observations parser/);
  for (const forbidden of [root + 'signing/index.js', root + 'index.js',
    'packaged-signer-rule:packaged-signer-rule', (root + 'signing/host.js').replaceAll('/', '\\')]) {
    assert.throws(() => auditBrowserGraph('page-hook.js', [...inputs, forbidden]), /passive/);
  }
});

test('support projection matches the Brain vectors', () => {
  const vectors = JSON.parse(readFileSync(new URL('./fixtures/support-channels.json', import.meta.url), 'utf8'));
  const release = { schema: 'ofca-customer-release/v2', setup_transfer_receiver_url: '',
    hosted_api_origin: '', authentication_providers: ['default'] };
  for (const { input, expected } of vectors) {
    const selected = { ...release, ...input };
    assert.equal(validateOnboardingReleaseConfig(selected), null);
    assert.deepEqual(Object.entries(projectSupportChannels(selected.support_channels)), Object.entries(expected));
  }
  assert.deepEqual(projectSupportChannels({ tiktok: 'https://video.example.com/' + 'x'.repeat(1024) }), {});
});

test('only development builds accept the integration sign-in host', () => {
  const source = { schema: 'ofca-customer-release/v2', authentication_providers: ['default'],
    hosted_api_origin: 'https://onboarding-dev.dipsy.fi',
    setup_transfer_receiver_url: 'https://onboarding-dev.dipsy.fi/public/onboarding/setup' };
  assert.equal(validateOnboardingReleaseConfig(source), 'https://onboarding-dev.dipsy.fi');
  const alternate = { ...source, hosted_api_origin: 'https://ONBOARDING-dev.dipsy.fi.:8443/', setup_transfer_receiver_url: '' };
  for (const config of [source, alternate]) {
    assert.throws(() => validateOnboardingReleaseConfig(config, { required: true }),
      /hosted_api_origin.*app\/core\/customer-release\.json/u);
  }
});

test('Agent packaging consumes the current desktop release document and closed provider choices', () => {
  const source = JSON.parse(readFileSync(new URL('../../app/core/customer-release.json', import.meta.url), 'utf8'));
  assert.equal(validateOnboardingReleaseConfig(source), source.hosted_api_origin || null);
  const configured = { ...source, setup_transfer_receiver_url: 'https://setup.example.test/public/onboarding/setup',
    hosted_api_origin: 'https://setup.example.test', authentication_providers: ['google', 'microsoft-personal', 'default'] };
  assert.equal(validateOnboardingReleaseConfig(configured, { required: true }), 'https://setup.example.test');
  assert.equal(validateOnboardingReleaseConfig({ ...configured,
    authentication_providers: ['google', 'microsoft-personal', 'telegram', 'tiktok', 'default'] }), configured.hosted_api_origin);
  for (const authentication_providers of [undefined, null, [], ['google'], ['default', 'default'],
    ['https://identity.example.test', 'default'], 'default', [true, 'default']]) {
    assert.throws(() => validateOnboardingReleaseConfig({ ...configured, authentication_providers }));
  }
  const { authentication_providers: _providers, ...missing } = configured;
  assert.throws(() => validateOnboardingReleaseConfig(missing));
  assert.equal(validateOnboardingReleaseConfig({ ...configured, setup_transfer_receiver_url: '' }, { required: true }), configured.hosted_api_origin);
  assert.equal(validateOnboardingReleaseConfig({ ...configured, setup_transfer_receiver_url: '', hosted_api_origin: '' }), null);
  for (const setup_transfer_receiver_url of ['https://setup.example.test/',
    'https://setup.example.test/onboarding/browser-ceremonies/{reference}',
    'https://other.example.test/public/onboarding/setup',
    'https://setup.example.test/public/onboarding/setup?reference=secret']) {
    assert.throws(() => validateOnboardingReleaseConfig({ ...configured, setup_transfer_receiver_url }));
  }
  assert.throws(() => validateOnboardingReleaseConfig({ ...configured, schema: 'ofca-customer-release/v1' }));
  assert.throws(() => validateOnboardingReleaseConfig({ ...configured, hosted_api_origin: '' }));
  assert.throws(() => validateOnboardingReleaseConfig({ ...configured, setup_transfer_receiver_url: '', hosted_api_origin: '' }, { required: true }));
});

const fixtureRule = validateSigningRuleDocument({
  schema: 'local-packaged-signing-rule/v1',
  source_revision: 'test-fixture-revision',
  static_param: 'test-fixture-static-param',
  format: {
    prefix: 'test-prefix',
    suffix: 'test-suffix',
    checksum_indexes: [0, 7, 13],
    checksum_constant: 17,
  },
});
const fixtureBytes = new TextEncoder().encode(`${JSON.stringify(fixtureRule, null, 2)}\n`);
const fixture = Object.freeze({
  document: fixtureRule,
  bytes: fixtureBytes,
  digest: `sha256:${createHash('sha256').update(fixtureBytes).digest('hex')}`,
});

test('extension ID is derived from the manifest public key', () => {
  const key = 'MAowBQYDK2VwAyEAoPyN1ATSl3x0Rj/lBvoIwuwifPXjNpKF1esnhTCc/pI=';
  assert.match(deriveExtensionId(key), /^[a-p]{32}$/);
  assert.notEqual(deriveExtensionId(key), deriveExtensionId(`${key.slice(0, -2)}AA`));
});

test('dynamic wrapper rejects raw rules and requires the nominal verified source', () => {
  assert.throws(() => signerWrapperSource(fixture));
  const source = signerWrapperSource(null);
  auditExecutableSource('signer-wrapper.js', source);
  assert.match(source, /isVerifiedSigningParameterSource/);
  assert.doesNotMatch(source, /PACKAGED_SIGNING_RULE_B64/);
});

test('packaged dynamic signer fixes observe-only and refuses unsigned caller modes', async () => {
  const asModule = source => `data:text/javascript;base64,${Buffer.from(source).toString('base64')}`;
  const dependency = asModule('export const isVerifiedSigningParameterSource = value => value?.nominal === true; export async function createChromeBrowserSigningProvider(options) { return options; }');
  const wrapper = await import(asModule(signerWrapperSource(null)
    .replaceAll("'packaged-signer-implementation'", JSON.stringify(dependency))));
  await assert.rejects(wrapper.createChromeBrowserSigningProvider({ packagedRule: fixtureRule }));
  await assert.rejects(wrapper.createChromeBrowserSigningProvider({ parameterSource: {} }));
  const source = { nominal: true };
  const options = await wrapper.createChromeBrowserSigningProvider({ captureMode: 'safe-reload', parameterSource: source });
  assert.equal(options.captureMode, 'observe-only');
  assert.equal(options.parameterSource, source);
});

test('executable audit rejects runtime discovery and executable-code factories', () => {
  const forbidden = [
    'runtime-discovery()',
    'webpackChunk.push([])',
    '__webpack_require__(7)',
    'executeModuleFactory(candidate)',
    'eval(candidate)',
    'new Function(candidate)',
    'Function(candidate)',
    "importScripts('https://example.test/code.js')",
    "import('https://example.test/code.js')",
    'fetchRemoteSigningRule()',
    'signingRuleFallback()',
  ];
  for (const source of forbidden) {
    assert.throws(
      () => auditExecutableSource('background.js', source),
      source,
    );
  }
});

test('packaged signing rule grammar rejects extra and missing fields', () => {
  assert.throws(() => validateSigningRuleDocument({
    ...fixtureRule,
    headers: { cookie: 'not-allowed' },
  }));
  assert.throws(() => validateSigningRuleDocument({
    ...fixtureRule,
    source_revision: '',
  }));
});

test('read-only background binds four configuration capabilities and rejects mutation channels', () => {
  const source = `
    const READ_ONLY_CAPABILITIES = Object.freeze([
      'capture.chats',
      'capture.messages',
      'capture.presence',
      'history.sync'
    ]);
    const configuration = { capabilities: READ_ONLY_CAPABILITIES };
    const hello = { capabilities: this.capabilities };
  `;
  auditReadOnlyBackground(source);
  assert.throws(() => auditReadOnlyBackground(source.replace("'history.sync'", "'history.sync', 'extra'")), /exact read-only/);
  assert.throws(() => auditReadOnlyBackground(source.replace("'history.sync'", "'capture.chats'")), /exact read-only/);
  for (const forbidden of [
    "'command.execute'",
    "'command.result'",
    "'command.message.send'",
    "'message.send'",
    '_OF_BACKEND_',
    'send_ws_message',
    'send_fetch_command',
  ]) {
    assert.throws(() => auditReadOnlyBackground(`${source}\n${forbidden}`), forbidden);
  }
});

test('Chrome package configuration requires an HTTPS privacy policy', () => {
  const base = {
    schema: 'ofca-extension-config/v1',
    privacy_policy_url: '',
    dashboard_url: 'http://bridge.localhost:17871/',
    history_settings_url: 'http://bridge.localhost:17871/settings',
  };
  assert.deepEqual(validateExtensionConfig(base), base);
  assert.throws(() => validateExtensionConfig(base, { requirePrivacyPolicy: true }));
  assert.throws(() => validateExtensionConfig({
    ...base,
    privacy_policy_url: 'http://example.test/privacy',
  }, { requirePrivacyPolicy: true }));
  assert.equal(validateExtensionConfig({
    ...base,
    privacy_policy_url: 'https://example.test/privacy',
  }, { requirePrivacyPolicy: true }).privacy_policy_url, 'https://example.test/privacy');
});
