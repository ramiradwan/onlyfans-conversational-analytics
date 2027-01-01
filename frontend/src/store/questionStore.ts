import { createStore } from 'zustand';
import { quoteRead } from './quoteRead';

import {
  evidenceKey, expectedAccountRef, QuestionContractError, snapshotKey,
  type QuestionCatalog, type QuestionEvidence, type QuestionPlan, type QuestionResult, type EvidenceContext,
} from '../analytics/questionContract';
import type { StateChange } from '../protocol';
import { ResultRead } from './resultRead';
import { isLive, type BridgeTransportState } from './transportStore';
import { createQuestionApi, QuestionApiError, type QuestionApi } from '../services/questionApi';
import type { Failure } from '../services/startupCopy';
import { onResultsRemoved, readiness, resultVersion, waitForReady } from '../services/startupReadiness';
import type { ReadFailure } from '../utils/failure';

type Context = Pick<BridgeTransportState, 'creatorAccountId' | 'session' | 'dataRevision' | 'viewRevision' | 'publications' | 'projection' | 'coverage' | 'connection' | 'readModelState'>;
const sourceRevision = (context: Context) => [context.dataRevision ?? context.viewRevision, context.projection.canonical_revision].join('/');
type SelectedSource = { reference: QuestionEvidence; checkedRevision: string | null; checking: boolean; due: boolean };

export interface QuestionState {
  status: 'idle' | 'running' | 'ready' | 'building' | 'unavailable' | 'stale' | 'error';
  message: string | null;
  /** The list of questions. Without it and without a failure, the list is still being read. */
  catalog: QuestionCatalog | null;
  /** What follows a failed read of the list. */
  failure: ReadFailure | null;
  answerFailure: ReadFailure | null;
  result: QuestionResult | null;
  source: EvidenceContext | null;
  sourceLoading: boolean;
  sourceFailure: Failure | null;
  pageNumber: number;
  canRun: boolean;
}
const initial: QuestionState = { status: 'idle', message: null, catalog: null, failure: null,
  result: null, answerFailure: null, source: null, sourceLoading: false,
  sourceFailure: null, pageNumber: 1, canRun: false };

