// A desktop request applies only to the owner's currently reported consent.
// Neither HTTP admission nor an unrelated change of mode confirms completion.
export function captureCommand(browser, action, operationId) {
  const control = browser?.capture_control;
  if (!browser?.capture_control_supported || !control || control.capture !== browser.capture) return null;
  if (action === 'resume' && browser.legal_review_required) return null;
  if (control.capture !== (action === 'pause' ? 'active' : 'paused')) return null;
  const { owner_scope, consent_epoch, policy_revision } = control;
  return { action, operation_id: operationId, owner_scope, consent_epoch, policy_revision };
}

export function appliedCaptureReceipt(browser, command) {
  const control = browser?.capture_control;
  const receipt = control?.receipt;
  return browser?.capture === (command.action === 'pause' ? 'paused' : 'active')
    && control?.capture === browser.capture
    && control.owner_scope === command.owner_scope
    && control.policy_revision === command.policy_revision
    && control.consent_epoch !== command.consent_epoch
    && receipt?.operation_id === command.operation_id
    && receipt.action === command.action
    && receipt.previous_consent_epoch === command.consent_epoch
    && receipt.outcome === 'applied';
}
