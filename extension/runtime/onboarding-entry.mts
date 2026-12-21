import {
  WORKSPACE_MESSAGE_TYPE, BROWSER_TASK_ADOPTION_KEY, BROWSER_TASK_INSTANCE_KEY, BROWSER_TASK_ENTRY_KEY,
} from '../contracts/browser.mts';
import { isRecord, oneOf } from '../contracts/values.mts';
import {
  isFullReviewIntent, isSameWorkspaceScope, isSameDraftScope, type WorkspaceSnapshot, type DraftScope,
} from '../contracts/workspace.mts';
import { exact, type Task } from '../../shared/browser-tasks/wire.mts';
import { createOnboardingWorkspace, accountDigest, digest, type WorkspaceOptions } from './onboarding-workspace.mts';
import { legalReleaseBindings } from './legal-release-bindings.mts';
import { FULL_REVIEW_INTENT_KEY, fullReviewIntent } from './onboarding-full-intent.mts';
import { attachInstalledHelpers } from './browser-task-owner.mts';
import { createBrowserTaskEntry, desktopAdopted } from './browser-task-entry.mts';
import { SerialExecutor } from './operation-scope.mts';
import type { ProvisioningIdentityBridge } from '../transport/provisioning-identity.mts';

type Sender = chrome.runtime.MessageSender;
type Authorize = () => Promise<unknown> | void;
interface EntryOptions {
  chromeApi: typeof chrome;
  consentController: { initialize(): Promise<unknown>; readonly deletionPending?: boolean };
  identityBridge: Pick<ProvisioningIdentityBridge, 'onAccountChange' | 'presentedAccountId' | 'currentAccountId'>;
  routes?: WorkspaceOptions['routes'];
}
interface TaskOptions {
  adopt?: boolean;
  canAdopt?: () => boolean;
  authorize?: Authorize;
  reconcile?: boolean;
  expectedAccountId?: string | undefined;
}

