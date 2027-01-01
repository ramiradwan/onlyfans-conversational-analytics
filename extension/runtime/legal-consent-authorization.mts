import { isActiveMode, type ActiveMode, type ConsentState } from './consent-state.mts';
import type { ActivationEvidenceStore, EvidenceRecord, ModeRecord } from './activation-evidence.mts';
import { MODE_EVIDENCE_RECORD_SCHEMA, validateActivationEnvelopeV2 } from './activation-evidence.mts';
import { authorizationScope, coversScope, sameInstrument, validateLegalInstrumentBindings } from './legal-instruments.mts';
import { legalReleaseBindings } from './legal-release-bindings.mts';

export { authorizationScope } from './legal-instruments.mts';

type EvidenceReader = Pick<ActivationEvidenceStore, 'event'>;

export function modeRecordAuthorizes(
  record: EvidenceRecord | null, mode: ActiveMode, bindings: unknown,
): record is ModeRecord {
  try {
    if (record?.schema !== MODE_EVIDENCE_RECORD_SCHEMA || record.record_type !== 'mode_envelope') return false;
    const envelope = validateActivationEnvelopeV2(record.envelope);
    const binding = validateLegalInstrumentBindings(bindings);
    return envelope.event_id === record.event_id
      && envelope.selected_mode === mode
      && envelope.locale === binding.instruments.terms_of_service.locale
      && coversScope(binding, mode, envelope.presented_instruments, record.authorization_scope);
  } catch {
    return false;
  }
}

export async function persistedModeRecordAuthorizes(
  record: EvidenceRecord | null, mode: ActiveMode, bindings: unknown, evidenceStore: EvidenceReader,
) {
  if (!modeRecordAuthorizes(record, mode, bindings)) return false;
  const [terms, risk] = await Promise.all([
    evidenceStore.event(record.terms_event_id),
    evidenceStore.event(record.risk_event_id),
  ]);
  const { actions, presented_instruments: instruments } = record.envelope;
  return terms?.record_type === 'pre_mode' && terms.legal_meaning === 'terms'
    && terms.event_id === record.terms_event_id && terms.occurred_at === actions.terms.timestamp
    && sameInstrument(terms.instrument, instruments.terms_of_service)
    && risk?.record_type === 'pre_mode' && risk.legal_meaning === 'risk_disclosure'
    && risk.event_id === record.risk_event_id && risk.occurred_at === actions.risk_disclosure.timestamp
    && sameInstrument(risk.instrument, instruments.risk_disclosure);
}

export class LegalConsentAuthorization {
  private readonly evidenceStore: EvidenceReader;
  private readonly bindings: () => unknown;

  constructor({ evidenceStore, bindings = legalReleaseBindings }: { evidenceStore: EvidenceReader; bindings?: () => unknown }) {
    if (typeof evidenceStore?.event !== 'function' || typeof bindings !== 'function') {
      throw new TypeError('Legal consent authorization requires evidence and release bindings');
    }
    this.evidenceStore = evidenceStore;
    this.bindings = bindings;
  }

  async recordAuthorizes(eventId: string | null, mode: ActiveMode) {
    if (typeof eventId !== 'string') return false;
    try {
      const record = await this.evidenceStore.event(eventId);
      return record?.event_id === eventId
        && await persistedModeRecordAuthorizes(record, mode, this.bindings(), this.evidenceStore);
    } catch {
      return false;
    }
  }

  currentScope(mode: ActiveMode) {
    try { return authorizationScope(this.bindings(), mode); } catch { return null; }
  }

  async authorizeTransition({ currentState, requestedMode, evidenceEventId = null }: {
    currentState: ConsentState; requestedMode: ActiveMode; evidenceEventId?: string | null;
  }) {
    if (!isActiveMode(requestedMode)) return true;
    const eventId = evidenceEventId ?? (currentState?.mode === requestedMode
      ? currentState.authorization_event_id : null);
    return this.recordAuthorizes(eventId, requestedMode);
  }

  async authorizeResume({ resumeMode, currentState }: { resumeMode: ActiveMode; currentState: ConsentState }) {
    return currentState?.mode === 'paused'
      && this.recordAuthorizes(currentState.authorization_event_id, resumeMode);
  }

  async reconcileActiveMode({ mode, state }: { mode: ActiveMode; state: ConsentState }) {
    return this.recordAuthorizes(state?.authorization_event_id, mode);
  }
}
