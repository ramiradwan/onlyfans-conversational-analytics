import {
  captureSender, isLater, judge, type CaptureContext, type CaptureConsent,
} from '../runtime/capture-context.mts';
import { SerialExecutor } from '../runtime/operation-scope.mts';
import {
  PAGE_CONTROL_MESSAGE_TYPE, PAGE_CONTROL_VERSION,
  PROVISIONING_IDENTITY_RESET_TYPE, isProvisioningIdentityEnvelope,
} from '../capture/envelopes.mts';
import { profileLabels } from '../capture/profile-labels.mts';
import { MAX_CONTEXTS, loadStoredContexts, saveContexts, windowKind, type Refusals } from './provisioning-contexts.mts';

export { PROVISIONING_IDENTITY_MESSAGE_TYPE, PROVISIONING_IDENTITY_VERSION } from '../capture/envelopes.mts';
export { PROVISIONING_IDENTITY_STORAGE_KEY, PROVISIONING_IDENTITY_STORAGE_SCHEMA } from './provisioning-contexts.mts';

const PRESENTATION_PROOF_TIMEOUT_MS = 1000;

type PageAnswer = Omit<CaptureContext, 'consent_epoch'>;

export interface SignedIn {
  accountId: string | null;
  /** The ordinary tabs whose page has an answer, and when the page lost the account it could name. */
  tabs: Map<number, { says: 'account' | 'nobody' | null; endedAt: number | undefined }>;
}

interface PresentationFence {
  promise: Promise<void>;
  resolve: () => void;
  timer: ReturnType<typeof setTimeout>;
  refreshSent: boolean;
}

function createFence(expire: () => void): PresentationFence {
  let resolve: () => void = () => {};
  const promise = new Promise<void>(done => { resolve = done; });
  return { promise, resolve, timer: setTimeout(expire, PRESENTATION_PROOF_TIMEOUT_MS), refreshSent: false };
}

// The page named an account and only waits to name it again. Every answer against one has a time.
function awaitsName(context: PageAnswer) {
  return context.observed_platform_id === null && context.prior_account_id !== undefined
    && context.answered_at === undefined;
}

export interface ProvisioningIdentityOptions {
  chromeApi?: typeof chrome;
  currentConsent?: () => CaptureConsent | null | undefined;
  allowsIdentity?: () => boolean;
  ensureReady?: () => Promise<unknown>;
}

export type ProvisioningIdentityBridge = ReturnType<typeof createProvisioningIdentityBridge>;

