import {
  isFullReviewIntent, isSameWorkspaceScope,
  type DraftScope, type FullReviewIntent,
} from '../contracts/workspace.mts';

// Only the last consumed request lives in the tab. The worker stores the draft.
export const FULL_REVIEW_INTENT_KEY = 'onboarding_full_intent_v2';
const LAST_REQUEST_KEY = 'onboarding-full-review-request';

export function fullReviewIntent(journeyId: string, draftScope: DraftScope): FullReviewIntent {
  return { request_id: crypto.randomUUID(), journey_id: journeyId, draft_scope: { ...draftScope } };
}

export function createFullReviewIntentConsumer({ apply, storage = globalThis.sessionStorage }: {
  apply: () => void;
  storage?: Pick<Storage, 'getItem' | 'setItem'>;
}) {
  let lastRequest: string | null = null;
  try { lastRequest = storage?.getItem(LAST_REQUEST_KEY); } catch {}
  return (intent: unknown, record: unknown) => {
    if (!isFullReviewIntent(intent) || !isSameWorkspaceScope(intent, record) || intent.request_id === lastRequest) return false;
    lastRequest = intent.request_id;
    try { storage?.setItem(LAST_REQUEST_KEY, lastRequest); } catch {}
    apply();
    return true;
  };
}
