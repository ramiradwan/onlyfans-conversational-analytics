import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { readFile, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { installationToken, fetchDocument, resolveApiBaseUrl, validateRevision, validateExpectedDigest }
  from '../release-retrieval/github-document.mjs';
import { resolveCredentials, assertProductRevision, resolveCoordinates, verifyDocumentBytes } from './verify.mjs';

export const sha = (bytes) => createHash('sha256').update(bytes).digest('hex');
export async function reader(env) {
  const subject = 'release evidence';
  const baseUrl = resolveApiBaseUrl(env, 'LEGAL_BINDINGS_API_BASE_URL');
  const credentials = resolveCredentials(env);
  const token = await installationToken(baseUrl, credentials, env, subject);
  return (fetchRevision, documentPath) => fetchDocument({
    baseUrl, credentials, token, documentPath, fetchRevision, subject, document: 'pinned release object',
  });
}

export function qualify(env, tree, version, bindings, projection) {
  const product = assertProductRevision(env);
  const c = resolveCoordinates(env);
  assert.match(version, /^\d+\.\d+\.\d+$/);
  assert.equal(c.documentPath, 'compliance/cws/releases/' + version + '/legal-release-bindings.json');
  assert.notEqual(c.sourceRevision, c.fetchRevision);
  verifyDocumentBytes(bindings, c);
  const projectionCommit = validateRevision('projection', env.LEGAL_PROJECTION_SOURCE_COMMIT);
  const projectionDigest = validateExpectedDigest('projection', env.LEGAL_PROJECTION_CANONICAL_SHA256);
  assert.equal(sha(projection), projectionDigest);
  const coordinates = {
    legal_bindings_digest: c.expectedDigest,
    legal_bindings_path: c.documentPath,
    legal_bindings_repository_revision: c.fetchRevision,
    legal_projection_canonical_sha256: projectionDigest,
    legal_projection_source_commit: projectionCommit,
    legal_repository_revision: c.sourceRevision,
  };
  const request = { coordinates, product, schema: 1, tree, version };
  assert.equal(sha(JSON.stringify(request)), env.REQUEST_DIGEST, 'input packet mismatch');
  return { request_digest: env.REQUEST_DIGEST, product, tree, version, qualification_only: true };
}

async function main(env) {
  const read = await reader(env);
  const commit = validateRevision('projection', env.LEGAL_PROJECTION_SOURCE_COMMIT);
  const projection = await read(commit, 'compliance/engineering/projection/legal-projection.json');
  const tree = execFileSync('git', ['rev-parse', 'HEAD^{tree}'], { encoding: 'utf8' }).trim();
  const { version } = JSON.parse(await readFile('extension/manifest.json', 'utf8'));
  const result = qualify(env, tree, version, await readFile(env.LEGAL_BINDINGS_DOCUMENT), projection);
  await writeFile(resolve(env.RUNNER_TEMP, 'verified-inputs.json'), JSON.stringify(result), { flag: 'wx' });
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main(process.env).catch(() => { console.error('Release input comparison failed'); process.exitCode = 1; });
}
