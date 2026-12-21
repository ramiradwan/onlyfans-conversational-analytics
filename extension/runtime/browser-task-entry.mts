import { BROWSER_TASK_ENTRY_KEY } from '../contracts/browser.mts';
import { exact, isTask, type Task } from '../../shared/browser-tasks/wire.mts';
import {
  isAdmittedBrowserTask, isId, isSameDraftScope, isSameWorkspaceScope,
  type DraftScope, type WorkspaceScope,
} from '../contracts/workspace.mts';
import { SerialExecutor } from './operation-scope.mts';

export type { DraftScope } from '../contracts/workspace.mts';
type Workspace = WorkspaceScope | null;

export function desktopAdopted(value: unknown, record: Workspace, instance: unknown) {
  return exact(value, ['journey_id', 'instance_id', 'draft_scope']) && isId(instance)
    && value.instance_id === instance && isSameWorkspaceScope(value, record);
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
  return Object.freeze({
    open: (task: Task, draft_scope: DraftScope, authorize: () => Promise<unknown>) => serial(async () => {
      const entry = { task, draft_scope };
      if (!isAdmittedBrowserTask(entry, now())) throw Error('task_expired');
      await authorize();
      if (!isAdmittedBrowserTask(entry, now())) throw Error('task_expired');
      await storage.set({ [BROWSER_TASK_ENTRY_KEY]: entry });
    }),
    read: (record: Workspace) => serial(async () => {
      const entry: unknown = (await storage.get(BROWSER_TASK_ENTRY_KEY))[BROWSER_TASK_ENTRY_KEY];
      if (!isAdmittedBrowserTask(entry, now())) {
        if (entry !== undefined) await storage.remove(BROWSER_TASK_ENTRY_KEY);
        return null;
      }
      return entry.task.journey_id === record?.journey_id && record !== null && isSameDraftScope(entry.draft_scope, record.draft_scope) ? entry : null;
    }),
    close: (task: Task) => serial(async () => {
      const entry: unknown = (await storage.get(BROWSER_TASK_ENTRY_KEY))[BROWSER_TASK_ENTRY_KEY];
      if (exact(entry, ['task', 'draft_scope']) && isTask(entry.task) && entry.task.task_id === task.task_id && entry.task.admission_generation === task.admission_generation)
        await storage.remove(BROWSER_TASK_ENTRY_KEY);
    }),
  });
}