export function createProvisioningIdentityBridge({
  chromeApi = globalThis.chrome,
  currentConsent = () => null,
  allowsIdentity = () => currentConsent()?.mode === 'full',
  ensureReady = () => Promise.resolve(),
}: ProvisioningIdentityOptions = {}) {
  if (!chromeApi?.runtime?.onMessage?.addListener) {
    throw new Error('chrome.runtime.onMessage is unavailable');
  }
  if (!chromeApi?.storage?.session) throw new Error('chrome.storage.session is unavailable');

  let registered = false;
  const contextQueue = new SerialExecutor();
  let generation = 0;
  const accountListeners = new Set<() => void>();
  const answerListeners = new Set<(accountId: string | null) => void>();
  const notifyAccount = () => { for (const listener of accountListeners) listener(); };
  const observedDocuments = new Map<number, PageAnswer>();
  const remembered = new Map<number, PageAnswer & { proven: boolean }>();
  const withdrawn = new Map<string, PageAnswer & { consent_epoch: string | undefined }>();
  // All ordinary tabs share one sign-in, and all private ones another. As last loaded or saved.
  let refused: Refusals = {};
  const presentationFences = new Map<number, PresentationFence>();
  const fencedTabs = new Set<number>();
  // The bridge is constructed before its consent owner. Bind the first epoch
  // on use, before remembering any document or starting a presentation fence.
  let presentationConsentEpoch: string | undefined;
  const finishPresentationFence = (tabId: number) => {
    const fence = presentationFences.get(tabId);
    if (!fence) return;
    clearTimeout(fence.timer);
    presentationFences.delete(tabId);
    fence.resolve();
  };
  const clearPresentation = () => {
    remembered.clear();
    for (const tabId of presentationFences.keys()) finishPresentationFence(tabId);
  };
  const syncPresentationConsent = () => {
    const epoch = currentConsent()?.consent_epoch;
    if (epoch !== presentationConsentEpoch) clearPresentation();
    presentationConsentEpoch = epoch;
  };
  const remember = (context: CaptureContext) => {
    if (context.observed_platform_id === null || context.identity_conflict === true) return;
    remembered.set(context.tab_id, { ...context, proven: true });
    if (remembered.size > MAX_CONTEXTS) {
      const oldest = remembered.keys().next().value;
      if (oldest === undefined) return;
      remembered.delete(oldest);
      finishPresentationFence(oldest);
    }
  };
  let persistedContextTabs: Set<number> | null = null;
  const documentGenerations = new Map<number, number>();
  const invalidateDocument = (tabId: number) => {
    documentGenerations.set(tabId, (documentGenerations.get(tabId) ?? 0) + 1);
    if (documentGenerations.size > MAX_CONTEXTS) {
      generation += 1;
      const oldest = documentGenerations.keys().next().value;
      if (oldest !== undefined) documentGenerations.delete(oldest);
    }
  };

  const loadContexts = async () => {
    syncPresentationConsent();
    const { contexts, refused: storedRefusals } = await loadStoredContexts(chromeApi);
    refused = storedRefusals;
    for (const answer of [...remembered.values(), ...observedDocuments.values()]) judge(answer);
    persistedContextTabs = new Set(contexts.map((context) => context.tab_id));
    const current = contexts.filter((context) => context.consent_epoch === currentConsent()?.consent_epoch);
    for (const context of current) if (context.identity_conflict === true) withdrawn.set(context.sender_key, context);
    return current;
  };
  const publishContexts = async (contexts: CaptureContext[], previous: CaptureContext[], refusedNow = false) => {
    const saved = await saveContexts(chromeApi, contexts, refused);
    persistedContextTabs = new Set(saved.map((context) => context.tab_id));
    // The early notification fences work immediately. Readers also need an
    // event after persistence so they cannot keep the previous account until
    // an unrelated tab event happens to wake them.
    const signature = (values: CaptureContext[]) => JSON.stringify(values.map((context) => JSON.stringify([
      context.sender_key, context.tab_id, context.document_id, context.page_epoch,
      context.observed_platform_id, context.consent_epoch, context.identity_conflict === true,
      context.display_name, context.username,
      context.incognito === true, context.signed_out, context.answered_at, context.prior_account_id,
    ])).sort());
    if (refusedNow || signature(saved) !== signature(previous)) notifyAccount();
  };

  /** A name counts only if it was asked for after the site last refused the session in this kind of window. */
  const counts = (context: PageAnswer) => context.observed_platform_id !== null
    && (refused[windowKind(context)] === undefined || isLater(context, refused[windowKind(context)]));
  const isOutdated = (context: PageAnswer, contexts: PageAnswer[]) => contexts.some(named => counts(named)
    && windowKind(named) === windowKind(context) && isLater(named, context.answered_at));
  /** The one account that is signed in. A page without a name speaks against any account but the
   * one it named itself, and against that one until a later answer names it. */
  const signedInAccount = (contexts: PageAnswer[]) => {
    const accountId = contexts.find(counts)?.observed_platform_id ?? null;
    return accountId !== null && contexts.every(context => (context.observed_platform_id ?? context.prior_account_id ?? accountId) === accountId
      && (context.observed_platform_id !== null || awaitsName(context) || isOutdated(context, contexts))) ? accountId : null;
  };

  const isWithdrawn = (senderKey: string, pageEpoch: string) => withdrawn.get(senderKey)?.page_epoch === pageEpoch;
  const withdrawOtherTabs = (source: PageAnswer, contexts: CaptureContext[] = []) => {
    const accountId = source.observed_platform_id;
    const candidates = new Map<number, PageAnswer>(contexts.map(context => [context.tab_id, context]));
    for (const [tabId, last] of remembered) candidates.set(tabId, last);
    for (const [tabId, observed] of observedDocuments) if (observed.observed_platform_id !== null) candidates.set(tabId, observed);
    const removed = new Set<number>();
    if (accountId !== null && !counts(source)) return removed;
    for (const context of candidates.values()) {
      if (context.tab_id === source.tab_id || windowKind(context) !== windowKind(source)
        || context.observed_platform_id === null || context.observed_platform_id === accountId
        || accountId === null && isLater(context, source.answered_at)) continue;
      removed.add(context.tab_id);
      const previous = withdrawn.get(context.sender_key);
      if (previous?.page_epoch === context.page_epoch) {
        previous.consent_epoch = currentConsent()?.consent_epoch;
        continue;
      }
      withdrawn.set(context.sender_key, { sender_key: context.sender_key, tab_id: context.tab_id,
        document_id: context.document_id, page_epoch: context.page_epoch, observed_platform_id: null,
        consent_epoch: currentConsent()?.consent_epoch, identity_conflict: true,
        prior_account_id: context.observed_platform_id, answered_at: accountId === null ? source.answered_at : Date.now(),
        ...(context.incognito ? { incognito: true } : {}) });
      if (withdrawn.size > MAX_CONTEXTS) {
        const oldest = withdrawn.keys().next().value;
        if (oldest !== undefined) withdrawn.delete(oldest);
      }
      invalidateDocument(context.tab_id);
      remembered.delete(context.tab_id); observedDocuments.delete(context.tab_id);
      finishPresentationFence(context.tab_id);
      void chromeApi.tabs?.sendMessage?.(context.tab_id, {
        type: PAGE_CONTROL_MESSAGE_TYPE, version: PAGE_CONTROL_VERSION, action: 'withdraw_identity',
      }, { documentId: context.document_id }).catch(() => undefined);
    }
    return removed;
  };

  const internalListener = (message: unknown, sender: chrome.runtime.MessageSender, sendResponse: (value: unknown) => void) => {
    if (!isProvisioningIdentityEnvelope(message)) return false;
    const reset = message.type === PROVISIONING_IDENTITY_RESET_TYPE;
    const profile = reset ? null : message.authenticated_profile;
    const accountId = profile?.creator_account_id ?? null;
    const refuses = reset ? message.signed_out === true : accountId === null;
    let source;
    try {
      source = captureSender(sender, chromeApi.runtime.id);
    } catch {
      return false;
    }
    const { senderKey, tabId, documentId, incognito } = source;
    const observed: PageAnswer = { sender_key: senderKey, tab_id: tabId, document_id: documentId,
      page_epoch: message.page_epoch, observed_platform_id: accountId,
      answered_at: message.answered_at ?? (refuses ? Date.now() : undefined), prior_account_id: message.prior_account_id,
      ...(incognito ? { incognito: true } : {}), ...(refuses ? { signed_out: true } : {}), ...profileLabels(profile) };
    judge(observed);
    const isEnded = () => isWithdrawn(senderKey, observed.page_epoch);
    if (isEnded()) { sendResponse({ ok: false }); return false; }
    // Fence admitted captures before waiting for persistence or readiness.
    invalidateDocument(tabId);
    syncPresentationConsent();
    const last = remembered.get(tabId);
    if (last && (last.sender_key !== senderKey || !reset && accountId !== last.observed_platform_id)) remembered.delete(tabId);
    else if (last && reset) last.proven = true;
    const previous = observedDocuments.get(tabId);
    const presentationFence = presentationFences.get(tabId);
    observedDocuments.set(tabId, observed);
    if (!reset) withdrawOtherTabs(observed);
    if (!previous || previous.sender_key !== senderKey
      || previous.page_epoch !== observed.page_epoch || previous.observed_platform_id !== accountId) notifyAccount();
    // The account a connection to the app may belong to. A sign-out that can't be recorded leaves none.
    let mayKeep = accountId;
    const admittedGeneration = generation;
    const admittedConsentEpoch = currentConsent()?.consent_epoch;
    void (async () => {
      await ensureReady();
      if (!allowsIdentity() || (admittedConsentEpoch !== undefined
        && admittedConsentEpoch !== currentConsent()?.consent_epoch)) return { ok: false };
      return contextQueue.run(async () => {
        if (!allowsIdentity()) return { ok: false };
        const contexts = await loadContexts();
        const kind = windowKind(observed), refusedNow = refuses && (refused[kind] ?? -1) < (observed.answered_at ?? 0);
        if (refusedNow) refused = { ...refused, [kind]: observed.answered_at };
        if (generation !== admittedGeneration || observedDocuments.get(tabId) !== observed || isEnded()) {
          // The refusal holds without its page.
          if (refusedNow) await publishContexts(contexts, contexts, true);
          mayKeep ??= signedInAccount(withoutFenced(contexts));
          return { ok: false };
        }
        // An ended page only says that it waits. The record of its end says more.
        if (reset && observed.answered_at === undefined && withdrawn.has(senderKey)) {
          fencedTabs.delete(tabId);
          finishPresentationFence(tabId);
          return { ok: true };
        }
        withdrawn.delete(senderKey);
        const removed = reset ? new Set<number>() : withdrawOtherTabs(observed, contexts);
        if (reset && !remembered.has(tabId)) {
          const previousContext = contexts.find(context => context.sender_key === senderKey);
          if (previousContext) {
            remember(previousContext);
            const last = remembered.get(tabId);
            if (last) last.proven = observedDocuments.get(tabId) === observed
              && presentationFences.get(tabId) === presentationFence;
          }
        }
        const retained = contexts.filter((context) => context.tab_id !== tabId && !removed.has(context.tab_id)
          && !isWithdrawn(context.sender_key, context.page_epoch));
        const consent = currentConsent();
        if (!consent) return { ok: false };
        for (const context of withdrawn.values()) {
          if (context.tab_id !== tabId && context.consent_epoch === consent.consent_epoch
            && !retained.some(value => value.tab_id === context.tab_id)) {
            retained.push({ ...context, consent_epoch: context.consent_epoch });
          }
        }
        const accepted: CaptureContext = { ...observed, consent_epoch: consent.consent_epoch };
        retained.push(accepted);
        await publishContexts(retained, contexts, refusedNow);
        mayKeep ??= signedInAccount(withoutFenced(retained));
        if (observedDocuments.get(tabId) === observed) {
          fencedTabs.delete(tabId);
          if (!reset) remember(accepted);
          if (presentationFences.get(tabId) === presentationFence) finishPresentationFence(tabId);
        }
        return { ok: true };
      });
    })().catch(() => ({ ok: false })).then(result => {
      if (!reset) for (const listener of answerListeners) listener(mayKeep);
      sendResponse(result);
    });
    return true;
  };

  const contextForSender = async (sender: chrome.runtime.MessageSender) => {
    const { senderKey, tabId } = captureSender(sender, chromeApi.runtime.id);
    const contexts = await loadContexts();
    const context = contexts.find((candidate) => candidate.sender_key === senderKey);
    const observed = observedDocuments.get(tabId);
    return context === undefined || context.identity_conflict === true || fencedTabs.has(tabId)
      || observed && (observed.sender_key !== senderKey || observed.page_epoch !== context.page_epoch
        || observed.observed_platform_id !== context.observed_platform_id)
      || isWithdrawn(senderKey, context.page_epoch) ? null : structuredClone(context);
  };

  const clearContexts = () => {
    generation += 1;
    documentGenerations.clear();
    observedDocuments.clear();
    withdrawn.clear();
    fencedTabs.clear();
    clearPresentation();
    persistedContextTabs = null;
    notifyAccount();
    return contextQueue.run(async () => {
      const previous = await loadContexts();
      withdrawn.clear();
      return publishContexts([], previous);
    });
  };
  const refreshIdentity = (tabId: number, fence: PresentationFence) => {
    fence.refreshSent = true;
    void (async () => {
      await ensureReady();
      if (!allowsIdentity()) return;
      await chromeApi.tabs?.sendMessage?.(tabId, {
        type: PAGE_CONTROL_MESSAGE_TYPE, version: PAGE_CONTROL_VERSION, action: 'refresh_identity',
      }, { frameId: 0 });
    })().catch(() => {
      if (presentationFences.get(tabId) === fence) finishPresentationFence(tabId);
    });
  };
  const removeTab = (tabId: number, fenced = false) => {
    syncPresentationConsent();
    finishPresentationFence(tabId);
    let fence: PresentationFence | undefined;
    if (fenced) {
      fencedTabs.add(tabId);
      const last = remembered.get(tabId);
      if (last) last.proven = false;
      fence = createFence(() => {
        if (presentationFences.get(tabId) === fence) finishPresentationFence(tabId);
      });
      presentationFences.set(tabId, fence);
    } else {
      remembered.delete(tabId); fencedTabs.delete(tabId);
      for (const [key, context] of withdrawn) if (context.tab_id === tabId) withdrawn.delete(key);
    }
    const affectsIdentity = persistedContextTabs === null || persistedContextTabs.has(tabId)
      || observedDocuments.has(tabId);
    invalidateDocument(tabId);
    observedDocuments.delete(tabId);
    // Unknown restored membership remains conservative. Once loaded, lifecycle
    // changes to unrelated setup tabs cannot invalidate the creator context.
    if (affectsIdentity) notifyAccount();
    void (async () => {
      // A tab lifecycle event can be the event that wakes a cold MV3 worker.
      // Wait until persisted consent has been restored before filtering durable
      // session contexts by consent_epoch, otherwise the controller's fresh
      // default epoch can erase valid contexts from the previous worker.
      await ensureReady();
      return contextQueue.run(async () => {
        const contexts = await loadContexts();
        if (!fenced) for (const [key, context] of withdrawn) if (context.tab_id === tabId) withdrawn.delete(key);
        if (fence && presentationFences.get(tabId) === fence) {
          if (!remembered.has(tabId)) {
            const previous = contexts.find(context => context.tab_id === tabId);
            if (previous) remember(previous);
          }
          const last = remembered.get(tabId);
          if (last) {
            if (!fence.refreshSent) { last.proven = false; refreshIdentity(tabId, fence); }
          } else finishPresentationFence(tabId);
        }
        const retained = contexts.filter((context) => context.tab_id !== tabId);
        await publishContexts(retained, contexts);
      });
    })().catch(() => undefined);
    if (fence && remembered.has(tabId)) refreshIdentity(tabId, fence);
  };
  const tabRemoved = (tabId: number) => removeTab(tabId);
  const tabUpdated = (tabId: number, changeInfo: chrome.tabs.OnUpdatedInfo) => {
    if (changeInfo.status === 'loading' || changeInfo.url !== undefined) removeTab(tabId, true);
    if (changeInfo.status === 'complete') {
      // Browser loading events can also occur without replacing the top-level
      // document. Re-observe through its current content bridge after clearing;
      // never restore a cached identity from a previous document.
      void (async () => {
        await ensureReady();
        await contextQueue.drain();
        if (!allowsIdentity()) return;
        await chromeApi.tabs?.sendMessage?.(tabId, {
          type: PAGE_CONTROL_MESSAGE_TYPE,
          version: PAGE_CONTROL_VERSION,
          action: 'refresh_identity',
        }, { frameId: 0 });
      })().catch(() => undefined);
    }
  };
  const resetSession = () => { void clearContexts().catch(() => undefined); };

  const presentedContexts = async () => {
    for (;;) {
      syncPresentationConsent();
      // Wait outside the capture queue so a post-fence reset can prove its document.
      while (presentationFences.size) await Promise.all([...presentationFences.values()].map(fence => fence.promise));
      const presented = await contextQueue.run(async () => {
        const contexts = await loadContexts();
        return contexts.map(context => {
          const last = remembered.get(context.tab_id);
          if (context.observed_platform_id === null && last?.proven && last.sender_key === context.sender_key) return last;
          const observed = observedDocuments.get(context.tab_id);
          return observed && observed.sender_key !== context.sender_key
            ? { ...context, observed_platform_id: null, answered_at: undefined } : context;
        });
      });
      if (!presentationFences.size) return presented;
    }
  };

  const withoutFenced = (contexts: CaptureContext[]) => contexts.map(context => context.observed_platform_id !== null
    && (fencedTabs.has(context.tab_id) || isWithdrawn(context.sender_key, context.page_epoch))
    ? { ...context, observed_platform_id: null, answered_at: undefined } : context);
  const confirmedContexts = async (): Promise<CaptureContext[]> => {
    while (presentationFences.size) await Promise.all([...presentationFences.values()].map(fence => fence.promise));
    const contexts = await contextQueue.run(loadContexts);
    return presentationFences.size ? confirmedContexts() : withoutFenced(contexts);
  };

  return Object.freeze({
    async currentAccountId() { return signedInAccount(await confirmedContexts()); },
    async currentProfile() {
      const contexts = await confirmedContexts();
      const accountId = signedInAccount(contexts);
      if (accountId === null) return null;
      const observed = contexts.findLast(context => context.observed_platform_id === accountId);
      return { creator_account_id: accountId, ...profileLabels(observed) };
    },
    async presentedAccountId() { return signedInAccount(await presentedContexts()); },
    async presentedProfile() {
      const contexts = await presentedContexts();
      const accountId = signedInAccount(contexts);
      if (accountId === null) return null;
      return { creator_account_id: accountId,
        ...profileLabels(contexts.findLast(context => context.observed_platform_id === accountId)) };
    },
    /** Who is signed in as far as the pages have said so. It doesn't wait for a page that loads. */
    async signedIn(): Promise<SignedIn> {
      const contexts = withoutFenced(await contextQueue.run(loadContexts));
      const tabs: SignedIn['tabs'] = new Map();
      for (const context of contexts) {
        if (context.incognito || fencedTabs.has(context.tab_id) || awaitsName(context)) continue;
        tabs.set(context.tab_id, {
          says: counts(context) ? 'account' : context.signed_out && !isOutdated(context, contexts) ? 'nobody' : null,
          endedAt: context.signed_out || context.identity_conflict ? context.answered_at
            : context.observed_platform_id !== null && !counts(context) ? refused.ordinary : undefined });
      }
      return { accountId: signedInAccount(contexts), tabs };
    },
    onAccountChange(listener: () => void) { accountListeners.add(listener); return () => accountListeners.delete(listener); },
    /** Tells after each answer about the account which one a connection to the app may belong to. */
    onAnswer(listener: (accountId: string | null) => void) { answerListeners.add(listener); return () => answerListeners.delete(listener); },
    clearContexts,
    contextFor(sender: chrome.runtime.MessageSender) {
      return contextQueue.run(() => contextForSender(sender));
    },
    withCaptureContext<T>(sender: chrome.runtime.MessageSender, work: (context: CaptureContext | null, assertCurrent: () => void) => T | Promise<T>) {
      if (typeof work !== 'function') throw new TypeError('Capture context work is required');
      return contextQueue.run(async () => {
        const { tabId } = captureSender(sender, chromeApi.runtime.id);
        const snapshot = { generation, documentGeneration: documentGenerations.get(tabId) ?? 0,
          consentEpoch: currentConsent()?.consent_epoch };
        return { ...snapshot, tabId, context: await contextForSender(sender) };
      }).then((snapshot) => work(snapshot.context, () => {
        if (snapshot.generation !== generation
          || snapshot.consentEpoch !== currentConsent()?.consent_epoch
          || snapshot.documentGeneration !== (documentGenerations.get(snapshot.tabId) ?? 0)) {
          throw Object.assign(new Error('stale_capture_context'), { code: 'stale_capture_context', retryable: false });
        }
      }));
    },
    register() {
      if (registered) return;
      chromeApi.runtime.onMessage.addListener(internalListener);
      chromeApi.tabs?.onRemoved?.addListener(tabRemoved);
      chromeApi.tabs?.onUpdated?.addListener(tabUpdated);
      chromeApi.runtime.onStartup?.addListener(resetSession);
      chromeApi.runtime.onInstalled?.addListener(resetSession);
      registered = true;
    },
    unregister() {
      if (!registered) return;
      chromeApi.runtime.onMessage.removeListener?.(internalListener);
      chromeApi.tabs?.onRemoved?.removeListener?.(tabRemoved);
      chromeApi.tabs?.onUpdated?.removeListener?.(tabUpdated);
      chromeApi.runtime.onStartup?.removeListener?.(resetSession);
      chromeApi.runtime.onInstalled?.removeListener?.(resetSession);
      registered = false;
    },
  });
}
