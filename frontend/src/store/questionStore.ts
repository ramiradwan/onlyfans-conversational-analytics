import { createStore } from 'zustand';

import {
  evidenceKey, expectedAccountRef, QuestionContractError, snapshotKey,
  type QuestionCatalog, type QuestionEvidence, type QuestionPlan, type QuestionResult, type SourceEvidence,
} from '../analytics/questionContract';
import type { MessagePageResponse, StateChange } from '../protocol';
import type { BridgeTransportState } from './transportStore';
import { createMessageApi, type MessageApi } from '../services/messageApi';
import { createQuestionApi, QuestionApiError, quoteFailure, type QuestionApi } from '../services/questionApi';

type Context = Pick<BridgeTransportState, 'creatorAccountId' | 'session' | 'dataRevision' | 'viewRevision' | 'publications' | 'projection' | 'coverage' | 'connection' | 'readModelState'>;
const sourceRevision = (context: Context) => [context.dataRevision ?? context.viewRevision, context.projection.canonical_revision].join('/');
type Selection = { reference: QuestionEvidence; before?: string | null };
type SelectedSource = Selection & { checkedRevision: string | null; checking: boolean; due: boolean };

export interface QuestionState {
  status: 'idle' | 'loading' | 'running' | 'ready' | 'building' | 'unavailable' | 'stale' | 'error';
  message: string | null;
  catalog: QuestionCatalog | null;
  result: QuestionResult | null;
  source: SourceEvidence | null;
  sourceLoading: boolean;
  thread: MessagePageResponse | null;
  threadPhase: 'evidence' | 'messages' | null;
  sourceError: string | null; retrySource?: () => void;
  pageNumber: number;
  canRun: boolean;
}
const initial: QuestionState = { status: 'idle', message: null, catalog: null,
  result: null, source: null, sourceLoading: false, thread: null,
  threadPhase: null, sourceError: null, retrySource: undefined, pageNumber: 1, canRun: false };

