import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';

// Approved customer-render sections; surrounding UI controls are separately qualified.
const ACTIVATION_DISCLOSURES = {
  preview: 'c15c0ed8de0ba369905cb9eefa7f44b63755b022f2d37493b24743b310af6fb7',
  full: 'e3e12b5a791757b07e04933b96490189066acff699420d277a79b646b058a311',
  'preview-details': '2ae9d12193a087e0391ca475c99797635554cb1eec05b7c379c4d98e1fa35a72',
  'full-details': '28cb6808832f92a1ad3b90ad1b2de7e5d6c0fd32c04b83f1942fa839f23038a9',
  'common-details': '1f5a06cb6820f08b55ced8a1b6f2d44c54bf9838ed97c12ee71b069c89bf2698',
};
const MODE_REVIEW_SHA256 = 'df4d9f7c469027e936f0f1a80eefebf8b039abeddf9d02df21a871a75e16ad4c';

export function auditActivationDisclosures(html) {
  for (const [name, digest] of Object.entries(ACTIVATION_DISCLOSURES)) {
    const sections = [...html.matchAll(new RegExp(`data-approved-copy="${name}">\\n([\\s\\S]*?)</div>`, 'g'))];
    assert.equal(sections.length, 1, `expected one ${name} disclosure`);
    assert.equal(createHash('sha256').update(sections[0][1]).digest('hex'), digest,
      `${name} disclosure differs from the approved rendering`);
  }
  const reviews = [...html.matchAll(/<section id="mode-choice"[\s\S]*?<\/section>/g)];
  assert.equal(reviews.length, 1, 'expected one mode review');
  assert.equal(createHash('sha256').update(reviews[0][0]).digest('hex'), MODE_REVIEW_SHA256,
    'mode review differs from the reviewed composition');
}

// Read generated declarations strictly as data. Never evaluate a candidate bundle.
export function extractStringConstant(source, name) {
  assert.match(name, /^[A-Z][A-Z0-9_]+$/);
  const declarations = [...source.matchAll(new RegExp(`\\b(?:const|let|var)\\s+${name}\\s*=`, 'g'))];
  assert.equal(declarations.length, 1, `expected one ${name} declaration`);
  const literals = [...source.matchAll(new RegExp(`^[ \\t]*(?:export )?(?:const|let|var) ${name} = ("(?:[^"\\\\\\r\\n]|\\\\.)*");[ \\t]*$`, 'gm'))];
  assert.equal(literals.length, 1, `expected a literal ${name} declaration`);
  return JSON.parse(literals[0][1]);
}

export function auditLegalBindingLiterals(source, { canonical, digest }) {
  const encoded = extractStringConstant(source, 'LEGAL_RELEASE_BINDINGS_B64');
  const recorded = extractStringConstant(source, 'LEGAL_RELEASE_BINDINGS_SHA256');
  const bytes = Buffer.from(encoded, 'base64');
  assert.equal(bytes.toString('base64'), encoded, 'Legal binding encoding is not canonical');
  assert.equal(new TextDecoder('utf-8', { fatal: true }).decode(bytes), canonical, 'runtime Legal bindings differ from release input');
  assert.equal(createHash('sha256').update(bytes).digest('hex'), digest);
  assert.equal(recorded, digest, 'runtime Legal binding digest differs from release input');
}
