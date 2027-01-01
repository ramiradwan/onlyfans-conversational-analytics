import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { qualify, sha } from './handoff.mjs';

const fixture = JSON.parse(readFileSync(new URL('../../extension/tests/fixtures/legal-instrument-bindings.synthetic.json', import.meta.url)));
const canonical = (value) => {
  if (Array.isArray(value)) return value.map(canonical);
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.keys(value).sort().map((key) => [key, canonical(value[key])]));
  }
  return value;
};
const bytes = Buffer.from(JSON.stringify(canonical(fixture)));
const version = '3.2.1';
const product = 'a'.repeat(40);
const tree = 'd'.repeat(40);
const projection = Buffer.from('{}');
const coordinates = {
  legal_repository_revision: fixture.legal_repository_revision,
  legal_bindings_repository_revision: 'b'.repeat(40),
  legal_bindings_path: 'compliance/cws/releases/3.2.1/legal-release-bindings.json',
  legal_bindings_digest: sha(bytes),
  legal_projection_source_commit: 'e'.repeat(40),
  legal_projection_canonical_sha256: sha(projection),
};
const env = { ...Object.fromEntries(Object.entries(coordinates).map(([k, v]) => [k.toUpperCase(), v])),
  GITHUB_SHA: product, PRODUCT_REVISION: product,
  REQUEST_DIGEST: sha(JSON.stringify(canonical({ product, tree, version, coordinates, schema: 1 }))) };

test('only an exact packet returns the public receipt', () => {
  assert.deepEqual(qualify(env, tree, version, bytes, projection),
    { product, tree, version, request_digest: env.REQUEST_DIGEST, qualification_only: true });
  for (const k of Object.keys(env)) {
    assert.throws(() => qualify({ ...env, [k]: '' }, tree, version, bytes, projection), k);
  }
  assert.throws(() => qualify(env, tree, '3.2.2', bytes, projection));
  assert.throws(() => qualify(env, tree, version, bytes, Buffer.from('[]')));
  assert.throws(() => qualify(env, product, version, bytes, projection));
});
