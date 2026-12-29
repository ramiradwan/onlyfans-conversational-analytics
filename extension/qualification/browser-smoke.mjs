import assert from 'node:assert/strict';

export const SMOKE_BROWSERS = Object.freeze({ minimum: 'chromium', current: 'chromium', edge: 'edge' });

// Edge's CDP product can report Chrome. Keep the actual Edge version token
// without writing a machine's complete user agent to the report.
export function browserIdentity({ product, userAgent }) {
  const edge = /\bEdg\/[\d.]+/.exec(userAgent)?.[0];
  const version = edge ?? product;
  const match = /^(Edg|(?:Headless)?(?:Chrome|Chromium))\/(\d+)(?:\.\d+)*$/.exec(version);
  assert.ok(match, 'unrecognized browser product');
  return { family: match[1] === 'Edg' ? 'edge' : 'chromium', major: Number(match[2]), product: version };
}

export function checkSmokeBrowser(label, identity) {
  assert.ok(Object.hasOwn(SMOKE_BROWSERS, label));
  assert.equal(identity.family, SMOKE_BROWSERS[label], 'browser family does not match the requested run');
  if (label === 'minimum') assert.equal(identity.major, 138);
  else assert.ok(Number.isSafeInteger(identity.major) && identity.major > 138, 'current browser must be newer than the minimum');
}

export function checkSmokeResults(browsers, { artifactDigest, sourceRevision, extensionId }) {
  assert.match(sourceRevision, /^[0-9a-f]{40}$/);
  assert.deepEqual(Object.keys(browsers).sort(), Object.keys(SMOKE_BROWSERS).sort());
  for (const [label, result] of Object.entries(browsers)) {
    assert.equal(result.label, label);
    const identity = browserIdentity({ product: result.product });
    checkSmokeBrowser(label, identity);
    assert.equal(result.family, identity.family);
    assert.equal(result.major, identity.major);
    assert.equal(result.minimum_chrome_version, '138');
    assert.equal(result.installation, 'unpacked');
    assert.equal(result.permission_prompt, 'synthetic');
    assert.equal(result.artifact_sha256, artifactDigest);
    assert.equal(result.source_revision, sourceRevision);
    assert.equal(result.extension_id, extensionId);
    assert.equal(result.result, 'passed');
    const required = [
      'toolbar_listener_registered', label === 'current' ? 'toolbar_opens_setup' : 'options_opens_setup',
      'fresh_install_off', 'legal_ui_choices', 'no_http_during_setup_actions', 'delete_reaccept_same_worker',
      'decline_preview', 'enable_preview', 'synthetic_message', 'worker_restart_preserves_preview', 'delete_preview',
    ];
    if (label === 'edge') required.push('worker_restart_preserves_draft');
    assert.deepEqual([...result.scenarios].sort(), required.sort(), 'incomplete or unexpected smoke scenarios');
  }
}
