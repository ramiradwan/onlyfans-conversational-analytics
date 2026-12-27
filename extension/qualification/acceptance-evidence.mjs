import assert from 'node:assert/strict';

export const RELEASE_SCENARIOS = Object.freeze([
  'account_document_switch_and_delayed_capture',
  'disclosure_change_and_reacceptance',
  'interrupted_deletion_and_same_worker_reactivation',
  'suspension_during_startup_and_write',
  'lost_ack_offline_retry_and_queue_limits',
  'native_permission_removal_and_restoration',
  'authenticated_noise_pairing_and_failure_deadlines',
  'hostile_listener_and_ambient_credential_isolation',
  'paired_worker_reconstruction_and_revocation',
  'fresh_install_companion_unavailable',
  'scoped_live_history_deduplication_and_reconstruction',
]);

// The unpacked ZIP has a single identity. Installed copies must match their
// respective stores, even when both browsers report the same major version.
export function validateAcceptanceEvidence(evidence, {
  artifactDigest, sourceRevision, currentMajor, edgeMajor, storeExtensions,
}) {
  for (const major of [currentMajor, edgeMajor]) {
    assert.ok(Number.isSafeInteger(major) && major > 132, 'current browser must be newer than the minimum');
  }
  assert.equal(evidence?.schema, 'ofca-extension-release-acceptance/v3');
  assert.equal(evidence.artifact_sha256, artifactDigest, 'acceptance evidence is for a different ZIP');
  assert.equal(evidence.source_revision, sourceRevision, 'acceptance evidence is for a different revision');
  assert.equal(evidence.companion_transport, 'ws://127.0.0.1:17871/ws/agent');
  assert.equal(evidence.cryptographic_session, 'Noise_KK_25519_ChaChaPoly_SHA256');
  assert.equal(evidence.pairing, 'verified_grants_and_comparison');
  assert.equal(evidence.ambient_credentials, 'absent');
  assert.equal(evidence.authentication, 'verified');
  assert.equal(evidence.permission_prompt, 'native');
  assert.equal(evidence.bypasses_used, false, 'release qualification cannot use bypasses');
  assert.ok(typeof evidence.companion_version === 'string' && evidence.companion_version.length > 0);
  assert.ok(typeof evidence.tester === 'string' && evidence.tester.trim().length > 0);
  assert.ok(Number.isFinite(Date.parse(evidence.performed_at)));
  const matrix = [['chrome', 132], ['chrome', currentMajor], ['edge', edgeMajor]];
  assert.equal(evidence.browsers?.length, matrix.length, 'acceptance requires all three store runs');
  for (const [family, major] of matrix) {
    const matches = evidence.browsers.filter(entry => entry.family === family && entry.major === major);
    assert.equal(matches.length, 1, `missing or duplicate native ${family} ${major} acceptance evidence`);
    const [browser] = matches;
    // The native prompt, ZIP and revision apply to the entire run. A browser
    // entry cannot override them with a synthetic result or a different build.
    assert.deepEqual(Object.keys(browser).sort(), ['extension_id', 'family', 'installation', 'major', 'scenarios']);
    assert.equal(browser.installation, 'store');
    assert.match(browser.extension_id, /^[a-p]{32}$/);
    assert.equal(storeExtensions[browser.extension_id], family, 'wrong store identity');
    for (const scenario of RELEASE_SCENARIOS) {
      const records = browser.scenarios.filter(entry => entry.id === scenario);
      assert.equal(records.length, 1, `missing or duplicate ${scenario} evidence for ${family} ${major}`);
      assert.equal(records[0].result, 'passed', `${scenario} has not passed`);
      assert.ok(typeof records[0].evidence === 'string' && records[0].evidence.trim().length > 0,
        `${scenario} needs an evidence reference`);
    }
    assert.equal(browser.scenarios.length, RELEASE_SCENARIOS.length, 'unexpected acceptance scenario');
  }
  return structuredClone(evidence);
}
