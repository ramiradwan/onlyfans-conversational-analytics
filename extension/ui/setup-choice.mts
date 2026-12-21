import { WORKSPACE_MESSAGE_TYPE } from '../contracts/browser.mts';
import { isRecord } from '../contracts/values.mts';
import {
  isSameWorkspaceScope, isWorkspaceSnapshot, isWorkspaceDraft,
  type WorkspaceDraft, type WorkspaceSnapshot, type WorkspaceChoice,
} from '../contracts/workspace.mts';
import { createFullReviewIntentConsumer } from '../runtime/onboarding-full-intent.mts';

export type WorkspacePhase = 'standalone' | 'reading' | 'ready' | 'saving' | 'unavailable';
export interface SetupWorkspace {
  phase: WorkspacePhase;
  snapshot: WorkspaceSnapshot | null;
  choice: WorkspaceChoice | null;
  issue: 'stale' | 'save' | null;
}

type Send = (message: unknown) => Promise<unknown>;
interface Change {
  choice: WorkspaceChoice | null;
  requested?: boolean;
}

export function sameAdmission(previous: WorkspaceSnapshot, current: WorkspaceSnapshot) {
  const before = previous.browser_task?.task;
  const after = current.browser_task?.task;
  return previous.generation === current.generation && isSameWorkspaceScope(previous.record, current.record)
    && before !== undefined && after !== undefined && before.task_id === after.task_id
    && before.admission_generation === after.admission_generation;
}

function sameDraft(left: WorkspaceDraft, right: WorkspaceDraft) {
  return left.terms_checked === right.terms_checked && left.risk_checked === right.risk_checked
    && left.choice?.mode === right.choice?.mode && left.choice?.stage === right.choice?.stage;
}

export async function readSnapshot(send: Send) {
  const value = await send({ type: WORKSPACE_MESSAGE_TYPE, action: 'snapshot' });
  if (!isWorkspaceSnapshot(value)) throw new Error('workspace_unavailable');
  return value;
}

// A workspace read or expiry invalidates outstanding actions immediately.
// Browser consent is always read separately. Drafts select only the review to show.
export function createSetupWorkspace({ scoped, send, changed }: {
  scoped: boolean; send: Send; changed: () => void;
}) {
  let phase: WorkspacePhase = scoped ? 'reading' : 'standalone';
  let snapshot: WorkspaceSnapshot | null = null;
  let standaloneChoice: WorkspaceChoice | null = null;
  let issue: SetupWorkspace['issue'] = null;
  let pendingDraft: WorkspaceDraft | null = null;
  let retry: Change | null = null;
  let revision = 0;
  let stopped = false;
  let expiry: ReturnType<typeof setTimeout> | undefined;
  let reviewRequested = false;
  const consumeIntent = createFullReviewIntentConsumer({ apply() { reviewRequested = true; } });

  function accept(next: WorkspaceSnapshot) {
    snapshot = next;
    phase = 'ready';
    pendingDraft = null;
    clearTimeout(expiry);
    const task = next.browser_task?.task;
    if (task) expiry = setTimeout(() => {
      if (snapshot !== next || stopped) return;
      revision++;
      snapshot = { ...next, browser_task: null };
      pendingDraft = null;
      retry = null;
      issue = null;
      phase = 'ready';
      changed();
    }, Math.max(0, task.expires_at * 1000 - Date.now()));
  }

  async function load(stale = false) {
    if (!scoped || stopped) return;
    const ticket = ++revision;
    clearTimeout(expiry);
    phase = 'reading';
    issue = stale ? 'stale' : null;
    pendingDraft = null;
    retry = null;
    changed();
    try {
      const current = await readSnapshot(send);
      if (ticket !== revision) return;
      accept(current);
      reviewRequested = false;
      consumeIntent(current.full_review_intent, current.record);
      if (reviewRequested && current.record.draft.choice?.mode !== 'full') {
        // Navigation alone must never request a commercial offer.
        await save({ choice: { mode: 'full', stage: 'review' } });
        return;
      }
    } catch {
      if (ticket !== revision) return;
      phase = 'unavailable';
      snapshot = null;
    }
    changed();
  }

  async function save(change: Change): Promise<boolean> {
    if (stopped) return false;
    if (!scoped) {
      standaloneChoice = change.choice;
      changed();
      return true;
    }
    if (phase !== 'ready' || !snapshot) return false;
    const base = snapshot;
    const draft = { ...base.record.draft, choice: change.choice };
    const ticket = revision;
    pendingDraft = draft;
    phase = 'saving';
    retry = null;
    issue = null;
    changed();
    try {
      const result = await send({
        type: WORKSPACE_MESSAGE_TYPE, action: 'save_draft', scope_id: base.record.draft_scope.scope_id,
        generation: base.generation, draft,
        ...(change.requested === undefined ? {} : { requested: change.requested }),
      });
      if (ticket !== revision) return false;
      if (!isWorkspaceSnapshot(result) || !isSameWorkspaceScope(base.record, result.record)
        || result.generation < base.generation || !sameDraft(draft, result.record.draft)) {
        throw new Error('workspace_draft_stale');
      }
      accept(result);
    } catch (error) {
      if (ticket !== revision) return false;
      if (isRecord(error) && error.message === 'workspace_draft_stale') {
        await load(true);
        return false;
      }
      // A lost response can follow a committed write. Read back before offering
      // any retry. Never move a pending edit onto a newer or different draft.
      try {
        const current = await readSnapshot(send);
        if (ticket !== revision) return false;
        accept(current);
        const sameScope = isSameWorkspaceScope(base.record, current.record);
        if (sameScope && current.generation > base.generation && sameDraft(draft, current.record.draft)) {
          changed();
          return true;
        }
        if (sameScope && current.generation === base.generation) {
          retry = change;
          issue = 'save';
        } else issue = 'stale';
      } catch {
        if (ticket !== revision) return false;
        phase = 'unavailable';
        pendingDraft = null;
        snapshot = null;
      }
      changed();
      return false;
    }
    changed();
    return true;
  }

  return {
    get state(): SetupWorkspace {
      return { phase, snapshot, issue, choice: scoped ? snapshot?.record.draft.choice ?? null : standaloneChoice };
    },
    get revision() { return revision; },
    load,
    save,
    retry() { return retry ? save(retry) : Promise.resolve(false); },
    changedRecord(value: unknown) {
      if (!scoped || stopped) return;
      if (snapshot && isRecord(value) && isSameWorkspaceScope(snapshot.record, value.record)) {
        if (value.generation === snapshot.generation) return;
        // The worker may publish this tab's write before its command resolves.
        // The acknowledged snapshot remains the only source of the new choice.
        if (pendingDraft && isRecord(value.record) && isWorkspaceDraft(value.record.draft)
          && sameDraft(value.record.draft, pendingDraft)) return;
      }
      void load();
    },
    stop() {
      revision++;
      stopped = true;
      clearTimeout(expiry);
    },
  };
}
