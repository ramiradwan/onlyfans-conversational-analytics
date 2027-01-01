import { isRecord } from '../contracts/values.mts';
import {
  LEGAL_ACTIVATION_SCHEMA_VERSION,
  exactKeys,
  validateInstruments,
  validateInstrument,
  sameInstrument,
  type Instruments,
  type LegalInstrument,
  coversInstrument,
  coversScope,
  recordedScope,
  validateLegalInstrumentBindings,
} from './legal-instruments.mts';
import { isActiveMode, isUuid, type ActiveMode } from './consent-state.mts';
import { extensionDatabaseNames } from './local-data.mts';

export const ACTIVATION_EVIDENCE_DATABASE_NAME = 'ofca_legal_evidence_v1';
export const ACTIVATION_EVIDENCE_DATABASE_VERSION = 1;
export const ACTIVATION_EVIDENCE_STORE = 'records';
export const PRE_MODE_EVIDENCE_SCHEMA = 'ofca-pre-mode-legal-evidence/v1';
const LEGACY_MODE_RECORD_SCHEMA = 'ofca-mode-legal-evidence/v1';
export const MODE_EVIDENCE_RECORD_SCHEMA = 'ofca-mode-legal-evidence/v2';

const SEMVER = /^[0-9]+\.[0-9]+\.[0-9]+$/;
const LOCALE = /^[a-z]{2}(?:-[A-Z]{2})?$/;
const EVENT_TYPES = ['initial_activation', 'mode_upgrade', 'terms_reacceptance', 'reauthorization'] as const;
export type ActivationEventType = typeof EVENT_TYPES[number];

export function isEventType(value: unknown): value is ActivationEventType {
  return EVENT_TYPES.some(type => type === value);
}

type Meaning = 'terms' | 'risk_disclosure';
type Action<T extends string> = { action: T; timestamp: string };
export interface ActivationEnvelope {
  schema_version: typeof LEGAL_ACTIVATION_SCHEMA_VERSION;
  event_id: string;
  event_type: ActivationEventType;
  occurred_at: string;
  software_version: string;
  selected_mode: ActiveMode;
  locale: string;
  actions: {
    terms: Action<'accepted' | 'previously_accepted'>;
    risk_disclosure: Action<'acknowledged' | 'previously_acknowledged'>;
    extension_data_handling: Action<'affirmatively_authorized' | 'preview_only'>;
  };
  presented_instruments: Instruments;
}

interface StoredEvent {
  record_key: string;
  event_id: string;
  transaction_id: string;
  occurred_at: string;
}

export interface PreModeRecord extends StoredEvent {
  schema: typeof PRE_MODE_EVIDENCE_SCHEMA;
  record_type: 'pre_mode';
  legal_meaning: Meaning;
  action: 'accepted' | 'acknowledged';
  software_version: string;
  locale: string;
  instrument: LegalInstrument;
}

interface ModeEvidence extends StoredEvent {
  record_type: 'mode_envelope';
  terms_event_id: string;
  risk_event_id: string;
  envelope: ActivationEnvelope;
}

// Older installations stored the same activation envelope without an
// authorization scope. Preserve it for audit without upgrading the record.
interface LegacyModeRecord extends ModeEvidence {
  schema: typeof LEGACY_MODE_RECORD_SCHEMA;
}

export interface ModeRecord extends ModeEvidence {
  schema: typeof MODE_EVIDENCE_RECORD_SCHEMA;
  authorization_scope: string;
}

export type EvidenceRecord = PreModeRecord | LegacyModeRecord | ModeRecord;
interface RecordOptions {
  transactionId: string;
  bindings: unknown;
  occurredAt?: string | undefined;
}

interface ModeOptions extends RecordOptions {
  eventType: ActivationEventType;
  selectedMode: ActiveMode;
  termsEventId: string;
  riskEventId: string;
}

const clone = <T,>(value: T) => structuredClone(value);

function validTimestamp(value: unknown): value is string {
  return typeof value === 'string' && Number.isFinite(Date.parse(value));
}

