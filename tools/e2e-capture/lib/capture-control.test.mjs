import assert from 'node:assert/strict';
import test from 'node:test';
import { captureCommand, appliedCaptureReceipt } from './capture-control.mjs';

const scope = { owner_scope: 'a'.repeat(64), policy_revision: '2', consent_epoch: 'before' };
const report = (capture, extra = {}) => ({
  capture, capture_control_supported: true,
  capture_control: { ...scope, capture, receipt: null, ...extra },
});

for (const [action, before, after] of [['pause', 'active', 'paused'], ['resume', 'paused', 'active']]) {
  test(`${action} needs synchronized ownership and the receipt for this operation`, () => {
    const current = report(before);
    for (const browser of [null, { capture: before }, { ...current, capture_control: null },
      { ...current, capture: after }, report(after)]) {
      assert.equal(captureCommand(browser, action, 'operation'), null);
    }
    const command = captureCommand(current, action, 'operation');
    assert.deepEqual(command, { ...scope, action, operation_id: 'operation' });
    const receipt = { operation_id: 'operation', action, previous_consent_epoch: 'before', outcome: 'applied' };
    const accepted = { receipt, consent_epoch: 'after' };
    assert.equal(appliedCaptureReceipt(report(after, accepted), command), true);
    for (const override of [{ consent_epoch: 'before' }, { owner_scope: 'retired' },
      { policy_revision: '3' }, { receipt: null }, { receipt: { ...receipt, outcome: 'refused' } },
      { receipt: { ...receipt, operation_id: 'another' } }, { receipt: { ...receipt, previous_consent_epoch: 'older' } }]) {
      assert.equal(appliedCaptureReceipt(report(after, { ...accepted, ...override }), command), false);
    }
    assert.equal(appliedCaptureReceipt(null, command), false);
  });
}

test('resume cannot skip a required review', () => {
  assert.equal(captureCommand({ ...report('paused'), legal_review_required: true }, 'resume', 'operation'), null);
});
