import { isRecord } from '../contracts/values.mts';
import {
  UI_SNAPSHOT_MESSAGE_TYPE,
  LEGAL_ACTIVATION_STATUS_MESSAGE_TYPE,
  LEGAL_ACCEPT_TERMS_MESSAGE_TYPE,
  LEGAL_ACKNOWLEDGE_RISK_MESSAGE_TYPE,
  LEGAL_ACTIVATE_SOFTWARE_MESSAGE_TYPE,
  LEGAL_CHOOSE_MODE_MESSAGE_TYPE,
  LEGAL_AUDIT_EXPORT_MESSAGE_TYPE,
} from '../contracts/browser.mts';
import { allowsUiMessage } from './ui-surfaces.mts';
import type { ConsentController, LegalOperation } from './consent-controller.mts';
import { isActiveMode, type ActiveMode } from './consent-state.mts';
import { type LegalBindings, coversInstrument, coversSetup, validateLegalInstrumentBindings } from './legal-instruments.mts';
import { SerialExecutor } from './operation-scope.mts';
import {
  type ActivationEvidenceStore, type ActivationEventType, type EvidenceRecord, type PreModeRecord,
  isActionTimestamp, isEventType,
} from './activation-evidence.mts';
import {
  authorizationScope,
  persistedModeRecordAuthorizes,
} from './legal-consent-authorization.mts';

export const LEGAL_ACTIVATION_FLOW_STORAGE_KEY = 'ofca_legal_activation_flow_v1';

interface Flow {
  schema: 'ofca-legal-activation-flow/v1';
  binding_scope: string | null;
  terms_reacceptance_required: boolean;
  transaction_id: string;
  terms_event_id: string | null;
  risk_event_id: string | null;
  stage: 'pre_mode' | 'mode_selection';
  pending_mode: ActiveMode | null;
  pending_event_type: ActivationEventType | null;
  pending_occurred_at: string | null;
  mode_review_transaction_id: string | null;
  completed_mode: ActiveMode | null;
  completed_event_id: string | null;
}

interface FlowOptions {
  termsEventId?: string | null;
  riskEventId?: string | null;
  stage?: Flow['stage'];
  bindingScope?: string | null;
  termsReacceptanceRequired?: boolean;
}

interface ReviewAction {
  transactionId?: string | undefined;
  occurredAt?: string | undefined;
  consentEpoch?: unknown;
}

const freshFlow = ({ termsEventId = null, riskEventId = null, stage = 'pre_mode', bindingScope = null, termsReacceptanceRequired = false }: FlowOptions = {}): Flow => ({
  schema: 'ofca-legal-activation-flow/v1',
  binding_scope: bindingScope,
  terms_reacceptance_required: termsReacceptanceRequired,
  transaction_id: crypto.randomUUID(),
  terms_event_id: termsEventId,
  risk_event_id: riskEventId,
  stage,
  pending_mode: null,
  pending_event_type: null,
  pending_occurred_at: null,
  mode_review_transaction_id: null,
  completed_mode: null,
  completed_event_id: null,
});

function validFlow(value: unknown): Flow {
  if (
    !isRecord(value)
    || value.schema !== 'ofca-legal-activation-flow/v1'
    || typeof value.transaction_id !== 'string'
    || (value.stage !== 'pre_mode' && value.stage !== 'mode_selection')
  ) return freshFlow();

  const pendingMode = isActiveMode(value.pending_mode) ? value.pending_mode : null;
  const pendingEventType = isEventType(value.pending_event_type)
    ? value.pending_event_type
    : null;
  return {
    schema: value.schema,
    binding_scope: typeof value.binding_scope === 'string' ? value.binding_scope : null,
    terms_reacceptance_required: value.terms_reacceptance_required === true,
    transaction_id: value.transaction_id,
    terms_event_id: typeof value.terms_event_id === 'string' ? value.terms_event_id : null,
    risk_event_id: typeof value.risk_event_id === 'string' ? value.risk_event_id : null,
    stage: value.stage,
    pending_mode: pendingMode,
    pending_event_type: pendingMode === null ? null : pendingEventType,
    pending_occurred_at: pendingMode !== null && isActionTimestamp(value.pending_occurred_at) ? value.pending_occurred_at : null,
    mode_review_transaction_id: typeof value.mode_review_transaction_id === 'string' ? value.mode_review_transaction_id : null,
    completed_mode: isActiveMode(value.completed_mode) ? value.completed_mode : null,
    completed_event_id: typeof value.completed_event_id === 'string'
      ? value.completed_event_id
      : null,
  };
}