export function isActionTimestamp(value: unknown): value is string {
  return validTimestamp(value) && new Date(value).toISOString() === value;
}

function validateUuid(value: unknown, label: string): asserts value is string {
  if (!isUuid(value)) throw new TypeError(`${label} must be an RFC 4122 UUIDv4`);
}

function requestResult<T>(request: IDBRequest<T>) {
  return new Promise<T>((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error('IndexedDB request failed'));
  });
}

function transactionCompletion(transaction: IDBTransaction) {
  return new Promise<void>((resolve, reject) => {
    transaction.oncomplete = () => resolve();
    transaction.onabort = () => reject(transaction.error ?? new Error('IndexedDB transaction aborted'));
    transaction.onerror = () => reject(transaction.error ?? new Error('IndexedDB transaction failed'));
  });
}

function openEvidenceDatabase(indexedDb: IDBFactory) {
  if (typeof indexedDb?.open !== 'function') throw new Error('Activation evidence requires IndexedDB');
  return new Promise<IDBDatabase>((resolve, reject) => {
    let abandoned = false;
    const request = indexedDb.open(
      ACTIVATION_EVIDENCE_DATABASE_NAME,
      ACTIVATION_EVIDENCE_DATABASE_VERSION,
    );
    request.onupgradeneeded = () => {
      const database = request.result;
      if (!database.objectStoreNames.contains(ACTIVATION_EVIDENCE_STORE)) {
        const store = database.createObjectStore(ACTIVATION_EVIDENCE_STORE, {
          keyPath: 'record_key',
        });
        store.createIndex('event_id', 'event_id', { unique: true });
        store.createIndex('transaction_id', 'transaction_id');
        store.createIndex('record_type', 'record_type');
        store.createIndex('occurred_at', 'occurred_at');
      }
    };
    request.onsuccess = () => {
      const database = request.result;
      if (abandoned) { database.close(); return; }
      database.onversionchange = () => database.close();
      resolve(database);
    };
    request.onerror = () => reject(
      request.error ?? new Error('Activation evidence database failed to open'),
    );
    request.onblocked = () => {
      abandoned = true;
      reject(new Error('Activation evidence database upgrade was blocked'));
    };
  });
}

function validatePreModeRecord(record: unknown, meaning: Meaning): asserts record is PreModeRecord {
  exactKeys(
    record,
    [
      'schema',
      'record_key',
      'record_type',
      'event_id',
      'transaction_id',
      'legal_meaning',
      'action',
      'occurred_at',
      'software_version',
      'locale',
      'instrument',
    ],
    `${meaning} evidence record`,
  );
  if (record.schema !== PRE_MODE_EVIDENCE_SCHEMA || record.record_type !== 'pre_mode') {
    throw new TypeError(`${meaning} evidence schema is invalid`);
  }
  validateUuid(record.event_id, `${meaning}.event_id`);
  validateUuid(record.transaction_id, `${meaning}.transaction_id`);
  if (record.legal_meaning !== meaning) throw new TypeError(`${meaning} evidence meaning is invalid`);
  const expectedAction = meaning === 'terms' ? 'accepted' : 'acknowledged';
  if (record.action !== expectedAction) throw new TypeError(`${meaning} evidence action is invalid`);
  if (!validTimestamp(record.occurred_at)) throw new TypeError(`${meaning} evidence timestamp is invalid`);
  if (typeof record.record_key !== 'string') throw new TypeError('Invalid record key');
  validateInstrument(record.instrument, 'instrument');
  if (typeof record.software_version !== 'string' || !SEMVER.test(record.software_version)) throw new TypeError(`${meaning} software version is invalid`);
  if (typeof record.locale !== 'string' || !LOCALE.test(record.locale)) throw new TypeError(`${meaning} locale is invalid`);
}

