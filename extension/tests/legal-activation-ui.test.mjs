import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { auditActivationDisclosures } from '../qualification/legal-binding-literals.mjs';
import { deriveCustomerJourney } from '../runtime/customer-journey.mts';
import { assertActivationRuntimeFlow } from '../../tools/legal-evidence/activation-scenarios.mjs';

const html = await readFile(new URL('../setup.html', import.meta.url), 'utf8');
const script = (await Promise.all(['../setup.mts', '../ui/setup-render.mts', '../ui/actions.mts'].map((file) => readFile(new URL(file, import.meta.url), 'utf8')))).join('\n');

function requireFragment(pattern, label) {
  const match = html.match(pattern);
  assert.ok(match, `${label} must exist`);
  return match[0];
}

const modeChoice = requireFragment(/<section id="mode-choice"[\s\S]*?<\/section>/, 'Mode choice');

// Exact adopted customer-render sections; UI containers/actions stay outside these bytes.
const APPROVED_SECTION_HASHES = {
  preview: 'c15c0ed8de0ba369905cb9eefa7f44b63755b022f2d37493b24743b310af6fb7',
  full: 'e3e12b5a791757b07e04933b96490189066acff699420d277a79b646b058a311',
  'preview-details': '2ae9d12193a087e0391ca475c99797635554cb1eec05b7c379c4d98e1fa35a72',
  'full-details': '28cb6808832f92a1ad3b90ad1b2de7e5d6c0fd32c04b83f1942fa839f23038a9',
  'common-details': '1f5a06cb6820f08b55ced8a1b6f2d44c54bf9838ed97c12ee71b069c89bf2698',
};

function approvedSection(name) {
  const matches = [...html.matchAll(new RegExp(`data-approved-copy="${name}">\\n([\\s\\S]*?)</div>`, 'g'))];
  assert.equal(matches.length, 1, `${name} must have one complete section`);
  assert.equal(createHash('sha256').update(matches[0][1]).digest('hex'), APPROVED_SECTION_HASHES[name]);
  return matches[0][1];
}

test('Preview disclosure retains the adopted section and exact actions', () => {
  approvedSection('preview');
  assert.match(modeChoice, /id="enable-preview"[^>]*>Enable Preview<\/button>/);
  assert.match(modeChoice, /id="not-now-preview"[^>]*>Not now<\/button>/);
  assert.match(modeChoice, /id="review-full"[^>]*>Review Full analytics<\/button>/);
});