export function createQuestionStore(api: QuestionApi = createQuestionApi()) {
  const store = createStore<QuestionState>(() => ({ ...initial }));
  let context: Context | null = null;
  let sessionId: string | undefined;
  let sequence = 0;
  let request: AbortController | null = null;
  let expiry: ReturnType<typeof setTimeout> | null = null;
  let requests: QuestionPlan[] = [];
  let stopRenewal: (() => void) | undefined;
  let reopen: string | null = null;
  let pending: { plan: QuestionPlan; number: number } | null = null;
  const answers = new ResultRead('analytics');
  let targetPage = 1;
  let selectedSnapshot: string | null = null;
  let selectedSource: SelectedSource | null = null;
  let expiresAt = 0;
  let listing: AbortController | null = null;
  const list = new ResultRead('analytics');
  const stopList = () => { list.reset(); listing?.abort(); listing = null; };
  const abort = () => { sequence += 1; request?.abort(); request = null; };
  const clearTimer = () => { if (expiry !== null) clearTimeout(expiry); expiry = null; };
  function invalidate(message: string) {
    answers.reset();
    pending = reopen = null;
    selectedSource = null;
    abort(); clearTimer(); requests = []; selectedSnapshot = null; expiresAt = 0;
    store.setState({ result: null, source: null, sourceFailure: null,
      answerFailure: null, sourceLoading: false, status: 'stale',
      message: store.getState().canRun ? message : store.getState().message, pageNumber: 1 });
  }
  const begin = () => { abort(); request = new AbortController(); return { id: sequence, signal: request.signal }; };
  const current = (id: number) => context !== null && sequence === id;
  async function catalog() {
    if (!context?.creatorAccountId) return;
    listing?.abort();
    const read = listing = new AbortController();
    try {
      const value = await list.run(read, signal => api.catalog(signal));
      if (listing !== read) return;
      stopList();
      store.setState({ catalog: value, failure: null });
    } catch (error) {
      if (listing !== read) return;
      list.failed(error, () => void catalog(), failure => store.setState({ failure }));
    }
  }
  function renew() {
    const state = store.getState();
    if (!readiness() || (!state.result && (state.status !== 'running' || !requests.length))) return;
    if (selectedSource) reopen = selectedSource.reference.message_ref;
    selectedSource = null;
    selectedSnapshot = null;
    pending = { plan: requests[0], number: 1 };
    requests = [];
    if (state.canRun) void page(pending.plan, 1, true);
    else store.setState({ result: null, source: null, sourceFailure: null });
  }
  function setContext(next: Context, changes?: readonly StateChange[]) {
    stopRenewal ??= onResultsRemoved('metrics', renew);
    const previous = context;
    const gap = context?.viewRevision != null && next.viewRevision !== null
      && (next.viewRevision > context.viewRevision + 1 || next.viewRevision < context.viewRevision);
    const sameAccount = context?.creatorAccountId === next.creatorAccountId;
    const nextSession = next.session?.bridge_session_id;
    const sameSession = sameAccount && sessionId === nextSession;
    context = next;
    sessionId = nextSession;
    if (!sameSession) {
      invalidate('');
      stopList();
      store.setState({ catalog: null, failure: null });
    }
    const state = store.getState();
    const reconnecting = !isLive(next);
    // An answer and its source stay over a lost connection, because the removals are known after it.
    // A question that is running is asked again.
    if (reconnecting && next.session?.binding && state.catalog) {
      if (state.canRun) abort();
      store.setState({ canRun: false });
      return;
    }
    const finished = next.projection.projected_revision > 0 || next.projection.projected_at !== null || state.catalog !== null;
    const canRun = Boolean(next.creatorAccountId && finished && !reconnecting);
    const message = canRun ? null : !reconnecting ? 'Questions open when your first results are ready.'
      : !finished && next.connection === 'connecting' && next.projection.status === 'pending'
        ? 'Questions aren’t ready yet.'
        : 'You can’t run a question right now.';
    const location = state.source?.location;
    const removed = location && changes?.some(change =>
      (change.type === 'conversation.delete' || change.type === 'message.tail.delete')
      && change.conversation_id === location.conversation_id);
    const hide = selectedSource && (removed || gap && !next.session?.binding);
    if (!hide && sameSession && state.canRun === canRun && (canRun || state.message === message)) {
      if (!canRun || !selectedSource) return;
      const revision = sourceRevision(next);
      if (selectedSource.checking) {
        if (previous && sourceRevision(previous) !== revision) selectedSource.due = true;
      } else if (selectedSource.checkedRevision !== revision) {
        void checkSource(selectedSource);
      }
      return;
    }
    if (!canRun) { abort(); stopList(); }
    if (selectedSource) {
      selectedSource.checkedRevision = null;
      selectedSource.checking = false;
      selectedSource.due = false;
    }
    const kept = canRun && sameSession && state.catalog && !hide;
    store.setState({ canRun, message, failure: null, status: canRun ? (state.result ? 'ready' : 'idle') : 'unavailable',
      ...(!kept && { source: null, sourceLoading: Boolean(selectedSource || reopen),
        sourceFailure: null }) });
    if (canRun && pending) void page(pending.plan, pending.number, true);
    else if (canRun && selectedSource) void checkSource(selectedSource);
    else if (canRun && !state.catalog) void catalog();
  }
  async function page(plan: QuestionPlan, number: number, restoring = false): Promise<void> {
    const account = context?.creatorAccountId;
    if (!account || !store.getState().canRun) return;
    if (!store.getState().catalog?.questions.some((q) => q.question === plan.question && q.enabled)) return;
    selectedSource = null;
    if (!restoring) { answers.reset(); targetPage = number; }
    pending = { plan, number };
    const run = begin();
    if (!restoring) clearTimer();
    store.setState({ status: 'running', answerFailure: answers.retrying ? store.getState().answerFailure : null, message: null, result: null, source: null,
      sourceFailure: null, sourceLoading: Boolean(reopen) });
    try {
      const expected = await expectedAccountRef(account);
      if (!current(run.id)) return;
      const result = await answers.run(request!, async signal => {
        if (readiness() && readiness()?.analytics !== 'ready') await waitForReady('analytics', signal);
        const version = resultVersion('metrics');
        const value = await api.answer(plan, signal);
        if (version !== resultVersion('metrics')) throw new QuestionApiError('stale', 'Results changed.');
        return value;
      });
      if (!current(run.id)) return;
      if (result.question.account_ref !== expected) throw new QuestionContractError();
      if (selectedSnapshot !== null && snapshotKey(result) !== selectedSnapshot) throw new QuestionApiError('stale', 'Results changed.');
      const due = result.question.snapshot.retention_due_at;
      expiresAt = Math.min(expiresAt || Date.now() + 15 * 60_000, due ? Date.parse(due) : Infinity);
      const lifetime = expiresAt - Date.now();
      if (lifetime <= 0) throw new QuestionApiError('stale', 'These results expired.');
      answers.reset();
      selectedSnapshot = snapshotKey(result);
      requests[number - 1] = { ...plan, cutoff: result.question.cutoff };
      if (number < targetPage && result.next_cursor) {
        return page({ ...requests[number - 1], cursor: result.next_cursor }, number + 1, true);
      }
      clearTimer();
      pending = null;
      const selection = reopen;
      reopen = null;
      store.setState({ result, answerFailure: null, pageNumber: number, status: 'ready', sourceLoading: Boolean(selection) });
      expiry = setTimeout(() => restart(requests[0]), lifetime);
      if (selection) {
        const reference = result.page.rows.flatMap(row => row.evidence).find(ref => ref.message_ref === selection);
        if (reference) await readSource(reference);
        else closeSource();
      }
    } catch (error) {
      if (!current(run.id)) return;
      const stale = error instanceof QuestionApiError && error.state === 'stale' && (error.status !== 404 || plan.cursor != null);
      answers.failed(stale ? new QuestionContractError() : error,
        () => stale ? restart(requests[0] ?? plan) : void page(plan, number, true), answerFailure => {
          if (answerFailure.recovery !== 'repeats') pending = reopen = null;
          store.setState({ answerFailure, status: answerFailure.recovery === 'repeats' ? 'running' : 'error', sourceLoading: false });
        });
    }
  }
  function restart(first: QuestionPlan) {
    // Drop expired data and cursors together. Keep the chosen cutoff.
    reopen = null;
    selectedSnapshot = null;
    expiresAt = 0;
    requests = [];
    clearTimer();
    pending = { plan: first, number: 1 };
    store.setState({ result: null, source: null, sourceFailure: null, sourceLoading: false });
    void page(first, 1, true);
  }
  async function run(plan: QuestionPlan) {
    if (!store.getState().canRun) return;
    pending = reopen = null;
    requests = []; selectedSnapshot = null; expiresAt = 0; await page({ ...plan, cutoff: plan.cutoff ?? new Date().toISOString() }, 1);
  }
  async function next() {
    const { result, pageNumber } = store.getState();
    if (result?.next_cursor && pageNumber < 50) await page({ ...requests[pageNumber - 1], cursor: result.next_cursor }, pageNumber + 1);
  }
  async function previous() { const n = store.getState().pageNumber; if (n > 1) await page(requests[n - 2], n - 1); }
  async function openSource(reference: QuestionEvidence) {
    const result = store.getState().result;
    if (!result?.page.rows.some(r => r.evidence.some(e => evidenceKey(e) === evidenceKey(reference)))) return;
    await readSource(reference);
  }
  function readSource(reference: QuestionEvidence) {
    const { result, canRun } = store.getState();
    if (!result || !canRun) return;
    selectedSource = { reference, checkedRevision: null, checking: false, due: false };
    store.setState({ source: null, sourceLoading: true, sourceFailure: null });
    return checkSource(selectedSource);
  }
  async function checkSource(selection: SelectedSource) {
    if (!context?.creatorAccountId) return;
    const revision = sourceRevision(context);
    const { reference } = selection;
    const run = begin();
    selection.checking = true;
    selection.due = false;
    await quoteRead('analytics', run.signal, signal => api.evidence(reference, signal), (source, sourceFailure) => {
      if (!current(run.id)) return;
      selection.checking = !source && (!sourceFailure || sourceFailure.recovery === 'repeats');
      selection.checkedRevision = revision;
      if (source && selection.due) {
        void checkSource(selection);
        return;
      }
      if (!source && !selection.checking) selectedSource = null;
      store.setState({ source, sourceFailure, sourceLoading: !source && !sourceFailure });
    });
  }
  function closeSource() {
    selectedSource = null;
    if (!reopen) abort();
    reopen = null;
    store.setState({ source: null, sourceLoading: false, sourceFailure: null });
  }
  function dispose() {
    stopRenewal?.(); stopRenewal = undefined;
    pending = reopen = null;
    selectedSource = null;
    answers.reset(); abort(); stopList(); clearTimer(); context = null; sessionId = undefined; requests = []; selectedSnapshot = null; expiresAt = 0;
    store.setState({ ...initial });
  }
  return { ...store, actions: { setContext, run, next, previous, openSource,
    closeSource, dispose, invalidate } };
}
export type QuestionStore = ReturnType<typeof createQuestionStore>;