function assertEnvelope(envelope: unknown): asserts envelope is ActivationEnvelope {
  exactKeys(
    envelope,
    [
      'schema_version',
      'event_id',
      'event_type',
      'occurred_at',
      'software_version',
      'selected_mode',
      'locale',
      'actions',
      'presented_instruments',
    ],
    'activation evidence envelope',
  );
  if (envelope.schema_version !== LEGAL_ACTIVATION_SCHEMA_VERSION) {
    throw new TypeError('activation evidence schema_version must be 2.0');
  }
  validateUuid(envelope.event_id, 'activation evidence event_id');
  if (!isEventType(envelope.event_type)) throw new TypeError('activation evidence event_type is invalid');
  if (!validTimestamp(envelope.occurred_at)) throw new TypeError('activation evidence occurred_at is invalid');
  if (typeof envelope.software_version !== 'string' || !SEMVER.test(envelope.software_version)) throw new TypeError('activation evidence software_version is invalid');
  if (!isActiveMode(envelope.selected_mode)) throw new TypeError('activation evidence selected_mode is invalid');
  if (typeof envelope.locale !== 'string' || !LOCALE.test(envelope.locale)) throw new TypeError('activation evidence locale is invalid');

  exactKeys(envelope.actions, ['terms', 'risk_disclosure', 'extension_data_handling'], 'actions');
  exactKeys(envelope.actions.terms, ['action', 'timestamp'], 'actions.terms');
  exactKeys(envelope.actions.risk_disclosure, ['action', 'timestamp'], 'actions.risk_disclosure');
  exactKeys(
    envelope.actions.extension_data_handling,
    ['action', 'timestamp'],
    'actions.extension_data_handling',
  );
  if (envelope.actions.terms.action !== 'accepted' && envelope.actions.terms.action !== 'previously_accepted') {
    throw new TypeError('terms action is invalid');
  }
  if (envelope.actions.risk_disclosure.action !== 'acknowledged'
    && envelope.actions.risk_disclosure.action !== 'previously_acknowledged') {
    throw new TypeError('risk disclosure action is invalid');
  }
  if (!validTimestamp(envelope.actions.terms.timestamp)) throw new TypeError('terms timestamp is invalid');
  if (!validTimestamp(envelope.actions.risk_disclosure.timestamp)) throw new TypeError('risk timestamp is invalid');
  if (!validTimestamp(envelope.actions.extension_data_handling.timestamp)) {
    throw new TypeError('extension data-handling timestamp is invalid');
  }
  const expectedHandling = envelope.selected_mode === 'full'
    ? 'affirmatively_authorized'
    : 'preview_only';
  if (envelope.actions.extension_data_handling.action !== expectedHandling) {
    throw new TypeError(`selected_mode ${envelope.selected_mode} requires ${expectedHandling}`);
  }

  validateInstruments(envelope.presented_instruments, 'presented_instruments', 'presented_instruments');
}

export function validateActivationEnvelopeV2(envelope: unknown) {
  assertEnvelope(envelope);
  return clone(envelope);
}

function assertEvidenceRecord(value: unknown): asserts value is EvidenceRecord {
  if (isRecord(value) && value.record_type === 'pre_mode') {
    validatePreModeRecord(value, value.legal_meaning === 'terms' ? 'terms' : 'risk_disclosure');
    return;
  }
  if (!isRecord(value) || value.record_type !== 'mode_envelope' || typeof value.record_key !== 'string'
    || !(value.schema === MODE_EVIDENCE_RECORD_SCHEMA && typeof value.authorization_scope === 'string'
      || value.schema === LEGACY_MODE_RECORD_SCHEMA && !Object.hasOwn(value, 'authorization_scope'))
    || !isUuid(value.event_id) || !isUuid(value.transaction_id) || !isUuid(value.terms_event_id)
    || !isUuid(value.risk_event_id) || !validTimestamp(value.occurred_at)) {
    throw new TypeError('Invalid mode evidence record');
  }
  assertEnvelope(value.envelope);
}

function evidenceRecord(value: unknown) {
  assertEvidenceRecord(value);
  return value;
}

async function transactionGetByEventId(store: IDBObjectStore, eventId: string) {
  const keys = await requestResult(store.index('event_id').getAllKeys(eventId));
  if (keys.length === 0) return null;
  if (keys.length !== 1) throw new Error(`Activation evidence event_id ${eventId} is not unique`);
  const [key] = keys;
  if (key === undefined) throw new Error('Missing activation record key');
  return evidenceRecord(await requestResult<unknown>(store.get(key)));
}