test('Full disclosure retains the adopted section and separate Full action', () => {
  approvedSection('full');
  assert.match(modeChoice, /id="enable-full"[^>]*>Enable Full analytics<\/button>/);
  assert.match(modeChoice, /id="full-secondary"[^>]*>Not now<\/button>/);
  assert.match(script, /'Keep Preview' : 'Not now'/);
  assert.doesNotMatch(script, /transition\(['"]full['"]\)/);
  assert.match(script, /LEGAL_CHOOSE_MODE_MESSAGE_TYPE/);
});

test('details retain both distinct modes and their common choices', () => {
  for (const name of ['preview-details', 'full-details', 'common-details']) approvedSection(name);
});

test('the package copy audit refuses changed, missing and duplicate disclosures', () => {
  auditActivationDisclosures(html);
  for (const name of Object.keys(APPROVED_SECTION_HASHES)) {
    const body = approvedSection(name);
    const section = `<div class="points" data-approved-copy="${name}">\n${body}</div>`;
    assert.throws(() => auditActivationDisclosures(html.replace(body, body + 'changed')), /differs/);
    assert.throws(() => auditActivationDisclosures(html.replace(section, '')), /expected one/);
    assert.throws(() => auditActivationDisclosures(html + section), /expected one/);
  }
});

test('the package copy audit refuses mutations of the reviewed composition', () => {
  assert.throws(() => auditActivationDisclosures(html.replace('I agree to the', 'I reviewed the')), /reviewed composition/);
  assert.throws(() => auditActivationDisclosures(html.replace('Your browser may ask', 'Your browser always asks')), /reviewed composition/);
  const choice = modeChoice.match(/<button id="review-details"[\s\S]*?<\/button>/)[0];
  assert.throws(() => auditActivationDisclosures(html.replace(choice, '').replace('</label>', `</label>\n${choice}`)), /reviewed composition/);
});

test('mode choice keeps its summary open and offers details before either checkbox', () => {
  assert.doesNotMatch(modeChoice, /<details|<summary/);
  assert.doesNotMatch(modeChoice, /\shidden[\s=>]/);
  const hiddenByDefault = [...modeChoice.matchAll(/<[^>]*\bclass="[^"]*\bhidden\b[^"]*"[^>]*>/g)]
    .map(([tag]) => tag.match(/id="([^"]+)"/)?.[1]);
  assert.deepEqual(hiddenByDefault, ['mode-choice', 'full-disclosure', 'full-details', 'retry-validation', 'mode-permission-note', 'full-tab-notice', 'enable-full', 'full-secondary']);
});

test('combined mode review retains separate software activation and consent commands', () => {
  assert.match(modeChoice, /id="review-details"[\s\S]*id="terms-accepted"[\s\S]*id="risk-acknowledged"[\s\S]*id="mode-permission-note"[\s\S]*id="enable-preview"[\s\S]*id="enable-full"/);
  assert.doesNotMatch(modeChoice, /id="activate-software"/);
  assert.match(script, /type: LEGAL_ACTIVATE_SOFTWARE_MESSAGE_TYPE/);
  assert.match(script, /type: LEGAL_CHOOSE_MODE_MESSAGE_TYPE/);
  assert.doesNotMatch(html, /GDPR consent/i);
  assert.doesNotMatch(script, /Full consent saved/);
});

test('runtime proof distinguishes gestures from automatic validation and synthetic admission', () => {
  const button = id => html.match(new RegExp(`<button id="${id}"[^>]*>([^<]+)</button>`))[1];
  const preview = deriveCustomerJourney({ status: { consent: { mode: 'preview' } } }, { setup: true });
  const steps = [
    button('start-preview'), 'Terms acceptance', 'Risk acknowledgment',
    'Extension automatically validated both choices', button('enable-preview'),
    preview.primaryLabel, 'Test fixture supplied an accepted browser access task',
    'Test verified the Full disclosure', button('enable-full'),
  ];
  assertActivationRuntimeFlow(steps);
  for (const [index, obsolete] of [[3, 'Activate Software'], [5, 'Review Full analytics'],
    [7, 'Accepted Full prominent disclosure']]) {
    assert.throws(() => assertActivationRuntimeFlow(steps.with(index, obsolete)), assert.AssertionError);
  }
  for (let i = 0; i < steps.length; i++) {
    assert.throws(() => assertActivationRuntimeFlow(steps.toSpliced(i, 1)), assert.AssertionError);
  }
});

test('vendored schema bytes remain exactly pinned to Legal v2', async () => {
  const bytes = await readFile(new URL('../../shared/legal/activation-evidence.schema.json', import.meta.url));
  const lock = JSON.parse(await readFile(
    new URL('../../shared/legal/activation-evidence.lock.json', import.meta.url),
    'utf8',
  ));
  const sha256 = createHash('sha256').update(bytes).digest('hex');
  const gitBlob = createHash('sha1')
    .update(Buffer.from(`blob ${bytes.length}\0`))
    .update(bytes)
    .digest('hex');
  assert.equal(sha256, lock.source_sha256);
  assert.equal(gitBlob, lock.source_blob_sha);
  assert.equal(lock.schema_version, '2.0');
});

test('Full explains the pin immediately before agreement and outside the legal instruments', () => {
  const notice = 'This opens an OnlyFans tab that the extension reads. The tab opens whenever your browser starts. To stop that, close the tab.';
  assert.equal(modeChoice.split(notice).length, 2);
  assert.ok(modeChoice.includes(notice + '</p>\n        <button id="enable-full" aria-describedby="full-tab-notice"'));
});
