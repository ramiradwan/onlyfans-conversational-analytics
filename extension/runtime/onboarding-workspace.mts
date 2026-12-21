// The setup draft is presentation only. Only a scoped, admitted setup
// document can save a choice or request a desktop presentation.
import { exact } from '../../shared/browser-tasks/wire.mts';
import { isRecord } from '../contracts/values.mts';
import {
  isDigest, isDraftScope, isGeneration, isId, isSameWorkspaceScope, isWorkspaceDraft,
  type DraftScope, type WorkspaceDraft, type WorkspaceRecord,
} from '../contracts/workspace.mts';
import { workspaceAppLink, NATIVE_LAUNCH_KEY, NATIVE_LAUNCH_TTL_MS } from './onboarding-native-launch.mts';
import { createWorkspaceStore, FULL_PRESENTATION_INTENT_KEY, type PresentationIntent } from './onboarding-workspace-store.mts';
import { createWorkspaceTabs, WORKSPACE_TAB_KEY, type WorkspaceRoutes } from './onboarding-workspace-tabs.mts';
import { SerialExecutor } from './operation-scope.mts';

export { WORKSPACE_TAB_KEY, FULL_PRESENTATION_INTENT_KEY };
// Retired keys are not consulted, even when the current envelope is absent.
export const WORKSPACE_RECORD_KEY = 'onboarding_workspace_v1';
export const WORKSPACE_ACTIVITY_KEY = 'onboarding_workspace_activity_v1';
export const WORKSPACE_IDENTITY_KEY = 'onboarding_workspace_identity_v1';

type Sender = chrome.runtime.MessageSender;
type Authorize = () => Promise<unknown> | void;
export type WorkspaceOptions = { chromeApi?: typeof chrome; routes: WorkspaceRoutes; now?: () => number };

export async function digest(value: string) {
  const bytes = new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(value)));
  return [...bytes].map(value => value.toString(16).padStart(2, '0')).join('');
}

export const accountDigest = (account: string) => digest(JSON.stringify(['onboarding-draft-account.v1', account]));

function fail(code: string): never { throw Error(code); }
function blankDraft(): WorkspaceDraft { return { terms_checked: false, risk_checked: false, choice: null }; }
function createRecord(journey_id: string, scope: DraftScope): WorkspaceRecord {
  return { version: 1, journey_id, route: 'extension', draft_scope: { ...scope }, draft: blankDraft() };
}
function rotateScope(record: WorkspaceRecord, scope: DraftScope) {
  // A new release invalidates every draft choice. A creator change keeps the
  // general disclosures, but no mode selection crosses that boundary.
  if (record.draft_scope.disclosure_bundle_id !== scope.disclosure_bundle_id) record.draft = blankDraft();
  else if (record.draft_scope.scope_id !== scope.scope_id) record.draft.choice = null;
  record.draft_scope = { ...scope };
}

