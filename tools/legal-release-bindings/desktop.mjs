import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { readFile, writeFile, appendFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { assertProductRevision, resolveCoordinates } from './verify.mjs';
import { reader, sha } from './handoff.mjs';
import { validateRevision, validateExpectedDigest } from '../release-retrieval/github-document.mjs';

export async function publishedPackage(env, read, tree, profile, released) {
  const product = assertProductRevision(env);
  const c = resolveCoordinates(env);
  const rev = validateRevision('desktop input revision', env.DESKTOP_INPUT_REVISION);
  const tag = 'v' + released.version + '-windows.' + profile.release_sequence;
  assert.match(tag, /^v\d+\.\d+\.\d+-windows\.[1-9]\d*$/);
  assert.equal(env.GITHUB_REF_NAME, tag);
  assert.equal(env.DESKTOP_RELEASE_TARGET, 'msix-direct');
  const registration = JSON.parse(await read(rev,
    'internal/legalops/updates/product-' + tag.slice(1) + '/inputs.json'));
  const { assessment: a, coordinates: pins } = registration;
  if (a.schema === 2) {
    assert.deepEqual(a.decisions, []);
    assert.deepEqual(a.scope, []);
    assert.equal(a.package, null);
    assert.equal(a.impact.schema, 2);
    assert.equal(a.impact.verified_graph, true);
    assert.ok(a.impact.topics && typeof a.impact.topics === 'object' && !Array.isArray(a.impact.topics));
    for (const topic of Object.values(a.impact.topics)) assert.equal(topic.responsible, 'verified');
  } else {
    assert.equal(a.schema, 1);
  }
  assert.equal(a.release_id, 'product-' + tag.slice(1));
  assert.deepEqual(a.targets, ['windows']);
  assert.deepEqual(a.issues, []);
  assert.equal(a.product, product);
  assert.equal(a.tree, tree);
  assert.equal(a.version, released.version);
  assert.equal(a.sequence, profile.release_sequence);
  assert.ok(a.sequence > a.previous.sequence);
  assert.equal(a.previous.version, released.version);
  assert.equal(a.previous.source, released.source_revision);
  assert.equal(pins.legal_bindings_path, c.documentPath);
  assert.equal(pins.legal_repository_revision, c.sourceRevision);
  assert.equal(pins.legal_bindings_digest, c.expectedDigest);
  assert.equal(pins.legal_bindings_repository_revision, c.fetchRevision);
  const archive = validateExpectedDigest('attestation', a.previous.archive);
  const path = 'compliance/engineering/releases/attestations/' + archive + '/';
  const raw = await read(rev, path + 'attestation.json');
  assert.equal(sha(raw), archive);
  const record = JSON.parse(raw);
  assert.equal(record.commit_hash, released.source_revision);
  assert.equal(record.repository, env.GITHUB_REPOSITORY);
  assert.equal(record.artifact.version, released.version);
  assert.equal(record.artifact.sha256, a.previous.zip);
  const bytes = await read(rev, path + 'artifact.bin');
  assert.equal(sha(bytes), a.previous.zip);
  assert.equal(bytes.length, record.artifact.size_bytes);
  return { bytes, sha256: a.previous.zip, version: released.version, source: released.source_revision };
}

async function main(env) {
  const load = async (path) => JSON.parse(await readFile(path, 'utf8'));
  const result = await publishedPackage(env, await reader(env),
    execFileSync('git', ['rev-parse', 'HEAD^{tree}'], { encoding: 'utf8' }).trim(),
    await load('packaging/msix/profiles/production-direct.json'), await load('extension/released-package.json'));
  const file = join(dirname(env.LEGAL_BINDINGS_DOCUMENT), 'published.zip');
  await writeFile(file, result.bytes, { flag: 'wx' });
  await appendFile(env.GITHUB_ENV, [
    'PUBLISHED_AGENT_ZIP=' + file, 'PUBLISHED_AGENT_DIGEST=' + result.sha256,
    'PUBLISHED_AGENT_VERSION=' + result.version, 'PUBLISHED_AGENT_SOURCE=' + result.source, '',
  ].join('\n'));
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main(process.env).catch(() => { console.error('Published extension evidence did not match'); process.exitCode = 1; });
}
