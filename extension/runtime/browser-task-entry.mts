import { BROWSER_TASK_ENTRY_KEY } from '../contracts/browser.mts';
import { exact, isTask, type Task, UUID } from '../../shared/browser-tasks/wire.mts';

import { SerialExecutor } from './operation-scope.mts';

export type DraftScope = { scope_id: string; disclosure_bundle_id: string };
type Workspace = { journey_id: string; draft_scope: DraftScope } | null;
const uuid = (value: unknown) => typeof value === 'string' && UUID.test(value);
const sameScope = (left: DraftScope, right: DraftScope) => left?.scope_id === right?.scope_id
  && left?.disclosure_bundle_id === right?.disclosure_bundle_id;
const validScope = (value: unknown): value is DraftScope => exact(value, ['scope_id', 'disclosure_bundle_id'])
  && uuid(value.scope_id) && typeof value.disclosure_bundle_id === 'string' && /^[a-f0-9]{64}$/u.test(value.disclosure_bundle_id);

export function desktopAdopted(value: unknown, record: Workspace, instance: unknown) {
  return exact(value, ['journey_id', 'instance_id', 'draft_scope']) && uuid(instance)
    && value.instance_id === instance && uuid(value.journey_id) && value.journey_id === record?.journey_id && record !== null
    && validScope(value.draft_scope) && sameScope(value.draft_scope, record.draft_scope);
}

/** One bounded presentation for an already admitted browser access task. */
export function createBrowserTaskEntry({ storage, now = Date.now }: { storage: chrome.storage.StorageArea; now?: () => number }) {
  // Chrome can end a worker without delivering the external port's disconnect.
  // A new worker owns no admitted helper yet, even though session storage survived.
  const reset = Promise.resolve().then(async () => {
    if ((await storage.get(BROWSER_TASK_ENTRY_KEY))[BROWSER_TASK_ENTRY_KEY] !== undefined)
      await storage.remove(BROWSER_TASK_ENTRY_KEY);
  });
  void reset.catch(() => undefined);
  const executor = new SerialExecutor();
  const serial = <T,>(work: () => Promise<T>) => executor.run(async () => { await reset; return work(); });
  const valid = (value: unknown): value is { task: Task; draft_scope: DraftScope } => exact(value, ['task', 'draft_scope']) && isTask(value.task)
    && ['browser.access', 'browser.identity'].includes(value.task.purpose)
    && ['pending', 'accepted', 'outcome_unknown'].includes(value.task.state)
    && value.task.expires_at * 1000 > now() && validScope(value.draft_scope);
  return Object.freeze({
    open: (task: Task, draft_scope: DraftScope, authorize: () => Promise<unknown>) => serial(async () => {
      const entry = { task, draft_scope };
      if (!valid(entry)) throw Error('task_expired');
      await authorize();
      if (!valid(entry)) throw Error('task_expired');
      await storage.set({ [BROWSER_TASK_ENTRY_KEY]: entry });
    }),
    read: (record: Workspace) => serial(async () => {
      const entry: unknown = (await storage.get(BROWSER_TASK_ENTRY_KEY))[BROWSER_TASK_ENTRY_KEY];
      if (!valid(entry)) {
        if (entry !== undefined) await storage.remove(BROWSER_TASK_ENTRY_KEY);
        return null;
      }
      return entry.task.journey_id === record?.journey_id && record !== null && sameScope(entry.draft_scope, record.draft_scope) ? entry : null;
    }),
    close: (task: Task) => serial(async () => {
      const entry: unknown = (await storage.get(BROWSER_TASK_ENTRY_KEY))[BROWSER_TASK_ENTRY_KEY];
      if (exact(entry, ['task', 'draft_scope']) && isTask(entry.task) && entry.task.task_id === task.task_id && entry.task.admission_generation === task.admission_generation)
        await storage.remove(BROWSER_TASK_ENTRY_KEY);
    }),
  });
}
