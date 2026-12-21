export const LEGAL_INSTRUMENT_BINDINGS_SCHEMA = 'ofca-legal-instrument-bindings/v1';
export const LEGAL_ACTIVATION_SCHEMA_VERSION = '2.0';
export const LEGAL_INSTRUMENT_NAMES = Object.freeze([
  'terms_of_service',
  'privacy_policy',
  'extension_privacy_notice',
  'risk_disclosure',
] as const);

export type InstrumentName = typeof LEGAL_INSTRUMENT_NAMES[number];
export interface LegalInstrument {
  version: string;
  rendered_sha256: string;
  public_url: string;
  locale: string;
}
export type Instruments = Record<InstrumentName, LegalInstrument>;

const SEMVER = /^[0-9]+\.[0-9]+\.[0-9]+$/;
const SHA256 = /^[a-f0-9]{64}$/;
const GIT_SHA1 = /^[a-f0-9]{40}$/;
const PUBLIC_ROUTE = /^\/[a-z0-9_/-]+$/;
const LOCALE = /^[a-z]{2}(?:-[A-Z]{2})?$/;

export function exactKeys(value: unknown, expected: readonly string[], label: string): asserts value is Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw new TypeError(`${label} must be an object`);
  }
  const actual = Object.keys(value).sort();
  const wanted = [...expected].sort();
  if (actual.length !== wanted.length || actual.some((key, index) => key !== wanted[index])) {
    throw new TypeError(`${label} contains unexpected or missing fields`);
  }
}

export function validateInstrument(value: unknown, label: string): LegalInstrument {
  exactKeys(value, ['version', 'rendered_sha256', 'public_url', 'locale'], label);
  if (typeof value.version !== 'string' || !SEMVER.test(value.version)) throw new TypeError(`${label}.version is invalid`);
  if (typeof value.rendered_sha256 !== 'string' || !SHA256.test(value.rendered_sha256)) {
    throw new TypeError(`${label}.rendered_sha256 is invalid`);
  }
  if (typeof value.public_url !== 'string' || !PUBLIC_ROUTE.test(value.public_url)) throw new TypeError(`${label}.public_url is invalid`);
  if (typeof value.locale !== 'string' || !LOCALE.test(value.locale)) throw new TypeError(`${label}.locale is invalid`);
  return Object.freeze({
    version: value.version, rendered_sha256: value.rendered_sha256, public_url: value.public_url, locale: value.locale,
  });
}

export function sameInstrument(left: LegalInstrument, right: LegalInstrument) {
  return left?.version === right?.version && left?.rendered_sha256 === right?.rendered_sha256
    && left?.public_url === right?.public_url && left?.locale === right?.locale;
}

export function validateInstruments(value: unknown, label: string, prefix: string): Instruments {
  exactKeys(value, LEGAL_INSTRUMENT_NAMES, label);
  const read = (name: InstrumentName) => validateInstrument(value[name], `${prefix}.${name}`);
  return {
    terms_of_service: read('terms_of_service'),
    privacy_policy: read('privacy_policy'),
    extension_privacy_notice: read('extension_privacy_notice'),
    risk_disclosure: read('risk_disclosure'),
  };
}

export type LegalBindings = ReturnType<typeof validateLegalInstrumentBindings>;

export function validateLegalInstrumentBindings(value: unknown, { allowInvalidTestOrigin = false } = {}) {
  exactKeys(
    value,
    [
      'schema',
      'legal_repository_revision',
      'activation_schema',
      'public_origin',
      'instruments',
    ],
    'legal instrument bindings',
  );
  if (value.schema !== LEGAL_INSTRUMENT_BINDINGS_SCHEMA) {
    throw new TypeError('legal instrument bindings schema is unsupported');
  }
  if (typeof value.legal_repository_revision !== 'string' || !GIT_SHA1.test(value.legal_repository_revision)) {
    throw new TypeError('legal_repository_revision must be a 40-character Git commit SHA');
  }
  exactKeys(value.activation_schema, ['version', 'blob_sha'], 'activation_schema');
  if (value.activation_schema.version !== LEGAL_ACTIVATION_SCHEMA_VERSION) {
    throw new TypeError('activation schema version must remain 2.0');
  }
  if (typeof value.activation_schema.blob_sha !== 'string' || !GIT_SHA1.test(value.activation_schema.blob_sha)) {
    throw new TypeError('activation_schema.blob_sha must be a Git blob SHA');
  }

  if (typeof value.public_origin !== 'string') throw new TypeError('Invalid URL');
  const publicOrigin = new URL(value.public_origin);
  if (
    publicOrigin.protocol !== 'https:'
    || publicOrigin.username !== ''
    || publicOrigin.password !== ''
    || publicOrigin.pathname !== '/'
    || publicOrigin.search !== ''
    || publicOrigin.hash !== ''
  ) {
    throw new TypeError('legal public_origin must be an HTTPS origin with no path or credentials');
  }
  if (!allowInvalidTestOrigin && publicOrigin.hostname.endsWith('.invalid')) {
    throw new TypeError('legal public_origin must resolve to a production-capable hostname');
  }

  const instruments = validateInstruments(value.instruments, 'legal instruments', 'instruments');
  const locales = new Set(Object.values(instruments).map((instrument) => instrument.locale));
  if (locales.size !== 1) {
    throw new TypeError('all activation instruments must use the same locale');
  }

  return Object.freeze({
    schema: value.schema,
    legal_repository_revision: value.legal_repository_revision,
    activation_schema: Object.freeze({
      version: value.activation_schema.version,
      blob_sha: value.activation_schema.blob_sha,
    }),
    public_origin: publicOrigin.origin,
    instruments: Object.freeze(instruments),
  });
}

export function presentedInstruments(bindings: unknown) {
  const validated = validateLegalInstrumentBindings(bindings);
  return structuredClone(validated.instruments);
}

export function authorizationScope(bindings: unknown, mode: string) {
  if (!['preview', 'full'].includes(mode)) throw new TypeError('Authorization scope requires an active mode');
  const validated = validateLegalInstrumentBindings(bindings);
  return JSON.stringify({
    schema: 'ofca-authorization-scope/v1',
    mode,
    public_origin: validated.public_origin,
    instruments: LEGAL_INSTRUMENT_NAMES.map((name) => {
      const value = validated.instruments[name];
      return [name, value.version, value.rendered_sha256, value.public_url, value.locale];
    }),
  });
}

export function absoluteInstrumentUrl(bindings: unknown, instrumentName: InstrumentName) {
  if (!LEGAL_INSTRUMENT_NAMES.includes(instrumentName)) {
    throw new TypeError(`Unknown legal instrument ${instrumentName}`);
  }
  const validated = validateLegalInstrumentBindings(bindings);
  return new URL(validated.instruments[instrumentName].public_url, validated.public_origin).href;
}
