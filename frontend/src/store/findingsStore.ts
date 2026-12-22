import { createStore } from 'zustand';

import type { BridgeTransportState } from './transportStore';
import { createFindingsClient, FindingsClientError, type FindingsClient } from '../analytics/findingsClient';
import { findingsSnapshot, type FindingsCategoryFilter, type FindingsDirection, type FindingsRequest, type FindingsResponse } from '../analytics/findingsContract';
import { MESSAGES_PER_PAGE } from '../analytics/findingsCopy';
import { reportPin, type FindingsScope } from '../analytics/findingsPublication';
import { evidenceKey, expectedAccountRef, parseEvidenceContext, parseSourceEvidence, type EvidenceContext, type QuestionEvidence, type SourceEvidence } from '../analytics/questionContract';
import { contextFailure, quoteFailure } from '../services/questionApi';

type Context = Pick<BridgeTransportState, 'creatorAccountId' | 'session' | 'connection' | 'projection' | 'publications' | 'readModelState' | 'reconnectGrace' | 'protocolError'>;
export interface FindingsState {
  status: 'unavailable' | 'loading' | 'ready' | 'building' | 'stale' | 'error';
  binding: string;
  result: FindingsResponse | null;
  retained: FindingsResponse | null;
  failedDirection: FindingsDirection | null;
  replacing: boolean;
  message: string | null;
  established: boolean;
  firstInsight: boolean;
  sourceContext: EvidenceContext | null; contextLoading: boolean; contextError: string | null;
  source: SourceEvidence | null;
  sourceLoading: boolean;
  sourceError: string | null; retrySource?: () => void;
}
const initial: FindingsState = { status: 'unavailable', binding: '', result: null, retained: null, failedDirection: null, replacing: false,
  message: 'Text analysis is unavailable until a matching saved analysis is ready.',
  established: false, firstInsight: false,
  sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false, sourceError: null, retrySource: undefined };
export const findingsBinding = (baseline: FindingsScope | null, direction: FindingsDirection,
  category: FindingsCategoryFilter | null = null) => JSON.stringify([baseline, direction, category?.task ?? null, category?.category_id ?? null]);

export function createFindingsPresentation() {
  let owner: string | null = null;
  let session: string | null = null;
  let seen = false;
  let established = false;
  return {
    setOwner(nextOwner: string | null, nextSession: string | null) {
      if (owner !== nextOwner || (nextSession !== null && session !== nextSession)) {
        owner = nextOwner;
        session = nextSession;
        established = false;
        seen = false;
      }
      return established;
    },
    admit(result: FindingsResponse) {
      established = true;
      if (seen || !result.tasks.some(task => task.rows.some(row => row.supporting_messages > 0))) return false;
      seen = true;
      return true;
    },
  };
}

