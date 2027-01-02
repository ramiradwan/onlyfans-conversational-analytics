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
/** What the page last heard about the account. Without a time it waits for an answer. */
type Heard = { confirmed: boolean; at?: number | undefined; refused?: true };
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
  let lastNamedCreatorId: string | null = null;
  let heard: Heard | null = null;
  let socketAccountGeneration = 0;
  let previewCreatorId: string | null = null;
  let previewGeneration = 0;
  const pendingPreview: PreviewObservation[] = [];
  let pageEpoch = crypto.randomUUID();
  let identityRequestSequence = 0;
  const pendingIdentityReads = new Map<number, number>(); // When each was sent.
  let deferredIdentity: IdentityResult & Heard | null = null;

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

  /** Repeats what the page last heard, with the time of that answer. */
  function postIdentity() {
    if (!heard || !['identity', 'full'].includes(mode)) return;
    const answer: Omit<ProvisioningIdentityEnvelope, 'type' | 'authenticated_profile'> = {
      version: PROVISIONING_IDENTITY_VERSION,
      page_epoch: pageEpoch,
      answered_at: heard.at,
      ...(creatorPlatformUserId === null && lastNamedCreatorId !== null ? { prior_account_id: lastNamedCreatorId } : {}),
    };
    // Unknown document state fences capture without asserting account sign-out.
    postPageMessage(heard.confirmed ? { type: PROVISIONING_IDENTITY_MESSAGE_TYPE, ...answer,
      authenticated_profile: creatorPlatformUserId === null ? null
        : { creator_account_id: creatorPlatformUserId, ...creatorLabels } }
      : { type: PROVISIONING_IDENTITY_RESET_TYPE, ...answer, ...(heard.refused ? { signed_out: true } : {}) });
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

  function replaceCreatorIdentity(nextId: string | null, next: Heard | null, labels: unknown = {}) {
    const confirmed = next?.confirmed === true;
    const normalized = typeof nextId === 'string' && nextId.length <= 200 ? nextId : null;
    creatorLabels = normalized === null || !confirmed ? {} : profileLabels(labels);
    if (confirmed) {
      if (normalized === null || (lastConfirmedCreatorId !== null && normalized !== lastConfirmedCreatorId)) {
        socketAccountGeneration += 1;
      }
      lastConfirmedCreatorId = normalized;
      lastNamedCreatorId = normalized ?? lastNamedCreatorId;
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
    heard = next;
    postIdentity();
  }

  function withdrawIdentity(next: Heard | null) {
    deferredIdentity = null;
    socketAccountGeneration += 1;
    pageEpoch = crypto.randomUUID();
    replaceCreatorIdentity(null, next);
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
    const sentAt = pendingIdentityReads.get(sequence);
    pendingIdentityReads.delete(sequence);
    if (result) {
      for (const older of pendingIdentityReads.keys()) {
        if (older > sequence) break;
        pendingIdentityReads.delete(older);
      }
      deferredIdentity = { ...result, at: result.accountId === null ? Date.now() : sentAt };
    }
    if (pendingIdentityReads.size || !deferredIdentity) return;
    const outcome = deferredIdentity;
    deferredIdentity = null;
    replaceCreatorIdentity(outcome.accountId, { confirmed: outcome.confirmed, at: outcome.at },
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
      pendingIdentityReads.set(++identityRequestSequence, Date.now());
      return identityRequestSequence;
    },
    currentIdentityRead,
    requestOwnership,
    canReadMessages,
    postPageMessage,
    postPreview,
    updateCreatorIdentity,
    failIdentity,
    /** The site refused the session. */
    withdrawIdentity() {
      pendingIdentityReads.clear();
      withdrawIdentity({ confirmed: false, at: Date.now(), refused: true });
    },
    /** A name the page heard before no longer counts, and the page waits for the next one. An
     * answer that is still on its way to a preloaded page is as new as any other. */
    awaitIdentity(readsStillCount = false) {
      if (!readsStillCount) pendingIdentityReads.clear();
      withdrawIdentity(creatorPlatformUserId === null ? heard : { confirmed: false });
    },
    // A page that has heard nothing yet says nothing. That isn't a sign-out.
    refreshIdentity: postIdentity,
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
      lastNamedCreatorId = null;
      heard = null;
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
