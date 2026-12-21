/** The same closed command is checked on receipt and when consent is applied. */
export interface CaptureCommand {
  operation_id: string;
  owner_scope: string;
  consent_epoch: string;
  action: 'pause' | 'resume';
  policy_revision: string;
}
export interface ControlIdentity {
  creator_account_id: string;
  pairing_id: string;
}

export function isControlId(value: unknown): value is string {
  return typeof value === 'string'
    && /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(value);
}

export function isCaptureCommand(value: unknown): value is CaptureCommand {
  return typeof value === 'object' && value !== null && Object.keys(value).length === 5
    && 'operation_id' in value && isControlId(value.operation_id)
    && 'owner_scope' in value && typeof value.owner_scope === 'string' && /^[0-9a-f]{64}$/.test(value.owner_scope)
    && 'consent_epoch' in value && isControlId(value.consent_epoch)
    && 'action' in value && (value.action === 'pause' || value.action === 'resume')
    && 'policy_revision' in value && typeof value.policy_revision === 'string' && /^[0-9]{1,10}$/.test(value.policy_revision);
}
