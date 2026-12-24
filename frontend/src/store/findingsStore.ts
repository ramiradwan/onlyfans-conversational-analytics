import { createStore } from 'zustand';
import { ResultRead } from './resultRead';

import type { BridgeTransportState } from './transportStore';
import { createFindingsClient, FindingsClientError, type FindingsClient } from '../analytics/findingsClient';
import { FindingsContractError } from '../analytics/findingsContract';
import { findingsSnapshot, type FindingsCategoryFilter, type FindingsDirection, type FindingsRequest, type FindingsResponse } from '../analytics/findingsContract';
import { MESSAGES_PER_PAGE } from '../analytics/findingsCopy';
import { reportPin, type FindingsScope } from '../analytics/findingsPublication';
import { evidenceKey, expectedAccountRef, parseEvidenceContext, parseSourceEvidence, type EvidenceContext, type QuestionEvidence, type SourceEvidence } from '../analytics/questionContract';
import { contextFailure, quoteFailure } from '../services/questionApi';
import { onResultsRemoved, readiness, resultVersion } from '../services/startupReadiness';

type Context = Pick<BridgeTransportState, 'creatorAccountId' | 'session' | 'connection' | 'projection' | 'publications' | 'readModelState' | 'reconnectGrace' | 'protocolError'>;
export interface FindingsState {
  status: 'unavailable' | 'loading' | 'ready' | 'building' | 'stale' | 'error';
  binding: string;
  result: FindingsResponse | null;
  retained: FindingsResponse | null;
  failedDirection: FindingsDirection | null;
  replacing: boolean;
  message: string | null;
  /** A failed read that the app repeats by itself. */
  retrying: boolean;
  established: boolean;
  firstInsight: boolean;
  sourceContext: EvidenceContext | null; contextLoading: boolean; contextError: string | null;
  source: SourceEvidence | null;
  sourceLoading: boolean;
  sourceError: string | null; retrySource?: () => void;
}
const initial: FindingsState = { status: 'unavailable', binding: '', result: null, retained: null, failedDirection: null, replacing: false,
  message: 'Text analysis is unavailable until a matching saved analysis is ready.',
  retrying: false, established: false, firstInsight: false,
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
  function invalidate() { endRetries(); abort(); store.setState({ result: null, retained: null, replacing: false, firstInsight: false, sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false, sourceError: null, retrySource: undefined }); }
  let stopRenewal: (() => void) | undefined;
  let resumeOffset: number | null = null;
  const retry = new ResultRead('findings');
  function endRetries() {
    retry.reset();
    if (store.getState().retrying) store.setState({ retrying: false });
  }
  function renew() {
    const state = store.getState();
    resumeOffset = pageOffset;
    invalidate();
    reading = null;
    navigationPin = snapshot = selected = null;
    baselineKey = contextKey = '';
    store.setState({ status: 'loading', binding: '', firstInsight: state.firstInsight, message: null });
  }
  let plain = false;
  let pageOffset = 0;
  function read(offset = 0, replacement = false, acceptCurrent = false): Promise<void> {
    if (reading) {
      // A newer publication can follow the first usable page. A changed filter cannot.
      if (!acceptCurrent) sequence += 1;
      queued = { offset, replacement: replacement || acceptCurrent };
      store.setState({ status: 'loading', replacing: replacement });
      return reading;
    }
    const activeRead: Promise<void> = readPage(offset, replacement).finally(() => {
      if (reading !== activeRead) return;
      reading = null;
      const next = queued;
      queued = null;
      if (next) {
        if (next.replacement) navigationPin = snapshot = null;
        return read(next.offset, next.replacement);
      }
    });
    reading = activeRead;
    return activeRead;
  }
  async function readPage(offset: number, replacement: boolean) {
    if (!selected || !account) return;
    const active = selected;
    const accountId = account;
    const run = begin();
    const version = resultVersion('findings');
    const state = store.getState();
    const retained = state.result ?? state.retained;
    const changing = retained && retained.direction !== active.direction;
    const filter = active.category_filter;
    const accepted = state.failedDirection ? { binding: findingsBinding(active.baseline, active.direction, filter), failedDirection: null } : {};
    pageOffset = offset;
    if (!retry.retrying) store.setState({ ...initial, binding: state.binding, established: state.established, status: 'loading',
      retained, firstInsight: state.firstInsight, replacing: replacement });

    async function fetchPage(category: FindingsCategoryFilter | null, start: number): Promise<FindingsResponse | null> {
      const request: FindingsRequest = { ...active, category_filter: category, evidence_offset: start };
      if (view === 'grouped' && !plain) {
        request.view = 'grouped';
        request.expected_navigation_sha256 = navigationPin;
      }
      const result = await retry.run(controller!, () => client.read(request, run.signal));
      if (version !== resultVersion('findings')) return null;
      if (!current(run.id)) return null;
      if (request.view === 'grouped') {
        if (result.view !== 'grouped' || !result.navigation) throw new FindingsContractError();
        const accepted = result.navigation.policy ? `sha256:${result.navigation.policy.sha256}` : null;
        if (navigationPin !== null && navigationPin !== accepted) throw new FindingsContractError();
        if (result.navigation.availability === 'not_declared') {
          plain = true;
          return fetchPage(category, start);
        }
        navigationPin = accepted;
      }
      return result;
    }

    let summary = retained;
    let firstInsight = !replacement && state.firstInsight ? true : undefined;
    try {
      const expected = await expectedAccountRef(accountId);
      if (!current(run.id)) return;
      if (expected !== active.baseline.account_ref) throw new FindingsContractError();
      // Bind a new publication before requesting a page from the previous selection.
      if (filter && (replacement || (!retained && state.established))) {
        const updated = await fetchPage(null, 0);
        if (!updated || !current(run.id)) return;
        summary = updated;
        const row = updated.tasks.find(t => t.task === filter.task)?.rows.find(r => r.category_id === filter.category_id);
        if (!row?.supporting_messages) {
          endRetries();
          store.setState({ ...accepted, result: updated, retained: null, status: 'ready', replacing: false,
            firstInsight: presentation.admit(updated), established: true });
          return;
        }
        if (offset >= row.occurrences) offset = 0;
        pageOffset = offset;
        if (!changing) {
          firstInsight ??= presentation.admit(updated);
          store.setState({ retained: updated, firstInsight });
        }
        if (!current(run.id)) return;
      }
      const result = await fetchPage(filter ?? null, offset);
      if (!result || !current(run.id)) return;
      const identity = findingsSnapshot(result);
      if (offset > 0 && snapshot !== null && snapshot !== identity) throw new FindingsContractError();
      snapshot = identity;
      endRetries();
      store.setState({ ...accepted, result, retained: null, replacing: false, status: 'ready', message: null, established: true,
        firstInsight: firstInsight ?? presentation.admit(result) });
    } catch (error) {
      if (!current(run.id) || queued) return;
      const recoverable = !(error instanceof FindingsClientError) || error.state === 'error';
      if (changing && recoverable && retained.publication.publication_id === active.baseline.publication_id) {
        const page = retained.category_filter;
        const restoredFilter = page && page.task === filter?.task && page.category_id === filter.category_id ? page : null;
        selected = { ...active, direction: retained.direction, category_filter: restoredFilter };
        snapshot = findingsSnapshot(retained);
        pageOffset = restoredFilter ? retained.evidence_page.offset : 0;
        endRetries();
        store.setState({ status: 'ready', result: retained, retained: null, replacing: false, message: null,
          binding: findingsBinding(active.baseline, retained.direction, restoredFilter), failedDirection: active.direction });
        return;
      }
      const keep = recoverable && !changing && filter && summary?.publication.publication_id === active.baseline.publication_id;
      const failed = () => store.setState({ result: null, retained: keep ? summary : null, replacing: false, retrying: retry.retrying,
        status: error instanceof FindingsClientError ? error.state : 'error',
        message: error instanceof FindingsClientError ? error.message : 'We couldn’t open these results.' });
      const invalid = error instanceof FindingsClientError && error.state === 'building';
      const repeat = () => read(offset, replacement);
      const shown = summary?.category_filter;
      const empty = !summary || changing || filter && (shown?.task !== filter.task || shown.category_id !== filter.category_id
        || summary.evidence_page.offset !== offset);
      if (!retry.failed(error, repeat, empty ? failed : undefined) || invalid) failed();
    } finally {
      if (controller?.signal === run.signal) controller = null;
    }
  }
  function setContext(baseline: FindingsScope | null, next: Context, direction: FindingsDirection,
    category: FindingsCategoryFilter | null = null, publicationPending = false) {
    stopRenewal ??= onResultsRemoved('findings', renew);
    if (resumeOffset !== null && next.creatorAccountId === account) {
      if (readiness()?.findings === 'starting' || publicationPending || next.reconnectGrace && !next.session) return;
      if (!baseline) resumeOffset = null;
    }
    const binding = findingsBinding(baseline, direction, category);

    const previousSession = sessionId;
    const nextSession = next.session?.bridge_session_id;
    if (next.reconnectGrace && !next.protocolError?.fatal && next.creatorAccountId === account
      && (!next.session || nextSession === sessionId) && store.getState().binding === binding && selected) {
      held = true;
      return;
    }
    const changed = held && !next.publications && revision !== next.projection.canonical_revision;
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
    const sameScope = !changed && baseline && selected && sameOwner
      && baseline.profile_sha256 === selected.baseline.profile_sha256
      && JSON.stringify(baseline.requested_window) === JSON.stringify(selected.baseline.requested_window);
    const accept = Boolean(sameScope && !prior && direction === selected?.direction
      && category?.category_id === selected.category_filter?.category_id && category?.task === selected.category_filter?.task);
    if (!accept) endRetries();
    const retain = sameScope && prior && (direction === prior.direction || nextBaseline === baselineKey);
    const replacement = Boolean(retain && (old.replacing || direction !== prior.direction || nextBaseline !== baselineKey));
    const offset = resumeOffset !== null && category && sameOwner ? resumeOffset : replacement && direction === prior?.direction && category && selected?.category_filter?.category_id === category.category_id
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
    if (selected && accept && retry.retrying) store.setState({ binding });
    else store.setState({ ...initial, binding, established, retained: selected && retain ? prior : null, firstInsight: Boolean((retain || resumeOffset !== null) && old.firstInsight) });
    if (selected) {
      resumeOffset = null;
      void read(offset, replacement, accept);
    }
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
  function closeSource() { if (!reading) abort(); store.setState({ sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false, sourceError: null, retrySource: undefined }); }
  function reload() { navigationPin = null; plain = false; snapshot = null; return read(); }
  function dispose() { stopRenewal?.(); stopRenewal = undefined; resumeOffset = null; held = false; invalidate(); contextKey = ''; baselineKey = ''; navigationPin = null; selected = null; account = null; store.setState({ ...initial }); }
  return { ...store, view, actions: { setContext, read, retryPage, reload, invalidate, openSource, showContext, closeSource, dispose } };
}
export type FindingsStore = ReturnType<typeof createFindingsStore>;