export function createFindingsStore(api?: FindingsClient, options: {
  view?: 'grouped' | null;
  presentation?: ReturnType<typeof createFindingsPresentation>;
} = {}) {
  const client = api ?? createFindingsClient();
  const presentation = options.presentation ?? createFindingsPresentation();
  const view = options.view === undefined ? (api ? null : 'grouped') : options.view;
  const store = createStore<FindingsState>(() => ({ ...initial }));
  let sessionId: string | undefined;
  let revision: number | undefined;
  let held = false;
  let findingsHead: string | undefined;
  let contextKey = '';
  let account: string | null = null;
  let selected: FindingsRequest | null = null;
  let sequence = 0;
  let controller: AbortController | null = null;
  let snapshot: string | null = null;
  let navigationPin: string | null = null;
  let baselineKey = '';
  let reading: Promise<void> | null = null;
  let queued: { offset: number; replacement: boolean } | null = null;
  const abort = () => { sequence += 1; queued = null; controller?.abort(); controller = null; };
  const begin = () => { abort(); controller = new AbortController(); return { id: sequence, signal: controller.signal }; };
  const current = (id: number) => Boolean(selected && id === sequence);
  function invalidate() { abort(); store.setState({ result: null, retained: null, replacing: false, firstInsight: false, sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false, sourceError: null, retrySource: undefined }); }
  let plain = false;
  let pageOffset = 0;
  function read(offset = 0, replacement = false): Promise<void> {
    if (reading) {
      // Discard the old response without cancelling its server read.
      sequence += 1;
      queued = { offset, replacement };
      store.setState({ status: 'loading', replacing: replacement });
      return reading;
    }
    reading = readPage(offset, replacement).finally(() => {
      reading = null;
      const next = queued;
      queued = null;
      if (next) return read(next.offset, next.replacement);
    });
    return reading;
  }
  async function readPage(offset: number, replacement: boolean) {
    if (!selected || !account) return;
    const active = selected;
    const accountId = account;
    const run = begin();
    const state = store.getState();
    const retained = state.result ?? state.retained;
    const changing = retained && retained.direction !== active.direction;
    const filter = active.category_filter;
    pageOffset = offset;
    store.setState({ ...initial, binding: state.binding, established: state.established, status: 'loading',
      retained, firstInsight: Boolean(retained && state.firstInsight), replacing: replacement });

    async function fetchPage(category: FindingsCategoryFilter | null, start: number): Promise<FindingsResponse | null> {
      const request: FindingsRequest = { ...active, category_filter: category, evidence_offset: start };
      if (view === 'grouped' && !plain) {
        request.view = 'grouped';
        request.expected_navigation_sha256 = navigationPin;
      }
      const result = await client.read(request, run.signal);
      if (!current(run.id)) return null;
      if (request.view === 'grouped') {
        if (result.view !== 'grouped' || !result.navigation) throw new Error('View changed');
        const accepted = result.navigation.policy ? `sha256:${result.navigation.policy.sha256}` : null;
        if (navigationPin !== null && navigationPin !== accepted) throw new Error('Navigation changed');
        if (result.navigation.availability === 'not_declared') {
          plain = true;
          return fetchPage(category, start);
        }
        navigationPin = accepted;
      }
      return result;
    }

    let summary = retained;
    let firstInsight = retained && !replacement ? state.firstInsight : undefined;
    try {
      const expected = await expectedAccountRef(accountId);
      if (!current(run.id)) return;
      if (expected !== active.baseline.account_ref) throw new Error('Account changed');
      // Bind a new publication before requesting a page from the previous selection.
      if (filter && (replacement || (!retained && state.established))) {
        const updated = await fetchPage(null, 0);
        if (!updated || !current(run.id)) return;
        summary = updated;
        const row = updated.tasks.find(t => t.task === filter.task)?.rows.find(r => r.category_id === filter.category_id);
        if (!row?.supporting_messages) {
          store.setState({ result: updated, retained: null, status: 'ready', replacing: false,
            firstInsight: presentation.admit(updated), established: true });
          return;
        }
        if (offset >= row.occurrences) offset = 0;
        pageOffset = offset;
        if (!changing) {
          firstInsight = presentation.admit(updated);
          store.setState({ retained: updated, firstInsight });
        }
        if (!current(run.id)) return;
      }
      const result = await fetchPage(filter ?? null, offset);
      if (!result || !current(run.id)) return;
      const identity = findingsSnapshot(result);
      if (offset > 0 && snapshot !== null && snapshot !== identity) throw new Error('Snapshot changed');
      snapshot = identity;
      store.setState({ result, retained: null, replacing: false, status: 'ready', message: null, established: true,
        firstInsight: firstInsight ?? presentation.admit(result) });
    } catch (error) {
      if (!current(run.id)) return;
      const recoverable = !(error instanceof FindingsClientError) || error.state === 'error';
      if (changing && recoverable && retained.publication.publication_id === active.baseline.publication_id) {
        const page = retained.category_filter;
        const restoredFilter = page && page.task === filter?.task && page.category_id === filter.category_id ? page : null;
        selected = { ...active, direction: retained.direction, category_filter: restoredFilter };
        snapshot = findingsSnapshot(retained);
        pageOffset = restoredFilter ? retained.evidence_page.offset : 0;
        store.setState({ status: 'ready', result: retained, retained: null, replacing: false, message: null,
          binding: findingsBinding(active.baseline, retained.direction, restoredFilter), failedDirection: active.direction });
        return;
      }
      const keep = !changing && recoverable && filter && summary?.publication.publication_id === active.baseline.publication_id;
      store.setState({ result: null, retained: keep ? summary : null, replacing: false,
        status: error instanceof FindingsClientError ? error.state : 'error',
        message: error instanceof FindingsClientError ? error.message : 'We couldn’t open these results.' });
    } finally {
      if (controller?.signal === run.signal) controller = null;
    }
  }
  function setContext(baseline: FindingsScope | null, next: Context, direction: FindingsDirection,
    category: FindingsCategoryFilter | null = null) {
    const binding = findingsBinding(baseline, direction, category);

    const previousSession = sessionId;
    const nextSession = next.session?.bridge_session_id;
    if (findingsHead && findingsHead !== next.publications?.findings &&
      (store.getState().source || store.getState().sourceLoading)) closeSource();
    findingsHead = next.publications?.findings;
    if (next.reconnectGrace && !next.protocolError?.fatal && next.creatorAccountId === account
      && (!next.session || nextSession === sessionId) && store.getState().binding === binding && selected) {
      held = true;
      return;
    }
    const changed = held && revision !== next.projection.canonical_revision;
    held = false;
    revision = next.projection.canonical_revision;
    sessionId = nextSession;
    const key = JSON.stringify([next.creatorAccountId, nextSession,
      next.connection, next.readModelState]);
    if (!changed && key === contextKey && store.getState().binding === binding) return;
    const nextBaseline = JSON.stringify([baseline, next.creatorAccountId, nextSession]);
    const old = store.getState();
    const prior = old.result ?? old.retained;
    const sameOwner = next.creatorAccountId === account && nextSession === previousSession;
    const retain = !changed && prior && baseline && selected && sameOwner
      && (direction === prior.direction || nextBaseline === baselineKey)
      && baseline.profile_sha256 === selected.baseline.profile_sha256
      && JSON.stringify(baseline.requested_window) === JSON.stringify(selected.baseline.requested_window);
    const replacement = Boolean(retain && (old.replacing || direction !== prior.direction || nextBaseline !== baselineKey));
    const offset = replacement && direction === prior?.direction && category && selected?.category_filter?.category_id === category.category_id
      && selected.category_filter.task === category.task ? pageOffset : 0;
    if (nextBaseline !== baselineKey) { navigationPin = null; plain = false; }
    baselineKey = nextBaseline;
    snapshot = null; contextKey = key; account = next.creatorAccountId;
    selected = !changed && baseline && account && next.connection === 'connected' && next.readModelState === 'realtime'
      ? { baseline, direction, evidence_offset: 0, evidence_limit: MESSAGES_PER_PAGE, conversation_ref: null,
        conversation_offset: 0, conversation_limit: 50, category_filter: category ? { ...category } : null } : null;
    const established = presentation.setOwner(account, nextSession ?? null);
    if (!selected || !sameOwner || !reading) abort();
    if (!selected) navigationPin = null;
    store.setState({ ...initial, binding, established, retained: selected && retain ? prior : null, firstInsight: Boolean(retain && old.firstInsight) });
    if (selected) void read(offset, replacement);
  }
  function retryPage() { return read(pageOffset); }

  async function openSource(reference: QuestionEvidence, retried = false) {
    const result = store.getState().result;
    if (!result?.evidence_page.items.some((item) => evidenceKey(item.reference) === evidenceKey(reference))) return;
    const run = begin();
    store.setState({ sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: true, sourceError: null, retrySource: undefined });
    try {
      const source = parseSourceEvidence(await client.evidence(reference, run.signal), reference);
      if (selected?.direction !== 'all' && selected?.direction !== source.direction) throw new Error('Direction changed');
      if (current(run.id)) store.setState({ source, sourceLoading: false });
    } catch (error) {
      if (current(run.id)) store.setState({ sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false,
        ...quoteFailure(error, retried ? undefined : () => { if (current(run.id)) void openSource(reference, true); },
          'We couldn’t open this message. It may have changed or been removed.') });
    }
  }
  async function showContext() {
    const source = store.getState().source;
    if (!source || !selected || store.getState().contextLoading) return;
    if (!('report_publication' in source.reference) || source.reference.report_publication !== selected.baseline.publication_id) return;
    const request = { reference: source.reference, ...reportPin(selected.baseline), before: 5, after: 5, include_reply: true };
    abort(); controller = new AbortController(); const signal = controller.signal; const id = sequence;
    store.setState({ sourceContext: null, contextLoading: true, contextError: null });
    try {
      const result = parseEvidenceContext(await client.context(request, source, signal), request, source);
      if (current(id) && store.getState().source === source) store.setState({ sourceContext: result, contextLoading: false });
    } catch (error) {
      if (current(id) && store.getState().source === source) store.setState({ contextLoading: false, ...contextFailure(error) });
    }
  }
  function closeSource() { abort(); store.setState({ sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false, sourceError: null, retrySource: undefined }); }
  function reload() { navigationPin = null; plain = false; snapshot = null; return read(); }
  function dispose() { held = false; invalidate(); contextKey = ''; baselineKey = ''; navigationPin = null; selected = null; account = null; store.setState({ ...initial }); }
  return { ...store, view, actions: { setContext, read, retryPage, reload, invalidate, openSource, showContext, closeSource, dispose } };
}
export type FindingsStore = ReturnType<typeof createFindingsStore>;
