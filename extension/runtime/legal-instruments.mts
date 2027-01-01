export const LEGAL_INSTRUMENT_BINDINGS_SCHEMA = 'ofca-legal-instrument-bindings/v1';
export const EDITION_BINDINGS_SCHEMA = 'ofca-legal-instrument-bindings/v2';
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
type Continuity = Record<InstrumentName, {
  agreement_revision: string;
  compatible: readonly LegalInstrument[];
}>;

const originalRoutes = {
  terms_of_service: '/legal/terms',
  privacy_policy: '/legal/provider-privacy',
  extension_privacy_notice: '/legal/extension-privacy',
  risk_disclosure: '/legal/creator-risk-disclosure',
} as const;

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

// A release can carry earlier exact editions of the same agreement. The only
// same-version transition moves the original bytes to their permanent URL.
function validateContinuity(input: unknown, instruments: Instruments): Readonly<Continuity> {
  exactKeys(input, LEGAL_INSTRUMENT_NAMES, 'continuity');
  const history = {} as Continuity;
  for (const name of LEGAL_INSTRUMENT_NAMES) {
    const row = input[name];
    exactKeys(row, ['agreement_revision', 'compatible'], name);
    if (typeof row.agreement_revision !== 'string' || !SEMVER.test(row.agreement_revision)
      || !Array.isArray(row.compatible)) throw new TypeError('Invalid agreement revision or history');
    const compatible = Array.from(row.compatible, (item: unknown) => validateInstrument(item, name));
    const current = instruments[name];
    if ((compatible[0] ?? current).version !== row.agreement_revision) throw new TypeError('Missing agreement revision');
    let previous: LegalInstrument | undefined;
    for (const edition of [...compatible, current]) {
      const original = edition !== current && !previous && edition.public_url === originalRoutes[name];
      if ((!original && edition.public_url !== '/legal/editions/' + edition.rendered_sha256)
        || edition.locale !== current.locale) throw new TypeError('Unexpected edition URL or locale');
      if (previous) {
        const parts = previous.version.split('.');
        const order = edition.version.split('.').map((v, i) => Number(v) - Number(parts[i])).find(n => n !== 0);
        const relocated = previous.public_url === originalRoutes[name] && previous.version === edition.version
          && previous.rendered_sha256 === edition.rendered_sha256;
        if (!relocated && !(order !== undefined && order > 0)) throw new TypeError('Out-of-order edition history');
      }
      previous = edition;
    }
    history[name] = Object.freeze({ agreement_revision: row.agreement_revision, compatible: Object.freeze(compatible) });
  }
  return Object.freeze(history);
}

export function coversInstrument(binding: LegalBindings, name: InstrumentName, prior: LegalInstrument) {
  return sameInstrument(prior, binding.instruments[name])
    || (binding.schema === EDITION_BINDINGS_SCHEMA
      && binding.continuity[name].compatible.some(edition => sameInstrument(prior, edition)));
}

export function validateLegalInstrumentBindings(value: unknown, { allowInvalidTestOrigin = false } = {}) {
  const editions = typeof value === 'object' && value !== null && 'schema' in value
    && value.schema === EDITION_BINDINGS_SCHEMA;
  exactKeys(
    value,
    [
      'schema',
      'legal_repository_revision',
      'activation_schema',
      'public_origin',
      'instruments',
      ...(editions ? ['continuity'] : []),
    ],
    'legal instrument bindings',
  );
  if (value.schema !== LEGAL_INSTRUMENT_BINDINGS_SCHEMA && value.schema !== EDITION_BINDINGS_SCHEMA) {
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

  const core = {
    legal_repository_revision: value.legal_repository_revision,
    activation_schema: Object.freeze({
      version: value.activation_schema.version,
      blob_sha: value.activation_schema.blob_sha,
    }),
    public_origin: publicOrigin.origin,
    instruments: Object.freeze(instruments),
  };
  return value.schema === EDITION_BINDINGS_SCHEMA
    ? Object.freeze({ ...core, schema: EDITION_BINDINGS_SCHEMA, continuity: validateContinuity(value.continuity, instruments) })
    : Object.freeze({ ...core, schema: LEGAL_INSTRUMENT_BINDINGS_SCHEMA });
}

export function presentedInstruments(bindings: unknown) {
  const validated = validateLegalInstrumentBindings(bindings);
  return structuredClone(validated.instruments);
}

export function authorizationScope(bindings: unknown, mode: string) {
  const validated = validateLegalInstrumentBindings(bindings);
  return recordedScope(validated.public_origin, mode, validated.instruments);
}

export function recordedScope(origin: string, mode: string, instruments: Instruments) {
  if (!['preview', 'full'].includes(mode)) throw new TypeError('Authorization scope requires an active mode');
  return JSON.stringify({
    schema: 'ofca-authorization-scope/v1',
    mode,
    public_origin: origin,
    instruments: LEGAL_INSTRUMENT_NAMES.map((name) => {
      const value = instruments[name];
      return [name, value.version, value.rendered_sha256, value.public_url, value.locale];
    }),
  });
}

export function coversScope(binding: LegalBindings, mode: string, instruments: Instruments, scope: string) {
  return scope === recordedScope(binding.public_origin, mode, instruments)
    && LEGAL_INSTRUMENT_NAMES.every(name => coversInstrument(binding, name, instruments[name]));
}

// Pending setup stores its exact scope before a mode envelope exists.
export function coversSetup(binding: LegalBindings, scope: string | null) {
  if (!scope || binding.schema !== EDITION_BINDINGS_SCHEMA) return false;
  try {
    const saved: unknown = JSON.parse(scope);
    if (!saved || typeof saved !== 'object' || !('instruments' in saved) || !Array.isArray(saved.instruments)) return false;
    const instruments = {} as Instruments;
    const tuples: unknown[] = saved.instruments;
    for (const [index, name] of LEGAL_INSTRUMENT_NAMES.entries()) {
      const tuple = tuples[index];
      if (!Array.isArray(tuple)) return false;
      const [, version, rendered_sha256, public_url, locale] = tuple as unknown[];
      instruments[name] = validateInstrument({ version, rendered_sha256, public_url, locale }, name);
    }
    return coversScope(binding, 'preview', instruments, scope);
  } catch { return false; }
}

export function absoluteInstrumentUrl(bindings: unknown, instrumentName: InstrumentName) {
  if (!LEGAL_INSTRUMENT_NAMES.includes(instrumentName)) {
    throw new TypeError(`Unknown legal instrument ${instrumentName}`);
  }
  const validated = validateLegalInstrumentBindings(bindings);
  return new URL(validated.instruments[instrumentName].public_url, validated.public_origin).href;
}