function preModeEventMatches(
  record: EvidenceRecord | null | undefined, meaning: PreModeRecord['legal_meaning'], binding: LegalBindings,
): record is PreModeRecord {
  return record?.record_type === 'pre_mode'
    && record.legal_meaning === meaning
    && coversInstrument(binding, meaning === 'terms' ? 'terms_of_service' : meaning, record.instrument);
}

function checkReview(flow: Flow, transactionId: string | undefined) {
  if (transactionId !== undefined && transactionId !== flow.transaction_id) throw new Error('Consent review changed');
}

function boundOrigin(scope: string | null) {
  if (scope === null) return;
  try {
    const binding: unknown = JSON.parse(scope);
    return isRecord(binding) ? binding.public_origin : undefined;
  } catch { return undefined; }
}

interface LegalActivationOptions {
  chromeApi?: typeof chrome;
  consentController: Pick<ConsentController, 'status' | 'setMode' | 'reconcile'> & Partial<Pick<ConsentController, 'runLegalOperation'>>;
  evidenceStore: ActivationEvidenceStore;
  bindings: () => unknown;
}
export type LegalStatus = Awaited<ReturnType<LegalActivationController['status']>>;

export class LegalActivationController {
  private readonly chromeApi: typeof chrome;
  private readonly consentController: LegalActivationOptions['consentController'];
  private readonly evidenceStore: ActivationEvidenceStore;
  private readonly bindings: () => unknown;
  private readonly queue = new SerialExecutor();
  private registered = false;

  constructor({ chromeApi = globalThis.chrome, consentController, evidenceStore, bindings }: LegalActivationOptions) {
    if (!chromeApi?.runtime?.onMessage || !chromeApi?.storage?.local) {
      throw new TypeError('Legal activation controller requires Chrome runtime/storage');
    }
    if (typeof consentController?.setMode !== 'function' || typeof consentController?.status !== 'function') {
      throw new TypeError('Legal activation controller requires a consent controller');
    }
    if (typeof evidenceStore?.event !== 'function') {
      throw new TypeError('Legal activation controller requires an evidence store');
    }
    if (typeof bindings !== 'function') {
      throw new TypeError('Legal activation controller requires a release-binding provider');
    }
    this.chromeApi = chromeApi;
    this.consentController = consentController;
    this.evidenceStore = evidenceStore;
    this.bindings = bindings;
  }

  register() {
    if (this.registered) return;
    this.chromeApi.runtime.onMessage.addListener(this.#onMessage.bind(this));
    this.registered = true;
  }

  #binding() {
    const candidate = this.bindings();
    return candidate === null ? null : validateLegalInstrumentBindings(candidate);
  }

