import {
  PREVIEW_MESSAGE_TYPE,
  PREVIEW_PROTOCOL_VERSION,
  PROVISIONING_IDENTITY_MESSAGE_TYPE,
  PROVISIONING_IDENTITY_RESET_TYPE,
  PROVISIONING_IDENTITY_VERSION,
  type CaptureEnvelope,
  type CaptureMode,
  type PreviewEnvelope,
  type PreviewObservation,
  type ProvisioningIdentityEnvelope,
} from './envelopes.mts';
import { identifier } from './normalization.mts';
import { profileLabels, type ProfileLabels } from './profile-labels.mts';
import { isRecord } from '../contracts/values.mts';

type PageMessage = CaptureEnvelope | PreviewEnvelope | ProvisioningIdentityEnvelope;
type IdentityResult = {
  accountId: string | null;
  confirmed: boolean;
  labels?: ProfileLabels;
  captureGeneration?: number;
};

export interface Ownership {
  readonly creatorPlatformUserId: string | null;
  readonly pageEpoch: string;
  readonly previewGeneration: number;
  readonly captureGeneration: number;
  readonly forwarding: boolean;
}

// One instance belongs to one document. Reads may complete after a mode change,
// a pause, or a switch to another account. Only their original owner may emit.
export function createPageIdentity(initialMode: CaptureMode, post: (message: PageMessage) => void) {
  let mode = initialMode;
  let active = true;
  let forwarding = false;
  let captureGeneration = 0;
  let creatorPlatformUserId: string | null = null;
  let creatorLabels: ProfileLabels = {};
  let lastConfirmedCreatorId: string | null = null;
  let socketAccountGeneration = 0;
  let previewCreatorId: string | null = null;
  let previewGeneration = 0;
  const pendingPreview: PreviewObservation[] = [];
  let pageEpoch = crypto.randomUUID();
  let identityRequestSequence = 0;
  const pendingIdentityReads = new Set<number>();
  let deferredIdentity: IdentityResult | null = null;

  function postPageMessage(message: PageMessage) {
    if (active && forwarding) post(message);
  }

  function postPreview(observation: PreviewObservation | null,
    ownership: Pick<Ownership, 'captureGeneration' | 'previewGeneration'>) {
    if (!forwarding || ownership.captureGeneration !== captureGeneration) return;
    if (observation === null) return;
    if (ownership.previewGeneration !== previewGeneration) return;
    if (previewCreatorId === null) {
      // Retain only bounded, reduced metadata while the page's own identity read completes.
      if (pendingPreview.length < 1000) pendingPreview.push(observation);
      return;
    }
    postPageMessage({
      type: PREVIEW_MESSAGE_TYPE,
      version: PREVIEW_PROTOCOL_VERSION,
      observation: { ...observation, creator_id: previewCreatorId },
    });
  }

  function postProvisioningIdentity(authenticatedProfile: (ProfileLabels & { creator_account_id: string }) | null) {
    if (!['identity', 'full'].includes(mode)) return;
    postPageMessage({
      type: PROVISIONING_IDENTITY_MESSAGE_TYPE,
      version: PROVISIONING_IDENTITY_VERSION,
      page_epoch: pageEpoch,
      authenticated_profile: authenticatedProfile,
    });
  }

  function requestOwnership(): Ownership {
    return Object.freeze({
      creatorPlatformUserId,
      pageEpoch,
      previewGeneration,
      captureGeneration,
      forwarding,
    });
  }

  function currentCapture(ownership: Ownership) {
    return active && forwarding && ownership.forwarding && ownership.captureGeneration === captureGeneration;
  }

  function conflictingIdentity() {
    return deferredIdentity !== null && creatorPlatformUserId !== null
      && deferredIdentity.accountId !== creatorPlatformUserId;
  }

  function canReadMessages(ownership: Ownership) {
    if (!currentCapture(ownership) || conflictingIdentity()) return false;
    // Preview may receive the first counts before the initial account response.
    if (mode === 'preview') return ownership.previewGeneration === previewGeneration;
    return mode === 'full' && creatorPlatformUserId !== null
      && ownership.creatorPlatformUserId === creatorPlatformUserId && ownership.pageEpoch === pageEpoch;
  }

  function replaceCreatorIdentity(nextId: string | null, confirmed: boolean, labels: unknown = {}) {
    const normalized = typeof nextId === 'string' && nextId.length <= 200 ? nextId : null;
    creatorLabels = normalized === null || !confirmed ? {} : profileLabels(labels);
    if (confirmed) {
      if (normalized === null || (lastConfirmedCreatorId !== null && normalized !== lastConfirmedCreatorId)) {
        socketAccountGeneration += 1;
      }
      lastConfirmedCreatorId = normalized;
    }
    if (normalized === null || (previewCreatorId !== null && normalized !== previewCreatorId)) {
      previewGeneration += 1;
      pendingPreview.length = 0;
    }
    previewCreatorId = normalized;
    if (normalized !== null) {
      for (const observation of pendingPreview.splice(0)) postPreview(observation, { previewGeneration, captureGeneration });
    }
    if (normalized !== creatorPlatformUserId) {
      creatorPlatformUserId = normalized;
      pageEpoch = crypto.randomUUID();
    }
    if (!confirmed && ['identity', 'full'].includes(mode)) {
      // Unknown document state fences capture without asserting account sign-out.
      postPageMessage({ type: PROVISIONING_IDENTITY_RESET_TYPE,
        version: PROVISIONING_IDENTITY_VERSION, page_epoch: pageEpoch });
    } else if (confirmed) {
      postProvisioningIdentity(normalized === null ? null : { creator_account_id: normalized, ...creatorLabels });
    }
  }

  function withdrawIdentity() {
    cancelIdentityReads();
    socketAccountGeneration += 1;
    pageEpoch = crypto.randomUUID();
    replaceCreatorIdentity(null, false);
  }

  function cancelIdentityReads() {
    pendingIdentityReads.clear();
    deferredIdentity = null;
  }

  function currentIdentityRead(sequence: number | null): sequence is number {
    return active && sequence !== null && pendingIdentityReads.has(sequence);
  }

  // Only the latest issued result wins. A 400 has no result, so keep the
  // most recent earlier outcome until all newer requests have answered.
  function finishIdentityRead(sequence: number, result: IdentityResult | null) {
    pendingIdentityReads.delete(sequence);
    if (result) {
      for (const older of pendingIdentityReads) {
        if (older > sequence) break;
        pendingIdentityReads.delete(older);
      }
      deferredIdentity = result;
    }
    if (pendingIdentityReads.size || !deferredIdentity) return;
    const outcome = deferredIdentity;
    deferredIdentity = null;
    replaceCreatorIdentity(outcome.accountId, outcome.confirmed,
      outcome.captureGeneration === captureGeneration ? outcome.labels : {});
  }

  function updateCreatorIdentity(pathname: string, body: unknown, requestSequence: number | null, ownership: Ownership) {
    if (!currentIdentityRead(requestSequence)) return;
    const candidate = /^\/api2\/v2\/users\/me\/?$/.test(pathname) ? body : isRecord(body) ? body.user : null;
    const profile = isRecord(candidate) ? candidate : null;
    const accountId = identifier(profile?.id);
    // Account switches still matter while paused. Only an uninterrupted Full setup or Full read owns labels.
    const labels = mode !== 'preview' && currentCapture(ownership)
      ? profileLabels({ display_name: profile?.name, username: profile?.username }) : {};
    finishIdentityRead(requestSequence, { accountId, confirmed: accountId !== null, labels, captureGeneration });
  }

  function failIdentity(sequence: number | null, status?: number) {
    if (!currentIdentityRead(sequence)) return;
    finishIdentityRead(sequence, status === 400 ? null : { accountId: null, confirmed: status === 401 || status === 403 });
  }

  function refreshIdentity() {
    // A readiness probe before the profile response is not evidence of sign-out.
    if (forwarding && creatorPlatformUserId !== null) {
      postProvisioningIdentity({ creator_account_id: creatorPlatformUserId, ...creatorLabels });
    } else if (forwarding && lastConfirmedCreatorId !== null) {
      postPageMessage({ type: PROVISIONING_IDENTITY_RESET_TYPE,
        version: PROVISIONING_IDENTITY_VERSION, page_epoch: pageEpoch });
    }
  }

  function bindSocket() {
    const generation = socketAccountGeneration;
    let socketCreatorId = creatorPlatformUserId;
    return () => {
      if (!active || !forwarding || mode === 'identity' || generation !== socketAccountGeneration || conflictingIdentity()) return null;
      const currentCreator = mode === 'preview' ? previewCreatorId : creatorPlatformUserId;
      if (currentCreator === null && mode === 'full') return null;
      if (currentCreator !== null) {
        // A connection opened before the first identity may bind once.
        // Confirmed sign-out or a switch permanently retires its generation.
        socketCreatorId ??= currentCreator;
        if (socketCreatorId !== currentCreator) return null;
      }
      return { ownership: requestOwnership(), socketCreatorId };
    };
  }

  function pause() {
    forwarding = false;
    creatorLabels = {};
    captureGeneration += 1;
    previewGeneration += 1;
    pendingPreview.length = 0;
  }

  return {
    get active() { return active; },
    get mode() { return mode; },
    get forwarding() { return forwarding; },
    get previewCreatorId() { return previewCreatorId; },
    startIdentityRead() {
      pendingIdentityReads.add(++identityRequestSequence);
      return identityRequestSequence;
    },
    currentIdentityRead,
    requestOwnership,
    canReadMessages,
    postPageMessage,
    postPreview,
    updateCreatorIdentity,
    failIdentity,
    withdrawIdentity,
    refreshIdentity,
    bindSocket,
    pause,
    resume() { forwarding = active; },
    configure(nextMode: CaptureMode) {
      if (!active || mode === nextMode) return;
      pause();
      cancelIdentityReads();
      mode = nextMode;
    },
    reset() {
      pause();
      cancelIdentityReads();
      socketAccountGeneration += 1;
      creatorPlatformUserId = null;
      previewCreatorId = null;
      lastConfirmedCreatorId = null;
      pageEpoch = crypto.randomUUID();
    },
    stop() {
      pause();
      cancelIdentityReads();
      active = false;
      previewCreatorId = null;
    },
  };
}

export type PageIdentity = ReturnType<typeof createPageIdentity>;