export function createQuestionStore(api: QuestionApi = createQuestionApi(), messages: MessageApi = createMessageApi()) {
  const store = createStore<QuestionState>(() => ({ ...initial }));
  let context: Context | null = null;
  let sessionId: string | undefined;
  let sequence = 0;
  let request: AbortController | null = null;
  let expiry: ReturnType<typeof setTimeout> | null = null;
  let requests: QuestionPlan[] = [];
  let selectedSnapshot: string | null = null;
  let selectedSource: SelectedSource | null = null;
  let expiresAt = 0;
  const abort = () => { sequence += 1; request?.abort(); request = null; };
  const clearTimer = () => { if (expiry !== null) clearTimeout(expiry); expiry = null; };
  function invalidate(message: string) {
    selectedSource = null;
    abort(); clearTimer(); requests = []; selectedSnapshot = null; expiresAt = 0;
    store.setState({ result: null, source: null, thread: null, sourceError: null, retrySource: undefined,
      sourceLoading: false, threadPhase: null, status: 'stale',
      message: store.getState().canRun ? message : store.getState().message, pageNumber: 1 });
  }
  const begin = () => { abort(); request = new AbortController(); return { id: sequence, signal: request.signal }; };
  const current = (id: number) => context !== null && sequence === id;
  function failed(error: unknown, id: number) {
    if (!current(id)) return;
    clearTimer();
    const known = error instanceof QuestionApiError;
    store.setState({ status: known ? error.state : 'error',
      message: known || error instanceof QuestionContractError ? error.message : 'The question could not be completed. Try again.',
      result: null, source: null, thread: null, sourceLoading: false, threadPhase: null });
  }
  async function catalog() {
    if (!context?.creatorAccountId) return;
    const run = begin();
    store.setState({ status: 'loading', catalog: null });
    try {
      const value = await api.catalog(run.signal);
      if (current(run.id)) store.setState({ catalog: value, status: 'idle', message: null });
    } catch (error) { failed(error, run.id); }
  }
  function setContext(next: Context, changes?: readonly StateChange[]) {
    const previous = context;
    const gap = context?.viewRevision != null && next.viewRevision !== null
      && (next.viewRevision > context.viewRevision + 1 || next.viewRevision < context.viewRevision);
    const reconnected = context?.session?.connection_id !== next.session?.connection_id;
    const sameAccount = context?.creatorAccountId === next.creatorAccountId;
    const offline = next.connection !== 'connected';
    const nextSession = next.session?.bridge_session_id ?? (sameAccount && offline ? sessionId : undefined);
    const sameSession = sameAccount && sessionId === nextSession;
    context = next;
    sessionId = nextSession;
    if (!sameSession) {
      invalidate('');
      store.setState({ catalog: null });
    }
    if (selectedSource && previous?.publications && previous.publications.metrics !== next.publications?.metrics) closeSource();
    const state = store.getState();
    const reconnecting = offline || next.readModelState !== 'realtime';
    const finished = next.projection.projected_revision > 0 || next.projection.projected_at !== null || state.catalog !== null;
    const canRun = Boolean(next.creatorAccountId && finished && !reconnecting);
    const message = canRun ? null : reconnecting
      ? 'Questions are unavailable while the app connects.'
      : 'Questions open when your first results are ready.';
    const location = state.source?.location;
    const removed = location && changes?.some(change =>
      (change.type === 'conversation.delete' || change.type === 'message.tail.delete')
      && change.conversation_id === location.conversation_id
      && (change.type === 'conversation.delete' || change.message_id === location.message_id
        || state.thread?.items.some(item => item.message_id === change.message_id)));
    const hide = selectedSource && (removed || gap || reconnected);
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
    if (!canRun) abort();
    if (selectedSource) {
      selectedSource.checkedRevision = null;
      selectedSource.checking = false;
      selectedSource.due = false;
    }
    store.setState({ canRun, message, status: canRun ? (state.result ? 'ready' : 'idle') : 'unavailable',
      source: null, thread: null, sourceLoading: Boolean(selectedSource), threadPhase: null,
      sourceError: null, retrySource: undefined });
    if (canRun && selectedSource) void checkSource(selectedSource);
    else if (canRun && !state.catalog) void catalog();
  }
  async function page(plan: QuestionPlan, number: number) {
    const account = context?.creatorAccountId;
    if (!account || !store.getState().canRun) return;
    if (!store.getState().catalog?.questions.some((q) => q.question === plan.question && q.enabled)) return;
    selectedSource = null;
    const run = begin(); clearTimer();
    store.setState({ status: 'running', message: null, result: null, source: null,
      thread: null, sourceError: null, retrySource: undefined, sourceLoading: false, threadPhase: null });
    try {
      const expected = await expectedAccountRef(account);
      if (!current(run.id)) return;
      const result = await api.answer(plan, run.signal);
      if (!current(run.id)) return;
      if (result.question.account_ref !== expected
        || (selectedSnapshot !== null && snapshotKey(result) !== selectedSnapshot)) throw new QuestionContractError();
      const due = result.question.snapshot.retention_due_at;
      expiresAt = Math.min(expiresAt || Date.now() + 15 * 60_000, due ? Date.parse(due) : Infinity);
      const lifetime = expiresAt - Date.now();
      if (lifetime <= 0) throw new QuestionApiError('stale', 'These results expired. Run the question again.');
      selectedSnapshot = snapshotKey(result);
      requests[number - 1] = { ...plan, cutoff: result.question.cutoff };
      store.setState({ result, pageNumber: number, status: 'ready' });
      expiry = setTimeout(() => invalidate('These results expired. Run the question again.'), lifetime);
    } catch (error) { failed(error, run.id); }
  }
  async function run(plan: QuestionPlan) {
    if (!store.getState().canRun) return;
    requests = []; selectedSnapshot = null; expiresAt = 0; await page(plan, 1);
  }
  async function next() {
    const { result, pageNumber } = store.getState();
    if (result?.next_cursor && pageNumber < 50) await page({ ...requests[pageNumber - 1], cursor: result.next_cursor }, pageNumber + 1);
  }
  async function previous() { const n = store.getState().pageNumber; if (n > 1) await page(requests[n - 2], n - 1); }
  async function openSource(reference: QuestionEvidence) {
    const result = store.getState().result;
    if (!result?.page.rows.some(r => r.evidence.some(e => evidenceKey(e) === evidenceKey(reference)))) return;
    await readSource({ reference });
  }
  async function openConversation(older = false) {
    const { source, thread } = store.getState();
    if (source && (!older || thread?.older_cursor)) {
      await readSource({ reference: source.reference, before: older ? thread!.older_cursor : null });
    }
  }
  function readSource(selection: Selection, retried = false) {
    const { result, canRun, source } = store.getState();
    if (!result || !canRun) return;
    selectedSource = { ...selection, checkedRevision: null, checking: false, due: false };
    const hide = retried || selection.before === undefined;
    store.setState({ source: hide ? null : source, thread: null, sourceLoading: hide,
      threadPhase: selection.before === undefined ? null : 'evidence', sourceError: null, retrySource: undefined });
    return checkSource(selectedSource, retried);
  }
  async function checkSource(selection: SelectedSource, retried = false) {
    if (!context?.creatorAccountId) return;
    const account = context.creatorAccountId;
    const revision = sourceRevision(context);
    const { reference, before } = selection;
    const { source, thread } = store.getState();
    const run = begin();
    selection.checking = true;
    selection.due = false;
    try {
      const checked = await api.evidence(reference, run.signal);
      if (!current(run.id)) return;
      let loaded = thread;
      if (!selection.due && before !== undefined && !thread) {
        store.setState({ threadPhase: 'messages' });
        loaded = await messages.getPage({ conversationId: checked.location.conversation_id,
          before, limit: 50, signal: run.signal });
        if (!current(run.id)) return;
        if (loaded.creator_account_id !== account || loaded.conversation_id !== checked.location.conversation_id) throw new QuestionContractError();
      }
      selection.checking = false;
      selection.checkedRevision = revision;
      if (selection.due) {
        void checkSource(selection, retried);
        return;
      }
      if (!source || loaded !== thread) {
        store.setState({ source: checked, sourceLoading: false, thread: loaded, threadPhase: null });
      }
    } catch (error) {
      if (!current(run.id)) return;
      selectedSource = null;
      const retry = retried ? undefined : () => { if (current(run.id)) void readSource({ reference, before }, true); };
      store.setState({ source: null, thread: null, sourceLoading: false, threadPhase: null, ...quoteFailure(error, retry) });
    }
  }
  function closeSource() {
    selectedSource = null;
    abort();
    store.setState({ source: null, sourceLoading: false, thread: null, threadPhase: null, sourceError: null, retrySource: undefined });
  }
  function dispose() {
    selectedSource = null;
    abort(); clearTimer(); context = null; sessionId = undefined; requests = []; selectedSnapshot = null; expiresAt = 0;
    store.setState({ ...initial });
  }
  return { ...store, actions: { setContext, catalog, run, next, previous, openSource, openConversation,
    closeSource, dispose, invalidate } };
}
export type QuestionStore = ReturnType<typeof createQuestionStore>;