  async #storedFlow() {
    const saved = await this.chromeApi.storage.local.get([LEGAL_ACTIVATION_FLOW_STORAGE_KEY]);
    return validFlow(saved?.[LEGAL_ACTIVATION_FLOW_STORAGE_KEY]);
  }

  async #flow(binding: LegalBindings | null) {
    const flow = await this.#storedFlow();
    if (binding === null) return flow;
    const scope = authorizationScope(binding, 'preview');
    const [terms, risk] = await Promise.all([
      flow.terms_event_id === null ? this.evidenceStore.preModeEvent?.(flow.transaction_id, 'terms') : this.evidenceStore.event(flow.terms_event_id),
      flow.risk_event_id === null ? this.evidenceStore.preModeEvent?.(flow.transaction_id, 'risk') : this.evidenceStore.event(flow.risk_event_id),
    ]);
    const termsCurrent = preModeEventMatches(terms, 'terms', binding);
    const riskCurrent = preModeEventMatches(risk, 'risk_disclosure', binding);
    if (flow.binding_scope !== scope && coversSetup(binding, flow.binding_scope) && termsCurrent && riskCurrent) {
      // Only a committed mode choice may reuse its gesture across editions.
      // Rotate the review ID to invalidate open tabs showing the previous offer.
      const committed = flow.pending_mode !== null && flow.pending_event_type !== null
        && await this.evidenceStore.hasModeChoice(flow.transaction_id, flow.pending_event_type, flow.pending_mode);
      return this.#saveFlow({
        ...flow, binding_scope: scope, terms_event_id: terms.event_id, risk_event_id: risk.event_id,
        ...(!committed && {
          transaction_id: crypto.randomUUID(), pending_mode: null, pending_event_type: null, pending_occurred_at: null,
          mode_review_transaction_id: flow.completed_event_id !== null ? flow.mode_review_transaction_id : null,
        }),
      });
    }
    if (
      flow.binding_scope === scope
      && (flow.terms_event_id === null || termsCurrent)
      && (flow.risk_event_id === null || riskCurrent)
    ) {
      const termsId = termsCurrent ? terms.event_id : null;
      const riskId = riskCurrent ? risk.event_id : null;
      if (termsId === flow.terms_event_id && riskId === flow.risk_event_id) return flow;
      return this.#saveFlow({ ...flow, terms_event_id: termsId, risk_event_id: riskId });
    }
    const sameOrigin = boundOrigin(flow.binding_scope) === binding.public_origin;
    return this.#saveFlow(freshFlow({
      termsEventId: sameOrigin && termsCurrent ? terms.event_id : null,
      riskEventId: sameOrigin && riskCurrent ? risk.event_id : null,
      bindingScope: scope,
      termsReacceptanceRequired: flow.terms_reacceptance_required || Boolean(terms && (!termsCurrent || !sameOrigin)),
    }));
  }

  async #saveFlow(flow: Flow) {
    await this.chromeApi.storage.local.set({ [LEGAL_ACTIVATION_FLOW_STORAGE_KEY]: flow });
    return structuredClone(flow);
  }

  #run<T>(work: (context: LegalOperation) => Promise<T>): Promise<T> {
    if (typeof this.consentController.runLegalOperation === 'function') {
      return this.consentController.runLegalOperation(work);
    }
    return this.queue.run(() => work({
      readConsent: async () => (await this.consentController.status()).consent,
      authorizationStatus: () => this.consentController.status(),
      status: () => this.consentController.status(),
      signal: new AbortController().signal,
      reconcile: () => this.consentController.reconcile(),
      setMode: (mode, options) => this.consentController.setMode(mode, options),
      assertCurrent: () => {},
    }));
  }

  // Reading evidence can pause consent. Read both projections in the same
  // queue slot, with permissions and delivery state sampled after reconciliation.
  #snapshot<T>(read: (context: LegalOperation) => Promise<T>) {
    return this.#run(async context => {
      const legal = await this.#statusLocked(context);
      context.assertCurrent();
      const status = await read(context);
      context.assertCurrent();
      return { status, legal };
    });
  }

  async authorizationSnapshot() {
    const { status, legal } = await this.#snapshot(context => context.authorizationStatus());
    return { consent: status, legal };
  }

  surfaceSnapshot() {
    return this.#snapshot(context => context.status());
  }

  status() { return this.#run((context) => this.#statusLocked(context)); }
  acceptTerms(action: ReviewAction = {}) { return this.#run((context) => this.#acceptTermsLocked(context, action)); }
  acknowledgeRisk(action: ReviewAction = {}) { return this.#run((context) => this.#acknowledgeRiskLocked(context, action)); }
  activateSoftware(review: ReviewAction = {}) { return this.#run((context) => this.#activateSoftwareLocked(context, review)); }
  chooseMode(mode: ActiveMode, action: ReviewAction = {}) { return this.#run((context) => this.#chooseModeLocked(mode, context, action)); }
  exportAuditTrail() { return this.#run(() => this.evidenceStore.exportAuditTrail()); }

  async #statusLocked(context: LegalOperation) {
    const binding = this.#binding();
    let consent = await context.readConsent();
    const currentMode = isActiveMode(consent.mode) ? consent.mode : null;
    const resumeMode = consent.mode === 'paused'
      && isActiveMode(consent.resume_mode)
      ? consent.resume_mode
      : null;
    const authorizationMode = currentMode ?? resumeMode;
    let flow;
    let requiresReauthorization;
    try {
      flow = await this.#flow(binding);
      requiresReauthorization = authorizationMode !== null
        && !await persistedModeRecordAuthorizes(
          consent.authorization_event_id
            ? await this.evidenceStore.event(consent.authorization_event_id) : null,
          authorizationMode, binding, this.evidenceStore,
        );
    } catch (error) {
      if (currentMode !== null) await context.reconcile();
      throw error;
    }
    if (currentMode !== null && requiresReauthorization) {
      await context.reconcile();
      consent = await context.readConsent();
    }
    return {
      schema: 'ofca-legal-activation-status/v1',
      configured: binding !== null,
      bindings: binding === null ? null : {
        public_origin: binding.public_origin,
        instruments: structuredClone(binding.instruments),
      },
      flow,
      consent_mode: consent.mode,
      requires_reauthorization: requiresReauthorization,
    };
  }

  async #acceptTermsLocked(context: LegalOperation, { transactionId, occurredAt }: ReviewAction) {
    const binding = this.#binding();
    if (binding === null) throw new Error('Legal instrument bindings are not configured');
    const flow = await this.#flow(binding);
    context.assertCurrent();
    checkReview(flow, transactionId);
    if (flow.terms_event_id !== null) return this.#statusLocked(context);
    const record = await this.evidenceStore.recordTermsAcceptance({
      transactionId: flow.transaction_id,
      bindings: binding,
      occurredAt,
    });
    flow.terms_event_id = record.event_id;
    await this.#saveFlow(flow);
    context.assertCurrent();
    return this.#statusLocked(context);
  }

  async #acknowledgeRiskLocked(context: LegalOperation, { transactionId, occurredAt }: ReviewAction) {
    const binding = this.#binding();
    if (binding === null) throw new Error('Legal instrument bindings are not configured');
    const flow = await this.#flow(binding);
    context.assertCurrent();
    checkReview(flow, transactionId);
    if (flow.risk_event_id !== null) return this.#statusLocked(context);
    const record = await this.evidenceStore.recordRiskAcknowledgment({
      transactionId: flow.transaction_id,
      bindings: binding,
      occurredAt,
    });
    flow.risk_event_id = record.event_id;
    await this.#saveFlow(flow);
    context.assertCurrent();
    return this.#statusLocked(context);
  }

  async #activateSoftwareLocked(context: LegalOperation, { transactionId }: ReviewAction) {
    const binding = this.#binding();
    if (binding === null) throw new Error('Legal instrument bindings are not configured');
    const flow = await this.#flow(binding);
    context.assertCurrent();
    checkReview(flow, transactionId);
    if (flow.terms_event_id === null || flow.risk_event_id === null) {
      throw new Error('Terms and risk actions must be completed first');
    }
    if (flow.stage === 'mode_selection') return this.#statusLocked(context);
    flow.stage = 'mode_selection';
    await this.#saveFlow(flow);
    context.assertCurrent();
    return this.#statusLocked(context);
  }

  async #chooseModeLocked(mode: ActiveMode, context: LegalOperation, { transactionId, occurredAt, consentEpoch }: ReviewAction) {
    if (!isActiveMode(mode)) throw new Error('Legal mode choice must be preview or full');
    const binding = this.#binding();
    if (binding === null) throw new Error('Legal instrument bindings are not configured');
    let flow = await this.#flow(binding);
    if (
      flow.stage !== 'mode_selection'
      || flow.terms_event_id === null
      || flow.risk_event_id === null
    ) {
      throw new Error('Activate Software must complete before mode choice');
    }

    const { terms_event_id, risk_event_id } = flow;
    const statusBefore = await context.authorizationStatus();
    const consent = statusBefore.consent;
    context.assertCurrent();
    const retryingReview = transactionId === flow.mode_review_transaction_id
      && (flow.pending_mode === mode || (flow.completed_mode === mode && consent.mode === mode));
    if (!retryingReview) checkReview(flow, transactionId);
    if (statusBefore.onlyfans_permission === false || (mode === 'full' && statusBefore.local_service_permission === false)) {
      throw new Error('Required site access is missing');
    }
    if (
      flow.completed_mode === mode
      && flow.completed_event_id !== null
      && consent.mode === mode
      && (consent.authorization_event_id === undefined || consent.authorization_event_id === flow.completed_event_id)
    ) {
      const prior = await this.evidenceStore.event(flow.completed_event_id);
      if (!prior || prior.record_type !== 'mode_envelope'
        || !await persistedModeRecordAuthorizes(prior, mode, binding, this.evidenceStore)) {
        throw new Error('Saved Legal mode-choice retry state is inconsistent');
      }
      const status = await context.setMode(mode, {
        evidenceEventId: prior.event_id,
      });
      return { status, evidence: structuredClone(prior.envelope), retried: true };
    }

    if (consentEpoch !== undefined && consentEpoch !== consent.consent_epoch
      && !(flow.pending_mode === mode && consent.mode === mode)) throw new Error('Consent review changed');

    if (flow.pending_mode !== null && flow.pending_mode !== mode) {
      throw new Error('A different Legal mode choice is already pending');
    }

    if (flow.pending_mode === null) {
      const reviewTransactionId = flow.transaction_id;
      let eventType: ActivationEventType = 'initial_activation';
      if (flow.terms_reacceptance_required) {
        eventType = 'terms_reacceptance';
      } else if (consent.mode === 'preview' && mode === 'full') {
        eventType = 'mode_upgrade';
        if (flow.completed_mode === 'preview') {
          flow = freshFlow({
            termsEventId: flow.terms_event_id,
            riskEventId: flow.risk_event_id,
            stage: 'mode_selection',
            bindingScope: flow.binding_scope,
          });
        }
      } else if (consent.mode === 'revoked' || consent.mode === 'paused') {
        eventType = 'reauthorization';
        if (flow.completed_mode !== null) {
          flow = freshFlow({
            termsEventId: flow.terms_event_id,
            riskEventId: flow.risk_event_id,
            stage: 'mode_selection',
            bindingScope: flow.binding_scope,
          });
        }
      }
      flow.pending_mode = mode;
      flow.pending_event_type = eventType;
      flow.pending_occurred_at = occurredAt ?? null;
      flow.mode_review_transaction_id = reviewTransactionId;
      await this.#saveFlow(flow);
    }

    if (!isEventType(flow.pending_event_type)) {
      throw new Error('Saved Legal mode-choice event type is inconsistent');
    }
    context.assertCurrent();
    const record = await this.evidenceStore.recordModeChoice({
      transactionId: flow.transaction_id,
      eventType: flow.pending_event_type,
      selectedMode: mode,
      termsEventId: terms_event_id,
      riskEventId: risk_event_id,
      bindings: binding,
      occurredAt: flow.pending_occurred_at ?? undefined,
    });
    const status = await context.setMode(mode, {
      evidenceEventId: record.event_id,
    });
    flow.pending_mode = null;
    flow.pending_event_type = null;
    flow.pending_occurred_at = null;
    flow.completed_mode = mode;
    flow.completed_event_id = record.event_id;
    flow.terms_reacceptance_required = false;
    await this.#saveFlow(flow);
    return { status, evidence: record.envelope, retried: false };
  }

  #onMessage(message: unknown, sender: chrome.runtime.MessageSender, sendResponse: (message: unknown) => void) {
    if (!isRecord(message) || !allowsUiMessage(sender, message, this.chromeApi)) return false;
    const { transactionId, occurredAt, consentEpoch } = message;
    const keys = Object.keys(message);
    const scoped = typeof transactionId === 'string';
    const action: ReviewAction = {
      transactionId: scoped ? transactionId : undefined,
      occurredAt: isActionTimestamp(occurredAt) ? occurredAt : undefined,
      consentEpoch,
    };
    const reply = (promise: Promise<unknown>) => {
      void promise.then(
        (result) => sendResponse({ ok: true, result }),
        (error: unknown) => sendResponse({ ok: false, code: error instanceof Error ? error.message : 'activation_unavailable' }),
      );
      return true;
    };
    if (keys.length === 1) {
      if (message.type === UI_SNAPSHOT_MESSAGE_TYPE) return reply(this.surfaceSnapshot());
      if (message.type === LEGAL_ACTIVATION_STATUS_MESSAGE_TYPE) return reply(this.status());
      if (message.type === LEGAL_AUDIT_EXPORT_MESSAGE_TYPE) return reply(this.exportAuditTrail());
    }
    if ((keys.length === 1 || (scoped && isActionTimestamp(occurredAt) && keys.length === 3))) {
      if (message.type === LEGAL_ACCEPT_TERMS_MESSAGE_TYPE) return reply(this.acceptTerms(action));
      if (message.type === LEGAL_ACKNOWLEDGE_RISK_MESSAGE_TYPE) return reply(this.acknowledgeRisk(action));
    }
    if (message.type === LEGAL_ACTIVATE_SOFTWARE_MESSAGE_TYPE && (keys.length === 1 || (scoped && keys.length === 2))) {
      return reply(this.activateSoftware(action));
    }
    if (
      message.type === LEGAL_CHOOSE_MODE_MESSAGE_TYPE
      && isActiveMode(message.mode)
      && (keys.length === 2 || (scoped && isActionTimestamp(occurredAt) && 'consentEpoch' in message && keys.length === 5))
    ) return reply(this.chooseMode(message.mode, action));
    return false;
  }
}
