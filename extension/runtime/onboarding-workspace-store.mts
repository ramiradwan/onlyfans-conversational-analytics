import { WORKSPACE_STATE_KEY } from '../contracts/browser.mts';
import {
  isDigest, isGeneration, isWorkspaceRecord, type WorkspaceRecord,
} from '../contracts/workspace.mts';
import { isRecord } from '../contracts/values.mts';
import { exact } from '../../shared/browser-tasks/wire.mts';

export const FULL_PRESENTATION_INTENT_KEY = 'onboarding_full_presentation_intent_v1';
const MAX_IDLE_MS = 30 * 24 * 60 * 60 * 1000;

interface Identity {
  version: 1;
  journey_id: string;
  scope_id: string;
  disclosure_bundle_id: string;
  account_digest: string | null;
}

export interface PresentationIntent {
  version: 1;
  journey_id: string;
  draft_scope: WorkspaceRecord['draft_scope'];
  request_id: string;
  account_digest: string | null;
}

interface WorkspaceState {
  version: 3;
  generation: number;
  touched_at: number | null;
  record: WorkspaceRecord | null;
  identity: Identity | null;
}

function identityMatches(value: unknown, record: WorkspaceRecord): value is Identity {
  return exact(value, ['version', 'journey_id', 'scope_id', 'disclosure_bundle_id', 'account_digest'])
    && value.version === 1 && value.journey_id === record.journey_id && value.scope_id === record.draft_scope.scope_id
    && value.disclosure_bundle_id === record.draft_scope.disclosure_bundle_id
    && (value.account_digest === null || isDigest(value.account_digest));
}

// Existing profiles have a v3 envelope with a single Full checkbox. A checked
// box restores the review page only. It never sets an explicit presentation intent.
function normalizeRecord(value: unknown) {
  if (!isRecord(value) || !exact(value.draft, ['terms_checked', 'risk_checked', 'full_checked'])
    || typeof value.draft.full_checked !== 'boolean') return value;
  const { terms_checked, risk_checked, full_checked } = value.draft;
  return { ...value, draft: { terms_checked, risk_checked, choice: full_checked ? { mode: 'full', stage: 'review' } : null } };
}

function parseState(value: unknown): WorkspaceState {
  if (exact(value, ['version', 'generation', 'touched_at', 'record', 'identity'])
    && value.version === 3 && isGeneration(value.generation)
    && (value.touched_at === null || typeof value.touched_at === 'number' && Number.isSafeInteger(value.touched_at))) {
    const { version, generation, touched_at, identity } = value;
    const record = normalizeRecord(value.record);
    if (record === null && identity === null || isWorkspaceRecord(record) && identityMatches(identity, record)) {
      return { version, generation, touched_at, identity, record };
    }
  }
  throw Error('workspace_storage_invalid');
}

function stableJson(value: unknown) {
  return JSON.stringify(value, (_key, item: unknown) => isRecord(item)
    ? Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]])) : item);
}

interface SaveOptions {
  accountDigest?: string | null;
  expectedGeneration?: number;
  intent?: PresentationIntent | null;
}

/** One worker owns the v3 envelope. Unscoped legacy keys are never imported. */
export function createWorkspaceStore(storage: chrome.storage.StorageArea, now: () => number) {
  async function load(): Promise<WorkspaceState> {
    const value: unknown = (await storage.get(WORKSPACE_STATE_KEY))[WORKSPACE_STATE_KEY];
    return value === undefined
      ? { version: 3, generation: 0, touched_at: null, record: null, identity: null }
      : parseState(value);
  }

  async function write(state: WorkspaceState, intent?: PresentationIntent | null) {
    const next = parseState({ ...state, generation: state.generation + 1 });
    // Commit explicit intent and draft together. A failed write must never leave
    // an independent Full request visible to the paired desktop.
    await storage.set({ [WORKSPACE_STATE_KEY]: next,
      ...(intent !== undefined ? { [FULL_PRESENTATION_INTENT_KEY]: intent } : {}) });
    const stored = await load();
    if (stableJson(stored) !== stableJson(next)) throw Error('workspace_write_unconfirmed');
    if (intent !== undefined) {
      const confirmed: unknown = (await storage.get(FULL_PRESENTATION_INTENT_KEY))[FULL_PRESENTATION_INTENT_KEY];
      if (stableJson(confirmed) !== stableJson(intent)) throw Error('workspace_write_unconfirmed');
    }
    return stored;
  }

  async function read() {
    const state = await load();
    const touched = state.touched_at;
    if (touched !== null && (now() - touched > MAX_IDLE_MS || touched > now())) {
      return write({ ...state, touched_at: null, record: null, identity: null }, null);
    }
    return state;
  }

  async function save(record: WorkspaceRecord, { expectedGeneration, accountDigest, intent }: SaveOptions = {}) {
    const previous = await read();
    if (expectedGeneration !== undefined && expectedGeneration !== previous.generation) throw Error('workspace_draft_stale');
    const identity: Identity = {
      version: 1, journey_id: record.journey_id, ...record.draft_scope,
      account_digest: accountDigest === undefined ? previous.identity?.account_digest ?? null : accountDigest,
    };
    return write({ ...previous, record, identity, touched_at: now() }, intent);
  }

  return { read, save };
}