export class ActivationEvidenceStore {
  readonly indexedDb: IDBFactory;
  readonly softwareVersion: string;
  readonly now: () => Date;
  readonly uuid: () => string;
  private databasePromise: Promise<IDBDatabase> | null = null;

  constructor({
    indexedDb = globalThis.indexedDB,
    softwareVersion,
    now = () => new Date(),
    uuid = () => crypto.randomUUID(),
  }: { indexedDb?: IDBFactory; softwareVersion: string; now?: () => Date; uuid?: () => string }) {
    if (!SEMVER.test(softwareVersion)) {
      throw new TypeError('Activation evidence requires a semantic software version');
    }
    if (typeof now !== 'function' || typeof uuid !== 'function') {
      throw new TypeError('Activation evidence requires clock and UUID providers');
    }
    this.indexedDb = indexedDb;
    this.softwareVersion = softwareVersion;
    this.now = now;
    this.uuid = uuid;
  }

  async #database() {
    if (this.databasePromise !== null) return this.databasePromise;
    const attempt = openEvidenceDatabase(this.indexedDb);
    this.databasePromise = attempt;
    try {
      const database = await attempt;
      database.onversionchange = () => {
        database.close();
        if (this.databasePromise === attempt) this.databasePromise = null;
      };
      return database;
    } catch (error) {
      if (this.databasePromise === attempt) this.databasePromise = null;
      throw error;
    }
  }

  async close() {
    const pending = this.databasePromise;
    this.databasePromise = null;
    const database = await pending?.catch(() => null);
    database?.close();
  }

  async #readRecord(recordKey: string) {
    const database = await this.#database();
    const transaction = database.transaction([ACTIVATION_EVIDENCE_STORE], 'readonly');
    const completion = transactionCompletion(transaction);
    const value = await requestResult<unknown>(
      transaction.objectStore(ACTIVATION_EVIDENCE_STORE).get(recordKey),
    );
    await completion;
    return value === undefined ? null : clone(evidenceRecord(value));
  }

  async #appendRecord(record: PreModeRecord | ModeRecord) {
    const existing = await this.#readRecord(record.record_key);
    if (existing !== null) return existing;
    const database = await this.#database();
    const transaction = database.transaction([ACTIVATION_EVIDENCE_STORE], 'readwrite');
    const completion = transactionCompletion(transaction);
    const store = transaction.objectStore(ACTIVATION_EVIDENCE_STORE);
    try {
      if (typeof store.add === 'function') await requestResult(store.add(record));
      else await requestResult(store.put(record));
      await completion;
      return clone(record);
    } catch (error) {
      try {
        await completion;
      } catch {
        // Preserve the original write error.
      }
      const raced = await this.#readRecord(record.record_key);
      if (raced !== null) return raced;
      throw error;
    }
  }

  async #event(eventId: string) {
    validateUuid(eventId, 'eventId');
    const database = await this.#database();
    const transaction = database.transaction([ACTIVATION_EVIDENCE_STORE], 'readonly');
    const completion = transactionCompletion(transaction);
    const value = await transactionGetByEventId(
      transaction.objectStore(ACTIVATION_EVIDENCE_STORE),
      eventId,
    );
    await completion;
    return value === null ? null : clone(value);
  }

  async preModeEvent(transactionId: string, key: 'terms' | 'risk') {
    validateUuid(transactionId, 'transactionId');
    if (key !== 'terms' && key !== 'risk') throw new TypeError('Unknown acknowledgment');
    if (this.databasePromise === null && typeof this.indexedDb?.databases === 'function'
        && !(await extensionDatabaseNames(this.indexedDb)).includes(ACTIVATION_EVIDENCE_DATABASE_NAME)) return null;
    const record = await this.#readRecord(`${key}:${transactionId}`);
    if (record) validatePreModeRecord(record, key === 'terms' ? key : 'risk_disclosure');
    return record;
  }

  async hasModeChoice(transactionId: string, eventType: ActivationEventType, mode: ActiveMode) {
    validateUuid(transactionId, 'transactionId');
    const record = await this.#readRecord(`mode:${transactionId}:${eventType}:${mode}`);
    return record?.record_type === 'mode_envelope';
  }

  recordTermsAcceptance(options: RecordOptions) {
    return this.#recordPreMode(options, 'terms');
  }

  recordRiskAcknowledgment(options: RecordOptions) {
    return this.#recordPreMode(options, 'risk');
  }

  async #recordPreMode({ transactionId, bindings, occurredAt }: RecordOptions, key: 'terms' | 'risk') {
    validateUuid(transactionId, 'transactionId');
    const { instruments } = validateLegalInstrumentBindings(bindings);
    const terms = key === 'terms';
    const meaning = terms ? 'terms' : 'risk_disclosure';
    const instrument = terms ? instruments.terms_of_service : instruments.risk_disclosure;
    const recordKey = `${key}:${transactionId}`;
    const existing = await this.#readRecord(recordKey);
    if (existing !== null) {
      validatePreModeRecord(existing, meaning);
      if (!sameInstrument(existing.instrument, instrument)) {
        const label = terms ? 'Terms acceptance' : 'Risk acknowledgment';
        throw new Error(`${label} retry attempted to change the bound instrument`);
      }
      return existing;
    }
    occurredAt ??= this.now().toISOString();
    if (!isActionTimestamp(occurredAt)) throw new TypeError(terms ? 'Invalid Terms action time' : 'Invalid risk action time');
    const eventId = this.uuid();
    validateUuid(eventId, `${key} event_id`);
    const persisted = await this.#appendRecord(Object.freeze({
      schema: PRE_MODE_EVIDENCE_SCHEMA,
      record_key: recordKey,
      record_type: 'pre_mode',
      event_id: eventId,
      transaction_id: transactionId,
      legal_meaning: meaning,
      action: terms ? 'accepted' : 'acknowledged',
      occurred_at: occurredAt,
      software_version: this.softwareVersion,
      locale: instrument.locale,
      instrument: clone(instrument),
    }));
    if (persisted.record_type !== 'pre_mode') throw new Error('Activation record type does not match');
    return persisted;
  }

  async recordModeChoice({
    transactionId,
    eventType,
    selectedMode,
    termsEventId,
    riskEventId,
    bindings,
    occurredAt,
  }: ModeOptions) {
    validateUuid(transactionId, 'transactionId');
    if (!isEventType(eventType)) throw new TypeError('eventType is invalid');
    if (!isActiveMode(selectedMode)) throw new TypeError('selectedMode is invalid');
    const validatedBindings = validateLegalInstrumentBindings(bindings);
    const [terms, risk] = await Promise.all([
      this.#event(termsEventId),
      this.#event(riskEventId),
    ]);
    if (terms === null || risk === null) {
      throw new Error('Mode evidence requires persisted Terms and risk events');
    }
    validatePreModeRecord(terms, 'terms');
    validatePreModeRecord(risk, 'risk_disclosure');
    if (!coversInstrument(validatedBindings, 'terms_of_service', terms.instrument)) {
      throw new Error('Terms instrument changed; a new acceptance is required before mode choice');
    }
    if (!coversInstrument(validatedBindings, 'risk_disclosure', risk.instrument)) {
      throw new Error('Risk instrument changed; a new acknowledgment is required before mode choice');
    }

    const recordKey = `mode:${transactionId}:${eventType}:${selectedMode}`;
    const existing = await this.#readRecord(recordKey);
    if (existing !== null) {
      if (existing.record_type !== 'mode_envelope') throw new TypeError('Invalid mode evidence record');
      const prior = validateActivationEnvelopeV2(existing.envelope);
      if (existing.schema !== MODE_EVIDENCE_RECORD_SCHEMA
        || !coversScope(validatedBindings, selectedMode, prior.presented_instruments, existing.authorization_scope)
        || !sameInstrument(terms.instrument, prior.presented_instruments.terms_of_service)
        || !sameInstrument(risk.instrument, prior.presented_instruments.risk_disclosure)
        || prior.actions.terms.timestamp !== terms.occurred_at || prior.actions.risk_disclosure.timestamp !== risk.occurred_at
        || existing.terms_event_id !== termsEventId || existing.risk_event_id !== riskEventId
        || prior.event_id !== existing.event_id || prior.selected_mode !== selectedMode) {
        throw new Error('Mode-choice retry does not match the current authorization scope');
      }
      return clone(existing);
    }

    occurredAt ??= this.now().toISOString();
    if (!isActionTimestamp(occurredAt)) throw new TypeError('Invalid mode action time');
    const eventId = this.uuid();
    validateUuid(eventId, 'mode event_id');
    // The terms and risk slots describe the earlier gestures. Only the data
    // handling choice uses the disclosures offered by this installed release.
    const presented = {
      ...validatedBindings.instruments,
      terms_of_service: terms.instrument,
      risk_disclosure: risk.instrument,
    };
    const previousTerms = terms.transaction_id !== transactionId
      || !sameInstrument(terms.instrument, validatedBindings.instruments.terms_of_service);
    const previousRisk = risk.transaction_id !== transactionId
      || !sameInstrument(risk.instrument, validatedBindings.instruments.risk_disclosure);
    const envelope = validateActivationEnvelopeV2({
      schema_version: LEGAL_ACTIVATION_SCHEMA_VERSION,
      event_id: eventId,
      event_type: eventType,
      occurred_at: occurredAt,
      software_version: this.softwareVersion,
      selected_mode: selectedMode,
      locale: terms.locale,
      actions: {
        terms: {
          action: previousTerms ? 'previously_accepted' : terms.action,
          timestamp: terms.occurred_at,
        },
        risk_disclosure: {
          action: previousRisk ? 'previously_acknowledged' : risk.action,
          timestamp: risk.occurred_at,
        },
        extension_data_handling: {
          action: selectedMode === 'full' ? 'affirmatively_authorized' : 'preview_only',
          timestamp: occurredAt,
        },
      },
      presented_instruments: presented,
    });
    const persisted = await this.#appendRecord(Object.freeze({
      schema: MODE_EVIDENCE_RECORD_SCHEMA,
      record_key: recordKey,
      record_type: 'mode_envelope',
      event_id: eventId,
      transaction_id: transactionId,
      terms_event_id: terms.event_id,
      risk_event_id: risk.event_id,
      occurred_at: occurredAt,
      authorization_scope: recordedScope(validatedBindings.public_origin, selectedMode, presented),
      envelope,
    }));
    if (persisted.schema !== MODE_EVIDENCE_RECORD_SCHEMA) throw new Error('Activation record type does not match');
    return persisted;
  }

  async exportAuditTrail() {
    const database = await this.#database();
    const transaction = database.transaction([ACTIVATION_EVIDENCE_STORE], 'readonly');
    const completion = transactionCompletion(transaction);
    const records: unknown = await requestResult(
      transaction.objectStore(ACTIVATION_EVIDENCE_STORE).getAll(),
    );
    await completion;
    if (!Array.isArray(records)) throw new TypeError('Invalid activation record list');
    return records
      .map(evidenceRecord)
      .map(clone)
      .sort((left, right) => (
        String(left.occurred_at).localeCompare(String(right.occurred_at))
        || String(left.event_id).localeCompare(String(right.event_id))
      ));
  }

  async latestModeRecord(selectedMode: ActiveMode | null = null) {
    const records = (await this.exportAuditTrail()).filter((record): record is LegacyModeRecord | ModeRecord => (
      record.record_type === 'mode_envelope'
      && (selectedMode === null || record.envelope?.selected_mode === selectedMode)
    ));
    return records.at(-1) ?? null;
  }

  async modeEvidenceExists(selectedMode: ActiveMode) {
    if (!isActiveMode(selectedMode)) return false;
    return (await this.latestModeRecord(selectedMode)) !== null;
  }

  async event(eventId: string) {
    return this.#event(eventId);
  }
}
