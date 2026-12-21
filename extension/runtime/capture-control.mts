import { isRecord } from '../contracts/values.mts';
import {
  isCaptureCommand, type CaptureCommand, type ControlIdentity,
} from '../contracts/capture-control.mts';
import {
  CONSENT_STORAGE_KEY, CONSENT_POLICY_REVISION, fullCaptureMode, isConsentState, isUuid,
} from './consent-state.mts';

export const CAPTURE_RECEIPT_KEY = 'ofca_capture_receipt_v1';

interface CaptureReceipt {
  operation_id: string;
  action: CaptureCommand['action'];
  previous_consent_epoch: string;
  outcome: 'applied' | 'refused';
}
export interface CaptureControlStatus {
  owner_scope: string;
  consent_epoch: string;
  policy_revision: string;
  capture: 'active' | 'paused';
  receipt: CaptureReceipt | null;
}

async function captureOwner(identity: ControlIdentity) {
  if (typeof identity?.creator_account_id !== 'string' || !identity.creator_account_id
    || typeof identity?.pairing_id !== 'string' || !identity.pairing_id) throw new Error('capture_owner_unavailable');
  const bytes = new TextEncoder().encode(JSON.stringify([identity.creator_account_id, identity.pairing_id]));
  return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)), n => n.toString(16).padStart(2, '0')).join('');
}

function confirmedReceipt(candidate: unknown, owner: string, epoch: string, capture: CaptureControlStatus['capture']): CaptureReceipt | null {
  if (!isRecord(candidate) || candidate.owner !== owner || candidate.policy_revision !== CONSENT_POLICY_REVISION
    || candidate.result_consent_epoch !== epoch || !isUuid(candidate.operation_id) || !isUuid(candidate.previous_consent_epoch)
    || (candidate.action !== 'pause' && candidate.action !== 'resume')) return null;
  const { operation_id, action, previous_consent_epoch, outcome } = candidate;
  if (outcome === 'applied') {
    if (previous_consent_epoch === epoch || capture !== (action === 'pause' ? 'paused' : 'active')) return null;
  } else if (outcome !== 'refused' || previous_consent_epoch !== epoch) return null;
  return { operation_id, action, previous_consent_epoch, outcome };
}

// The candidate precedes consent on disk. A matching durable epoch and a live
// owner are required before the companion can receive confirmation.
export class CaptureControl {
  private readonly storage: chrome.storage.StorageArea;
  private readonly currentEpoch: () => string | null;

  constructor(storage: chrome.storage.StorageArea, currentEpoch: () => string | null) {
    this.storage = storage;
    this.currentEpoch = currentEpoch;
  }

  async status(identity: ControlIdentity): Promise<CaptureControlStatus | null> {
    const owner = await captureOwner(identity);
    const stored = await this.storage.get([CONSENT_STORAGE_KEY, CAPTURE_RECEIPT_KEY]);
    const consent: unknown = stored[CONSENT_STORAGE_KEY];
    if (!isConsentState(consent) || consent.policy_revision !== CONSENT_POLICY_REVISION
      || consent.consent_epoch !== this.currentEpoch()) return null;
    const capture = fullCaptureMode(consent);
    if (!capture) return null;
    const receipt = confirmedReceipt(stored[CAPTURE_RECEIPT_KEY], owner, consent.consent_epoch, capture);
    return { owner_scope: owner, consent_epoch: consent.consent_epoch, policy_revision: consent.policy_revision, capture, receipt };
  }

  async apply(command: unknown, identity: ControlIdentity, guard: () => void, controls: {
    initialize: () => Promise<unknown>;
    serialize: (work: () => Promise<void>) => Promise<void>;
    invalidate: () => number;
    transition: (command: CaptureCommand, generation: number) => Promise<unknown>;
    isCurrent: (generation: number) => boolean;
    changed: () => void;
  }) {
    if (!isCaptureCommand(command) || command.policy_revision !== CONSENT_POLICY_REVISION || typeof guard !== 'function') return;
    await controls.initialize();
    return controls.serialize(async () => {
      guard();
      const status = await this.status(identity);
      guard();
      if (!status || command.owner_scope !== status.owner_scope || status.consent_epoch !== command.consent_epoch
        || status.policy_revision !== command.policy_revision
        || status.capture !== (command.action === 'pause' ? 'active' : 'paused')
        || status.receipt?.operation_id === command.operation_id) return;
      const generation = controls.invalidate();
      try {
        await controls.transition(command, generation);
      } catch (error) {
        // Only explicit authorization and permission refusals have a known outcome.
        if (isRecord(error) && error.code === 'capture_control_refused' && controls.isCurrent(generation)
          && this.currentEpoch() === command.consent_epoch) {
          await this.writeCandidate(command, command.consent_epoch, 'refused');
          controls.changed();
        }
        throw error;
      }
    });
  }

  writeCandidate(command: CaptureCommand, resultEpoch: string, outcome: CaptureReceipt['outcome']) {
    return this.storage.set({ [CAPTURE_RECEIPT_KEY]: {
      owner: command.owner_scope, operation_id: command.operation_id, action: command.action,
      policy_revision: command.policy_revision, previous_consent_epoch: command.consent_epoch,
      result_consent_epoch: resultEpoch, outcome,
    } });
  }
}
