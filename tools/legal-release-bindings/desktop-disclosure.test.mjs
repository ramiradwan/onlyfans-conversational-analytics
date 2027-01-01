import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { test } from 'node:test';
import { verifyDesktopDisclosure } from './desktop-disclosure.mjs';

const read = file => readFile(new URL('../../' + file, import.meta.url));
const lock = JSON.parse(await read('shared/legal/risk-disclosure.lock.json'));
const html = await read(lock.shipped_asset);
const fixture = JSON.parse(await read('extension/tests/fixtures/legal-instrument-bindings.editions.json'));

function nextEdition() {
  const document = structuredClone(fixture);
  const risk = document.instruments.risk_disclosure;
  document.instruments.risk_disclosure = {
    ...risk, version: '1.2.1', rendered_sha256: 'a'.repeat(64), public_url: '/legal/editions/' + 'a'.repeat(64),
  };
  return document;
}

test('desktop accepts the locked copy as the current or a compatible risk disclosure', () => {
  const expected = lock.recorded_state.variant.rendered_sha256;
  assert.equal(verifyDesktopDisclosure(fixture, lock, html), expected);
  assert.equal(verifyDesktopDisclosure(nextEdition(), lock, html), expected);
  const replaced = nextEdition();
  replaced.continuity.risk_disclosure = { agreement_revision: '1.2.1', compatible: [] };
  assert.throws(() => verifyDesktopDisclosure(replaced, lock, html), /outside the approved agreement/);
});

test('a different instrument, version, unapproved lock or modified asset cannot attest the desktop copy', () => {
  const document = nextEdition();
  assert.throws(() => verifyDesktopDisclosure(document, null, html));
  assert.throws(() => verifyDesktopDisclosure(document, lock, html.subarray(1)), /differs from its lock/);
  assert.throws(() => verifyDesktopDisclosure(document, { ...lock, document_key: 'privacy_policy' }, html));
  for (const change of [{ status: 'draft' }, { version: '1.2.1' }, { canonical_locale: 'fr' }]) {
    const changed = { ...lock, recorded_state: { ...lock.recorded_state, ...change } };
    assert.throws(() => verifyDesktopDisclosure(document, changed, html));
  }
  document.continuity.risk_disclosure.compatible[0].public_url = '/legal/terms';
  assert.throws(() => verifyDesktopDisclosure(document, lock, html), /Unexpected edition URL/);
});