export function createOnboardingWorkspace({ chromeApi = globalThis.chrome, routes, now = Date.now }: WorkspaceOptions) {
  const tabs = createWorkspaceTabs(chromeApi, routes, now);
  const local = chromeApi.storage.local;
  const store = createWorkspaceStore(local, now);
  const queue = new SerialExecutor();
  const serialize = queue.run.bind(queue);
  const readRecord = async () => (await store.read()).record;
  async function admitted(sender: Sender) {
    const { record, generation, identity } = await store.read();
    const tab = await tabs.admit(sender, record?.journey_id);
    if (!record || !identity) fail('workspace_not_registered');
    return { record, generation, tab, identity };
  }

  async function readIntent(record: WorkspaceRecord): Promise<PresentationIntent | null> {
    const value: unknown = (await local.get(FULL_PRESENTATION_INTENT_KEY))[FULL_PRESENTATION_INTENT_KEY];
    if (!exact(value, ['version', 'request_id', 'journey_id', 'draft_scope', 'account_digest'])
      || value.version !== 1 || !isId(value.request_id) || !isSameWorkspaceScope(value, record)
      || !(value.account_digest === null || isDigest(value.account_digest))) return null;
    return { version: 1, request_id: value.request_id, journey_id: record.journey_id,
      draft_scope: { ...record.draft_scope }, account_digest: value.account_digest };
  }

  return Object.freeze({
    // Never enter the consent queue here. Startup recovery may already own it.
    // Include the cleaner's storage enumeration and removal in one queue slot.
    clearLocalData: (clear: () => Promise<unknown>) => serialize(() => clear()),
    read: () => serialize(readRecord),
    // A snapshot acquires the same queue slot as draft, scope and identity changes.
    snapshot: <T,>(sender: Sender, project: (record: WorkspaceRecord, generation: number) => Promise<T>) =>
      serialize(async () => {
        const { record, generation } = await admitted(sender);
        return project(record, generation);
      }),

    // Save only presentation coordinates for an admitted desktop-first task.
    // The shared task owner fences other tasks and live authentication flows.
    adoptBrowserTask: (request: unknown, canAdopt: () => boolean = () => false, authorize: Authorize = () => {}) => serialize(async () => {
      if (!exact(request, ['journey_id', 'draft_scope']) || !isId(request.journey_id)
        || !isDraftScope(request.draft_scope)) fail('workspace_reference_invalid');
      const { record: existing, generation } = await store.read();
      const rebind = existing?.journey_id !== request.journey_id;
      const launch = await tabs.pendingLaunch();
      const tab: unknown = (await chromeApi.storage.session.get(WORKSPACE_TAB_KEY))[WORKSPACE_TAB_KEY];
      const retireLaunch = launch && (rebind || !isSameWorkspaceScope(launch, existing));
      const retireTab = tab !== undefined && (!isRecord(tab) || tab.journey_id !== request.journey_id);
      if (!rebind && !retireLaunch && !retireTab) return existing;
      if (canAdopt() !== true) fail('task_changed');
      if (retireLaunch) await tabs.inspectLaunchDocument(launch);
      await authorize();
      if (canAdopt() !== true) fail('task_changed');
      const record = rebind ? createRecord(request.journey_id, {
        ...request.draft_scope, ...(existing ? { scope_id: crypto.randomUUID() } : {}),
      }) : existing;
      // The record commits first. Exact retries finish only stale marker cleanup.
      if (rebind) await store.save(record, { expectedGeneration: generation, intent: null });
      await authorize();
      if (canAdopt() !== true) fail('task_changed');
      const retire = [...(retireLaunch ? [NATIVE_LAUNCH_KEY] : []), ...(retireTab ? [WORKSPACE_TAB_KEY] : [])];
      if (retire.length) await chromeApi.storage.session.remove(retire);
      return record;
    }),
    admit: (sender: Sender) => serialize(async () => {
      const { record, generation } = await admitted(sender);
      return { record, route: record.route, generation };
    }),
    prepareNativeLaunch: (sender: Sender) => serialize(async () => {
      const { record, tab } = await admitted(sender);
      if (typeof tab.documentId !== 'string') fail('workspace_launch_unavailable');
      const createdAt = now();
      await chromeApi.storage.session.set({ [NATIVE_LAUNCH_KEY]: {
        version: 1, journey_id: record.journey_id, draft_scope: { ...record.draft_scope },
        tab_id: tab.id, document_id: tab.documentId, url: tab.url,
        created_at: createdAt, expires_at: createdAt + NATIVE_LAUNCH_TTL_MS, phase: 'pending',
      } });
      return { journey_id: record.journey_id, app_link: workspaceAppLink(record.journey_id) };
    }),
    refreshScope: (scope: DraftScope) => serialize(async () => {
      if (!isDraftScope(scope)) fail('workspace_scope_invalid');
      const { record, generation } = await store.read();
      if (!record) return null;
      rotateScope(record, scope);
      await store.save(record, { expectedGeneration: generation, intent: null });
      return record;
    }),

    reconcileIdentity: (request: unknown) => serialize(async () => {
      if (!exact(request, ['account_digest']) || (request.account_digest !== null && !isDigest(request.account_digest))) {
        fail('workspace_identity_invalid');
      }
      const { record, generation, identity: previous } = await store.read();
      if (!record) return null;
      if (previous?.account_digest === request.account_digest) return record;
      const intent = await readIntent(record);
      // A missing page is not a new account. Preserve an explicit choice
      // across identity discovery/loss, never across a known replacement.
      const retainIntent = intent && (request.account_digest === null
        || (intent.account_digest === null || intent.account_digest === request.account_digest)
          && (previous?.account_digest == null || previous.account_digest === request.account_digest));
      rotateScope(record, { ...record.draft_scope, scope_id: crypto.randomUUID() });
      await store.save(record, {
        expectedGeneration: generation, accountDigest: request.account_digest,
        intent: retainIntent ? {
          ...intent, draft_scope: { ...record.draft_scope },
          account_digest: intent.account_digest ?? request.account_digest,
        } : null,
      });
      return record;
    }),

    // Installation may resume the one pre-existing journey without focusing it.
    resumeExisting: (request: unknown) => serialize(async () => {
      if (!exact(request, ['draft_scope', 'route']) || !isDraftScope(request.draft_scope)
        || request.route !== 'extension') fail('workspace_resume_invalid');
      const { record: existing, generation } = await store.read();
      const candidates = await tabs.registeredTabs();
      if (!existing && new Set(candidates.map(tab => tab.journeyId)).size > 1) fail('workspace_journey_conflict');
      const tab = existing ? candidates.find(item => item.journeyId === existing.journey_id) : candidates[0];
      if (!tab) return null;
      const record = existing ?? createRecord(tab.journeyId, request.draft_scope);
      await store.save(record, { expectedGeneration: generation });
      await tabs.storeTab(tab, record.journey_id);
      await chromeApi.tabs.update(tab.id, { url: tabs.reference(record.journey_id) });
      return { journey_id: record.journey_id, tab_id: tab.id, route: record.route };
    }),

    open: (request: unknown) => serialize(async () => {
      if (!exact(request, ['journey_id', 'route', 'explicit', 'draft_scope']) || request.explicit !== true
        || !isDraftScope(request.draft_scope)) fail('workspace_explicit_open_required');
      if (request.route !== 'extension' || !isId(request.journey_id)) fail('workspace_reference_invalid');
      const { record: existing, generation } = await store.read();
      if (existing && existing.journey_id !== request.journey_id) fail('workspace_journey_conflict');
      const tab = await tabs.liveTab(request.journey_id);
      const record = existing ?? createRecord(request.journey_id, request.draft_scope);
      await store.save(record, { expectedGeneration: generation });
      const tab_id = await tabs.focus(tab, record.journey_id);
      return { journey_id: record.journey_id, tab_id, route: record.route };
    }),

    navigate: (sender: Sender, request: unknown) => serialize(async () => {
      if (!exact(request, ['route']) || request.route !== 'extension') fail('workspace_route_invalid');
      const { record, generation, tab } = await admitted(sender);
      await chromeApi.tabs.update(tab.id, { url: tabs.reference(record.journey_id) });
      await store.save(record, { expectedGeneration: generation });
      return { journey_id: record.journey_id, tab_id: tab.id, route: record.route };
    }),

    // Only the paired account may bind an unbound explicit choice.
    fullPresentationIntent: (account: string) => serialize(async () => {
      if (typeof account !== 'string' || !account) return null;
      const record = await readRecord();
      if (!record) return null;
      const intent = await readIntent(record);
      if (!intent) return null;
      const digest = await accountDigest(account);
      if (intent.account_digest !== null && intent.account_digest !== digest) return null;
      if (intent.account_digest === null) {
        intent.account_digest = digest;
        await local.set({ [FULL_PRESENTATION_INTENT_KEY]: intent });
      }
      return { request_id: intent.request_id, journey_id: intent.journey_id,
        disclosure_bundle_id: intent.draft_scope.disclosure_bundle_id };
    }),

    saveDraft: (sender: Sender, request: unknown) => serialize(async () => {
      if (!isRecord(request) || !exact(request, ['scope_id', 'generation', 'draft',
        ...(Object.hasOwn(request, 'requested') ? ['requested'] : [])])
        || !isWorkspaceDraft(request.draft) || !isGeneration(request.generation)
        || Object.hasOwn(request, 'requested') && typeof request.requested !== 'boolean'
        || request.requested === true && request.draft.choice?.mode !== 'full') fail('workspace_draft_invalid');
      const { record, generation, identity } = await admitted(sender);
      if (request.scope_id !== record.draft_scope.scope_id || request.generation !== generation) fail('workspace_draft_stale');
      record.draft = structuredClone(request.draft);
      const intent: PresentationIntent | null = request.requested === true ? {
        version: 1, request_id: crypto.randomUUID(), journey_id: record.journey_id,
        draft_scope: { ...record.draft_scope }, account_digest: identity.account_digest,
      } : null;
      const saved = await store.save(record, {
        expectedGeneration: generation,
        ...(request.requested === undefined ? {} : { intent }),
      });
      return saved.generation;
    }),

    resetDraftScope: (sender: Sender, request: unknown) => serialize(async () => {
      if (!exact(request, ['expected_scope_id', 'draft_scope']) || !isDraftScope(request.draft_scope)) fail('workspace_scope_invalid');
      const { record, generation } = await admitted(sender);
      if (request.expected_scope_id !== record.draft_scope.scope_id
        || request.draft_scope.scope_id === record.draft_scope.scope_id) fail('workspace_draft_stale');
      rotateScope(record, request.draft_scope);
      await store.save(record, { expectedGeneration: generation, intent: null });
      return { draft_scope: { ...record.draft_scope }, draft: { ...record.draft } };
    }),
  });
}
