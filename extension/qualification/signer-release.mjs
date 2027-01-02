import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile, realpath } from 'node:fs/promises';
import path from 'node:path';
import { gunzipSync } from 'fflate';

// Reviewed GitHub release coordinates. Updating a lockfile alone must not authorize
// different archive bytes, even when the package keeps the same version string.
export const SIGNER_RELEASE = Object.freeze({
  package: 'local-authenticated-read-connector',
  version: '0.7.0-rc.1',
  repository: 'ramiradwan/local-of-signer',
  tag: 'v0.7.0-rc.1',
  release_id: 506993543,
  asset_id: 986328847,
  archive: 'local-authenticated-read-connector-0.7.0-rc.1.tgz',
  sha256: '04ba3bb0a3d3b7d2324f625004a903c1c3afb7cc096acbc6fb3b3aa712b11f51',
  source_revision: '34e7a5c379038066d26ba7ea9109f2e91076483e',
  source_tree: '608486258a2bba00bdf3ec67f13c2cfb9e537902',
});

export function auditSignerArchive(bytes) {
  assert.equal(createHash('sha256').update(bytes).digest('hex'), SIGNER_RELEASE.sha256,
    'signer archive differs from the reviewed release');
}

// This parser accepts only the already digest-verified release, whose npm tar
// contains regular files. It is not a general archive extraction facility.
export function signerReleaseFiles(archiveBytes) {
  auditSignerArchive(archiveBytes);
  const tar = gunzipSync(archiveBytes);
  const files = new Map();
  const field = (offset, length) => Buffer.from(tar.subarray(offset, offset + length))
    .toString('utf8').split('\0')[0];
  for (let offset = 0; offset + 512 <= tar.length;) {
    if (tar.subarray(offset, offset + 512).every((byte) => byte === 0)) break;
    const prefix = field(offset + 345, 155);
    const name = `${prefix ? `${prefix}/` : ''}${field(offset, 100)}`;
    assert.match(name, /^package\//);
    const relative = name.slice('package/'.length);
    assert.ok(relative && !relative.includes('\\') && !relative.split('/').some((part) => !part || part === '..' || part === '.'));
    assert.equal(field(offset + 156, 1), '0', 'reviewed signer archive contains a non-regular entry');
    const sizeField = field(offset + 124, 12).trim();
    assert.match(sizeField, /^[0-7]+$/);
    const size = Number.parseInt(sizeField, 8);
    assert.ok(Number.isSafeInteger(size) && offset + 512 + size <= tar.length);
    assert.equal(files.has(relative), false);
    files.set(relative, Buffer.from(tar.subarray(offset + 512, offset + 512 + size)));
    offset += 512 + Math.ceil(size / 512) * 512;
  }
  assert.ok(files.has('package.json') && files.has('src/signing/index.js') && files.has('LICENSE'));
  return files;
}

export async function auditInstalledSigner({ files, root, entry }) {
  assert.equal(await realpath(entry), await realpath(path.join(root, 'src/signing/index.js')),
    'public browser-signing export differs from the reviewed entry');
  for (const [name, expected] of files) {
    const actual = await readFile(path.join(root, name));
    assert.equal(Buffer.compare(actual, expected), 0, `installed signer differs from the reviewed archive: ${name}`);
  }
}

export function auditSignerMetadata(metadata) {
  assert.equal(metadata.signer, `${SIGNER_RELEASE.package}@${SIGNER_RELEASE.version}`);
  assert.equal(metadata.signer_tarball, `sha256:${SIGNER_RELEASE.sha256}`);
  assert.deepEqual(metadata.signer_release, SIGNER_RELEASE);
}
