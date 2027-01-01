import { createStore } from 'zustand';
import { quoteRead } from './quoteRead';
import { ResultRead, recoveryOf } from './resultRead';

import { isLive, type BridgeTransportState } from './transportStore';
import { createFindingsClient, FindingsClientError, type FindingsClient } from '../analytics/findingsClient';
import { FindingsContractError } from '../analytics/findingsContract';
import { findingsSnapshot, type FindingsCategoryFilter, type FindingsDirection, type FindingsRequest, type FindingsResponse } from '../analytics/findingsContract';
import { MESSAGES_PER_PAGE } from '../analytics/findingsCopy';
import type { FindingsScope } from '../analytics/findingsPublication';
import { evidenceKey, expectedAccountRef, parseEvidenceContext, type QuestionEvidence, type EvidenceContext } from '../analytics/questionContract';
import { QuestionApiError } from '../services/questionApi';
import type { Failure } from '../services/startupCopy';
import { onResultsRemoved, readiness, resultVersion } from '../services/startupReadiness';
import type { ReadFailure } from '../utils/failure';

type Context = Pick<BridgeTransportState, 'creatorAccountId' | 'session' | 'connection' | 'readModelState'>;
export interface FindingsState {
  status: 'unavailable' | 'loading' | 'ready' | 'building' | 'stale' | 'error';
  binding: string;
  result: FindingsResponse | null;
  retained: FindingsResponse | null;
  /** `retained` is an earlier result that stays until the new one is there. */
  replacing: boolean;
  /** What follows a failed read. A result that is being replaced stays after it, and so does the one of another direction. */
  failure: ReadFailure | null;
  established: boolean;
  firstInsight: boolean;
  source: EvidenceContext | null;
  sourceLoading: boolean;
  sourceFailure: Failure | null;
}
const initial: FindingsState = { status: 'unavailable', binding: '', result: null, retained: null, replacing: false,
  failure: null, established: false, firstInsight: false,
  source: null, sourceLoading: false, sourceFailure: null };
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
  function invalidate() { endRetries(); abort(); store.setState({ result: null, retained: null, replacing: false, firstInsight: false, source: null, sourceLoading: false, sourceFailure: null }); }
  let stopRenewal: (() => void) | undefined;
  let resumeOffset: number | null = null;
  const retry = new ResultRead('findings');
  function endRetries() {
    retry.reset();
    if (store.getState().failure?.recovery === 'repeats') store.setState({ failure: null });
  }
  function renew() {
    const state = store.getState();
    resumeOffset = pageOffset;
    invalidate();
    reading = null;
    navigationPin = snapshot = selected = null;
    baselineKey = contextKey = '';
    store.setState({ status: 'loading', binding: '', firstInsight: state.firstInsight, failure: null });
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
    pageOffset = offset;
    if (!retry.retrying) store.setState({ ...initial, binding: state.binding, established: state.established, status: 'loading',
      retained, firstInsight: state.firstInsight, replacing: replacement });

    async function fetchPage(category: FindingsCategoryFilter | null, start: number): Promise<FindingsResponse | null> {
      const request: FindingsRequest = { ...active, category_filter: category, evidence_offset: start };
      if (view === 'grouped' && !plain) {
        request.view = 'grouped';
        request.expected_navigation_sha256 = navigationPin;
      }
      const result = await retry.run(controller!, signal => client.read(request, signal));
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
          store.setState({ result: updated, retained: null, status: 'ready', replacing: false,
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
      store.setState({ result, retained: null, replacing: false, status: 'ready', failure: null, established: true,
        firstInsight: firstInsight ?? presentation.admit(result) });
    } catch (error) {
      if (!current(run.id) || queued) return;
      const invalid = error instanceof FindingsClientError && error.state === 'building';
      if (invalid) store.setState({ status: 'building', result: null, retained: null, failure: null });
      const recovery = recoveryOf(error);
      // The topics stay when only the messages of one can't be read.
      const keep = !invalid && !changing && filter && summary?.publication.publication_id === active.baseline.publication_id;
      const shown = summary?.category_filter;
      const stays = summary && !invalid && !changing && recovery !== 'none' && (!filter || shown?.task === filter.task
        && shown.category_id === filter.category_id && summary.evidence_page.offset === offset);
      const failed = (failure: ReadFailure) => store.setState({ result: null, failure, ...(stays ? { retained: summary, replacing: true, status: 'error' }
        : { retained: keep ? summary : null, replacing: false, status: error instanceof FindingsClientError ? error.state : 'error' }) });
      retry.failed(error, () => read(offset, replacement), invalid ? undefined : failed);
    } finally {
      if (controller?.signal === run.signal) controller = null;
    }
  }
  function setContext(baseline: FindingsScope | null, next: Context, direction: FindingsDirection,
    category: FindingsCategoryFilter | null = null, publicationPending = false) {
    stopRenewal ??= onResultsRemoved('findings', renew);
    if (resumeOffset !== null && next.creatorAccountId === account) {
      if (readiness()?.findings === 'starting' || publicationPending || !isLive(next)) return;
      if (!baseline) resumeOffset = null;
    }
    const binding = findingsBinding(baseline, direction, category);

    const nextSession = next.session?.bridge_session_id;
    const sameOwner = next.creatorAccountId === account && nextSession === sessionId;
    // Results that were opened stay open over a lost connection.
    const open = Boolean(baseline && next.creatorAccountId && (isLive(next) || sameOwner && selected));
    sessionId = nextSession;
    const key = JSON.stringify([next.creatorAccountId, nextSession, open]);
    if (key === contextKey && store.getState().binding === binding) return;
    const nextBaseline = JSON.stringify([baseline, next.creatorAccountId, nextSession]);
    const old = store.getState();
    const prior = old.result ?? old.retained;
    const sameScope = baseline && selected && sameOwner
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
    selected = open && baseline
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
  async function openSource(reference: QuestionEvidence) {
    const result = store.getState().result;
    if (!result?.evidence_page.items.some((item) => evidenceKey(item.reference) === evidenceKey(reference))) return;
    const run = begin();
    store.setState({ source: null, sourceLoading: true, sourceFailure: null });
    await quoteRead('findings', run.signal, async attempt => {
      const context = parseEvidenceContext(await client.evidence(reference, attempt), reference);
      const source = context.items[context.anchor_index];
      if (selected?.direction !== 'all' && selected?.direction !== source.direction) throw new QuestionApiError('stale', 'This message is no longer available.');
      return context;
    }, (source, sourceFailure) => store.setState({ source, sourceLoading: !source && !sourceFailure, sourceFailure }));
  }
  function closeSource() { if (!reading) abort(); store.setState({ source: null, sourceLoading: false, sourceFailure: null }); }
  function dispose() { stopRenewal?.(); stopRenewal = undefined; resumeOffset = null; invalidate(); contextKey = ''; baselineKey = ''; navigationPin = null; selected = null; account = null; store.setState({ ...initial }); }
  return { ...store, view, actions: { setContext, read, invalidate, openSource, closeSource, dispose } };
}
export type FindingsStore = ReturnType<typeof createFindingsStore>;
