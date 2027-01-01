import assert from 'node:assert/strict';
import test from 'node:test';
import { publishedPackage } from './desktop.mjs';
import { sha } from './handoff.mjs';

const bytes = Buffer.from('published extension');
const source = 'd'.repeat(40);
const product = 'a'.repeat(40);
const tree = 'b'.repeat(40);
const version = '2.0.7';
const env = {
  GITHUB_REPOSITORY: 'example/product', PRODUCT_REVISION: product, GITHUB_SHA: product,
  GITHUB_REF_NAME: 'v2.0.7-windows.13', DESKTOP_RELEASE_TARGET: 'msix-direct',
  DESKTOP_INPUT_REVISION: 'c'.repeat(40), LEGAL_REPOSITORY_REVISION: 'e'.repeat(40),
  LEGAL_BINDINGS_REPOSITORY_REVISION: 'f'.repeat(40), LEGAL_BINDINGS_DIGEST: sha('bindings'),
  LEGAL_BINDINGS_PATH: 'compliance/cws/releases/2.0.7/legal-release-bindings.json',
};
const attestation = JSON.stringify({
  repository: env.GITHUB_REPOSITORY, commit_hash: source,
  artifact: { version, size_bytes: bytes.length, sha256: sha(bytes) },
});
const registration = JSON.stringify({
  assessment: {
    schema: 1, release_id: 'product-2.0.7-windows.13', targets: ['windows'], product, tree,
    issues: [], version, sequence: 13,
    previous: { version, source, zip: sha(bytes), sequence: 12, archive: sha(attestation) },
  },
  coordinates: Object.fromEntries(Object.entries(env).filter(([k]) => k.startsWith('LEGAL_'))
    .map(([k, v]) => [k.toLowerCase(), v])),
});
async function check({ tag = env.GITHUB_REF_NAME, zip = bytes, receipt = attestation,
  from = source, selected = tree, sequence = 13, inputs = registration } = {}) {
  const read = async (rev, path) => {
    assert.equal(rev, env.DESKTOP_INPUT_REVISION);
    if (path.endsWith('inputs.json')) return inputs;
    if (path.endsWith('attestation.json')) return receipt;
    return zip;
  };
  return publishedPackage({ ...env, GITHUB_REF_NAME: tag }, read, selected,
    { release_sequence: sequence }, { version, source_revision: from });
}
test('reuse binds both revisions, archive, tag and sequence', async () => {
  assert.equal((await check()).bytes, bytes);
  for (const mismatch of [{ tag: 'v2.0.7' }, { zip: Buffer.from('stale') }, { from: product },
    { selected: source }, { sequence: 12 }, { receipt: '{}' }]) {
    await assert.rejects(check(mismatch));
  }
});

test('a desktop comparison requires complete evidence and the same archived extension', async () => {
  const record = JSON.parse(registration);
  const topics = { 'build and delivery': { responsible: 'verified' } };
  Object.assign(record.assessment, {
    schema: 2, scope: [], decisions: [], package: null,
    impact: { schema: 2, verified_graph: true, topics },
  });
  const inputs = JSON.stringify(record);
  assert.equal((await check({ inputs })).bytes, bytes);
  for (const mismatch of [{ selected: source }, { sequence: 12 }, { zip: Buffer.from('new') }]) {
    await assert.rejects(check({ inputs, ...mismatch }));
  }
  for (const change of [
    { schema: 3 }, { decisions: ['pending'] }, { scope: ['extra'] }, { package: {} }, { issues: ['missing'] },
    ...[{ schema: 1 }, { verified_graph: false }, { topics: null }, { topics: [] },
      { topics: { delivery: { responsible: 'Product' } } }]
      .map((fields) => ({ impact: { ...record.assessment.impact, ...fields } })),
  ]) {
    const invalid = { ...record, assessment: { ...record.assessment, ...change } };
    await assert.rejects(check({ inputs: JSON.stringify(invalid) }));
  }
});
