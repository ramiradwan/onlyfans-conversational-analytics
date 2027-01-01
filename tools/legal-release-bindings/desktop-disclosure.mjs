/** Only the desktop copy may use a locally locked earlier edition. */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  EDITION_BINDINGS_SCHEMA, validateLegalInstrumentBindings,
} from '../../extension/runtime/legal-instruments.mts';

const root = fileURLToPath(new URL('../../', import.meta.url));
const asset = 'app/provisioning/creator-platform-data-risk-disclosure.html';

export function verifyDesktopDisclosure(document, lock, html) {
  const bindings = validateLegalInstrumentBindings(document);
  assert.equal(bindings.schema, EDITION_BINDINGS_SCHEMA);
  assert.equal(lock.schema, 'ofca-legal-instrument-lock/v1');
  assert.equal(lock.document_key, 'risk_disclosure');
  assert.equal(lock.shipped_asset, asset);
  const record = lock.recorded_state;
  assert.equal(record.status, 'approved');
  assert.equal(record.document_id, 'risk-disclosure');
  assert.equal(record.canonical_locale, record.variant.locale);
  const digest = createHash('sha256').update(html).digest('hex');
  assert.equal(record.variant.rendered_sha256, digest, 'Desktop disclosure differs from its lock');
  const editions = [
    bindings.instruments.risk_disclosure,
    ...bindings.continuity.risk_disclosure.compatible,
  ];
  assert.ok(editions.some(item => item.rendered_sha256 === digest
    && item.version === record.version && item.locale === record.variant.locale),
  'Desktop disclosure is outside the approved agreement');
  return digest;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  assert.equal(path.resolve(process.argv[3]), path.join(root, asset));
  const digest = verifyDesktopDisclosure(
    JSON.parse(await readFile(process.argv[2], 'utf8')),
    JSON.parse(await readFile(path.join(root, 'shared/legal/risk-disclosure.lock.json'), 'utf8')),
    await readFile(process.argv[3]),
  );
  console.log('Verified locked desktop disclosure:', digest);
}
