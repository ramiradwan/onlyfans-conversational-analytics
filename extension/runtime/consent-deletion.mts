import { DELETE_INTENT_KEY, deletionIntent } from './deletion-state.mts';
import { CONSENT_STORAGE_KEY, type ConsentState } from './consent-state.mts';
import type { ContentAttachment } from './content-attachment.mts';
import type { ConsentRuntime, BindingAdapter } from './consent-runtime.mts';
import type { DocumentObserverCoordinator } from './document-observer.mts';
import type { OperationScope } from './operation-scope.mts';
import type { ActivationEvidenceStore } from './activation-evidence.mts';
import type { PreviewMetricsStore } from './preview-metrics.mts';

interface DeletionContext {
  storage: chrome.storage.StorageArea;
  state: ConsentState;
  now: () => Date;
  observer: DocumentObserverCoordinator;
  lifecycle: ConsentRuntime;
  attachment: ContentAttachment;
  captureScope: OperationScope;
  legalScope: OperationScope;
  previewMetrics: Pick<PreviewMetricsStore, 'drain'>;
  activationEvidenceStore: Pick<ActivationEvidenceStore, 'close'> | null;
  adapter: BindingAdapter;
  clearContexts: () => Promise<unknown> | undefined;
  clearLocalData: () => Promise<unknown>;
}

async function ensureIntent({ storage, state, now }: DeletionContext) {
  const stored = await storage.get([DELETE_INTENT_KEY]);
  if (Object.hasOwn(stored, DELETE_INTENT_KEY)) return stored[DELETE_INTENT_KEY] ?? deletionIntent(now());
  const intent = deletionIntent(now());
  try { await storage.set({ [CONSENT_STORAGE_KEY]: state, [DELETE_INTENT_KEY]: intent }); }
  catch { /* The write may have reached disk even if the acknowledgement was lost. */ }
  if (!Object.hasOwn(await storage.get([DELETE_INTENT_KEY]), DELETE_INTENT_KEY)) throw new Error('delete_intent_missing');
  return intent;
}

// Deletion runs under the consent queue with both operation scopes closed.
// Only start removing data after verifying the restart marker.
export async function finishDeletion(context: DeletionContext) {
  const intent = await ensureIntent(context).catch((cause: unknown) => {
    throw Object.assign(new Error('delete_not_saved', { cause }), { code: 'delete_not_saved' });
  });
  const failures: string[] = [];
  const attempt = async (stage: string, work: () => Promise<unknown> | undefined) => {
    try { await work(); } catch { failures.push(stage); }
  };
  await attempt('observer_reset', () => context.observer.resetForDeletion());
  await attempt('phase_stop', () => context.lifecycle.applyPhase('off'));
  await attempt('runtime_suspend', () => context.lifecycle.suspend());
  await attempt('context_clear', context.clearContexts);
  await attempt('capture_drain', () => context.captureScope.drain());
  await attempt('legal_drain', () => context.legalScope.drain());
  await attempt('preview_drain', () => context.previewMetrics.drain?.());
  await attempt('evidence_close', () => context.activationEvidenceStore?.close());
  await attempt('permission_remove', () => context.attachment.removePermissions());
  await attempt('binding_clear', () => context.adapter.clearBrainBinding());
  await attempt('local_data_clear', () => context.clearLocalData());
  if (!failures.length) {
    await attempt('intent_remove', async () => {
      await context.storage.remove([DELETE_INTENT_KEY]);
      const remaining = await context.storage.get([DELETE_INTENT_KEY]);
      if (Object.hasOwn(remaining, DELETE_INTENT_KEY)) throw new Error('delete_intent_remaining');
    });
  }
  if (failures.length > 0) {
    // Even a legacy/injected cleaner must not erase an incomplete deletion's intent.
    await context.storage.set({ [DELETE_INTENT_KEY]: intent });
    throw Object.assign(new Error('delete_incomplete'), { code: 'delete_incomplete', failures });
  }
}