export function productionWorkspaceRoutes(chromeApi: typeof chrome) {
  return { extension: chromeApi.runtime.getURL('setup.html') };
}
export function registerOnboardingWorkspace({ chromeApi, consentController, identityBridge,
  routes = productionWorkspaceRoutes(chromeApi) }: EntryOptions) {
  const workspace = createOnboardingWorkspace({ chromeApi, routes });
  const browserTaskEntry = createBrowserTaskEntry({ storage: chromeApi.storage.session });
  let scopePromise: Promise<DraftScope> | null = null;
  let deletionRevision = 0;
  let identityRevision = 0;
  let presentationRevision = 0;
  const identities = new SerialExecutor();
  const opens = new SerialExecutor();
  // A toolbar click or desktop request may span several workspace operations.
  // Never reuse a pre-deletion journey or scope to create the next workspace.
  function requireCurrent(revision: number) {
    if (revision !== deletionRevision || consentController.deletionPending) throw Error('workspace_unavailable');
  }

  async function scope() {
    if (scopePromise) return scopePromise;
    const revision = deletionRevision;
    scopePromise = (async () => {
      const record = await workspace.read();
      const bindings = legalReleaseBindings();
      const disclosure_bundle_id = await digest(JSON.stringify(isRecord(bindings) ? bindings.instruments ?? null : null));
      const current = { scope_id: record?.draft_scope.disclosure_bundle_id === disclosure_bundle_id
        ? record.draft_scope.scope_id : crypto.randomUUID(), disclosure_bundle_id };
      requireCurrent(revision);
      if (record && record.draft_scope.disclosure_bundle_id !== disclosure_bundle_id) await workspace.refreshScope(current);
      return current;
    })().finally(() => { if (revision === deletionRevision) scopePromise = null; });
    return scopePromise;
  }

  function reconcileAccount(expectedAccountId?: string) {
    const beforeDeletion = deletionRevision;
    return identities.run(async () => {
      await consentController.initialize();
      requireCurrent(beforeDeletion);
      for (;;) {
        const revision = identityRevision;
        const observed = await (identityBridge.presentedAccountId?.() ?? identityBridge.currentAccountId());
        if (observed !== null && (typeof observed !== 'string' || observed.length < 1 || observed.length > 200)) {
          throw Error('workspace_identity_unavailable');
        }
        const account_digest = observed === null ? null : await accountDigest(observed);
        if (revision !== identityRevision) continue;
        await scope();
        requireCurrent(beforeDeletion);
        const record = await workspace.reconcileIdentity({ account_digest });
        requireCurrent(beforeDeletion);
        if (revision !== identityRevision) continue;
        if (expectedAccountId !== undefined) {
          if (observed !== expectedAccountId || await identityBridge.currentAccountId() !== expectedAccountId) throw Error('task_changed');
          if (revision !== identityRevision) continue;
        }
        return record;
      }
    });
  }
  identityBridge.onAccountChange?.(() => { identityRevision++; void reconcileAccount().catch(() => undefined); });

  function open({ section = '' }: { section?: string } = {}) {
    const revision = deletionRevision;
    return opens.run(async () => {
      let record = await reconcileAccount();
      const draft_scope = record?.draft_scope ?? await scope();
      requireCurrent(revision);
      if (!record) {
        await workspace.resumeExisting({ draft_scope, route: 'extension' });
        record = await workspace.read();
      }
      requireCurrent(revision);
      const result = await workspace.open({ journey_id: record?.journey_id ?? crypto.randomUUID(),
        route: 'extension', explicit: true, draft_scope });
      const current = await reconcileAccount();
      if (!current || current.journey_id !== result.journey_id) throw Error('task_changed');
      requireCurrent(revision);
      if (['full', 'desktop'].includes(section)) await chromeApi.storage.session.set({
        [FULL_REVIEW_INTENT_KEY]: fullReviewIntent(current.journey_id, current.draft_scope),
      });
      return result;
    });
  }

  chromeApi.storage.onChanged?.addListener((changes, area) => {
    if (area === 'session' && (changes[BROWSER_TASK_ENTRY_KEY] || changes[FULL_REVIEW_INTENT_KEY])
      || area === 'local' && (changes[BROWSER_TASK_INSTANCE_KEY] || changes[BROWSER_TASK_ADOPTION_KEY])) {
      presentationRevision++;
    }
  });

  // One response replaces independent page reads that could mix different
  // accounts or desktop tasks. Retry concurrent changes without replaying writes.
  async function snapshot(sender: Sender, expectedGeneration?: number): Promise<WorkspaceSnapshot> {
    for (let attempt = 0; attempt < 3; attempt++) {
      const account = identityRevision;
      if (attempt > 0) await reconcileAccount();
      const presentation = presentationRevision;
      const result = await workspace.snapshot(sender, async (record, generation) => {
        if (expectedGeneration !== undefined && expectedGeneration !== generation) throw Error('workspace_draft_stale');
        const [browser_task, saved, session] = await Promise.all([
          browserTaskEntry.read(record),
          chromeApi.storage.local.get([BROWSER_TASK_ADOPTION_KEY, BROWSER_TASK_INSTANCE_KEY]),
          chromeApi.storage.session.get(FULL_REVIEW_INTENT_KEY),
        ]);
        const intent: unknown = session[FULL_REVIEW_INTENT_KEY];
        return {
          generation, record, browser_task,
          desktop_adopted: desktopAdopted(saved[BROWSER_TASK_ADOPTION_KEY], record, saved[BROWSER_TASK_INSTANCE_KEY]),
          full_review_intent: isFullReviewIntent(intent) && isSameWorkspaceScope(intent, record) ? intent : null,
        };
      });
      if (account === identityRevision && presentation === presentationRevision) return result;
    }
    throw Error('workspace_unavailable');
  }

  function listener(message: unknown, sender: Sender, reply: (value: unknown) => void) {
    if (!isRecord(message) || message.type !== WORKSPACE_MESSAGE_TYPE) return false;
    const run = async () => {
      await reconcileAccount();
      if (exact(message, ['type', 'action'])) {
        switch (message.action) {
          case 'snapshot': return snapshot(sender);
          case 'read': return (await workspace.admit(sender)).record;
          case 'prepare_launch': return workspace.prepareNativeLaunch(sender);
          case 'dismiss_browser_task': {
            const { record } = await workspace.admit(sender);
            const current = await browserTaskEntry.read(record);
            if (current) await browserTaskEntry.close(current.task);
            return { dismissed: true };
          }
        }
      }
      if (message.action === 'save_draft') {
        const request = { ...message };
        delete request.type;
        delete request.action;
        const generation = await workspace.saveDraft(sender, request);
        return snapshot(sender, generation);
      }
      if (exact(message, ['type', 'action', 'route']) && message.action === 'navigate') {
        return workspace.navigate(sender, { route: message.route });
      }
      throw Error('workspace_request_invalid');
    };
    void run().then(result => reply({ ok: true, result }), (error: unknown) => {
      const code = error instanceof Error && oneOf(error.message, [
        'workspace_draft_stale', 'workspace_storage_invalid', 'workspace_write_unconfirmed',
      ]) ? error.message : 'workspace_unavailable';
      reply({ ok: false, code });
    });
    return true;
  }
  // Only the extension's own pages message the workspace. No web page is a sender.
  chromeApi.runtime.onMessage.addListener(listener);
  chromeApi.action?.onClicked?.addListener(() => { void open().catch(() => undefined); });
  chromeApi.runtime.onInstalled?.addListener(({ reason }) => {
    if (reason !== 'install') return;
    const revision = deletionRevision;
    void attachInstalledHelpers(chromeApi).then(async attached => {
      if (attached) return;
      await reconcileAccount();
      const draft_scope = await scope();
      requireCurrent(revision);
      await workspace.resumeExisting({ draft_scope, route: 'extension' });
    }).catch(() => undefined);
  });
  return Object.freeze({ workspace, open,
    clearLocalData(clear: () => Promise<unknown>) {
      deletionRevision++;
      scopePromise = null;
      return workspace.clearLocalData(clear);
    },
    async fullPresentationIntent(account: string) {
      // Refresh release scope without inspecting the OnlyFans page.
      await scope();
      return workspace.fullPresentationIntent(account);
    },
    async browserTaskContext(journeyId: string, { adopt = false, canAdopt = () => false, authorize = () => {},
      reconcile = true, expectedAccountId }: TaskOptions = {}) {
      // Without reconciliation this is a pure read. An identity change still reconciles through onAccountChange.
      if (!reconcile && (adopt || expectedAccountId !== undefined)) throw Error('task_changed');
      const revision = deletionRevision;
      let record = reconcile ? await reconcileAccount(expectedAccountId) : await workspace.read();
      if (adopt) {
        const draft_scope = await scope();
        requireCurrent(revision);
        await workspace.adoptBrowserTask({ journey_id: journeyId, draft_scope }, canAdopt, authorize);
        record = await reconcileAccount(expectedAccountId);
      }
      if (record && record.journey_id !== journeyId) throw Error('task_changed');
      const draft_scope = record?.draft_scope ?? await scope();
      requireCurrent(revision);
      return { record, draft_scope };
    },
    closeBrowserTask(task: Task) { return browserTaskEntry.close(task); },
    async openBrowserTask(task: Task, draftScope: DraftScope, authorize: Authorize) {
      const revision = deletionRevision;
      await authorize();
      const journeyId = task.journey_id;
      const record = await workspace.read();
      if (record && record.journey_id !== journeyId) throw Error('task_changed');
      requireCurrent(revision);
      await workspace.open({ journey_id: journeyId, route: 'extension', explicit: true, draft_scope: record?.draft_scope ?? draftScope });
      const current = await reconcileAccount();
      if (!current || current.journey_id !== journeyId || !isSameDraftScope(current.draft_scope, draftScope)) throw Error('task_changed');
      requireCurrent(revision);
      await browserTaskEntry.open(task, current.draft_scope, async () => { await authorize(); requireCurrent(revision); });
      requireCurrent(revision);
      await chromeApi.storage.session.set({ [FULL_REVIEW_INTENT_KEY]: fullReviewIntent(journeyId, current.draft_scope) });
    },
  });
}
