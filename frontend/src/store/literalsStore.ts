import { createStore } from 'zustand';
import { quoteRead } from './quoteRead';
import { ResultRead, recoveryOf } from './resultRead';

import { isLive, type BridgeTransportState } from './transportStore';
import { FindingsClientError } from '../analytics/findingsClient';
import type { FindingsCategoryFilter, FindingsDirection } from '../analytics/findingsContract';
import type { FindingsScope } from '../analytics/findingsPublication';
import { createLiteralsClient, InvalidPhraseSelection, type LiteralsClient } from '../analytics/literalsClient';
import { LiteralsContractError, literalKey, subjectKey, literalsSnapshot, type LiteralFindings, type LiteralsRequest } from '../analytics/literalsContract';
import { evidenceKey, expectedAccountRef, parseEvidenceContext, type QuestionEvidence, type EvidenceContext } from '../analytics/questionContract';
import { QuestionApiError } from '../services/questionApi';
import type { Failure } from '../services/startupCopy';
import { onResultsRemoved, readiness } from '../services/startupReadiness';
import type { ReadFailure } from '../utils/failure';

type Context = Pick<BridgeTransportState, 'creatorAccountId' | 'session' | 'connection' | 'readModelState'>;
export interface LiteralsState {
  status: 'idle' | 'loading' | 'ready' | 'building' | 'unavailable' | 'error'; binding: string; result: LiteralFindings | null;
  /** What follows a failed read. A result that is being replaced stays after it. */
  failure: ReadFailure | null;
  source: EvidenceContext | null; sourceLoading: boolean; sourceFailure: Failure | null;
}
const initial: LiteralsState = { status: 'idle', binding: '', result: null, failure: null, source: null, sourceLoading: false, sourceFailure: null };
export const literalsBinding = (baseline: FindingsScope | null, direction: FindingsDirection, conversation: string | null, category?: FindingsCategoryFilter | null) =>
  JSON.stringify([baseline?.account_ref, baseline?.profile_sha256, baseline?.requested_window, direction, conversation, category?.task ?? null, category?.category_id ?? null]);
export function createLiteralsStore(api: LiteralsClient = createLiteralsClient()) {
  const store = createStore<LiteralsState>(() => ({ ...initial }));
  let sessionId: string | undefined;
  let selected: LiteralsRequest | null = null; let account: string | null = null; let contextKey = ''; let sequence = 0;
  let controller: AbortController | null = null; let snapshot: string | null = null; let activated = false;
  let reading = false;
  const abort = () => { reading = false; sequence += 1; controller?.abort(); controller = null; };
  const current = (id: number) => Boolean(selected && id === sequence);
  function invalidate() { retry.reset(); abort(); store.setState({ result: null, source: null, sourceLoading: false, sourceFailure: null }); }
  const retry = new ResultRead('findings');
  let stopRenewal: (() => void) | undefined;
  let resume: LiteralsRequest | null = null;
  function renew() {
    if (selected) resume = selected;
    invalidate();
    selected = snapshot = null;
    contextKey = '';
    store.setState({ ...initial, status: activated ? 'loading' : 'idle' });
  }
  async function read(rowOffset = 0, evidenceOffset = 0, subject: number | null = null, category: string | null = null): Promise<void> {
    if (!selected || !account) return;
    // The server accepts a place only together with the normalization it belongs to.
    if (selected.expected_normalization_sha256 === null) { rowOffset = evidenceOffset = 0; subject = category = null; }
    const prior = store.getState().result;
    const request: LiteralsRequest = { ...selected, row_offset: rowOffset, evidence_offset: evidenceOffset, subject_id: subject, category_id: category };
    selected = request;
    const accountId = account; abort(); reading = true; controller = new AbortController(); const id = sequence;
    if (!retry.retrying) store.setState({ status: 'loading', failure: null, ...(!prior || snapshot) && { result: prior && prior.row_page.offset === rowOffset ? prior : null,
      source: null, sourceLoading: false, sourceFailure: null } });
    try {
      const expected = await expectedAccountRef(accountId); if (!current(id)) return;
      if (expected !== request.baseline.account_ref) throw new LiteralsContractError();
      const result = await retry.run(controller, signal => api.read(request, signal)); if (!current(id)) return;
      const identity = literalsSnapshot(result);
      if (snapshot !== null && snapshot !== identity) throw new LiteralsContractError();
      if (snapshot !== null && prior && prior.subject_id === subject && prior.category_id === category
        && prior.evidence_page.total !== result.evidence_page.total) throw new LiteralsContractError();
      retry.reset();
      if (rowOffset && !result.row_page.items.length || evidenceOffset && !result.evidence_page.items.length) return load();
      if (request.baseline !== selected.baseline) {
        selected = { ...selected, expected_normalization_sha256: result.normalization_sha256 };
        store.setState({ result });
        return read(rowOffset, evidenceOffset, subject, category);
      }
      snapshot = identity;
      selected = { ...request, expected_normalization_sha256: result.normalization_sha256 };
      store.setState({ ...initial, binding: store.getState().binding, status: 'ready', result });
    } catch (error) {
      if (!current(id)) return;
      if (request.baseline !== selected.baseline) return read(rowOffset, evidenceOffset, subject, category);
      if (error instanceof InvalidPhraseSelection && request.expected_normalization_sha256 !== null
        && (!snapshot || error.outdated)) return load();
      const shown = store.getState().result;
      const recovery = recoveryOf(error);
      const building = error instanceof FindingsClientError && error.state === 'building';
      const stays = !building && recovery !== 'none' && shown?.row_page.offset === rowOffset && shown.evidence_page.offset === evidenceOffset
        && shown.subject_id === subject && shown.category_id === category;
      if (shown && !stays) store.setState({ result: null });
      const failed = (failure: ReadFailure) => store.setState(stays ? { status: 'error', failure } : { ...initial, binding: store.getState().binding,
        status: error instanceof FindingsClientError ? error.state : 'error', failure });
      retry.failed(error, () => read(rowOffset, evidenceOffset, subject, category), failed);
    } finally { if (current(id)) reading = false; }
  }
  function setContext(baseline: FindingsScope | null, next: Context, direction: FindingsDirection, conversation: string | null = null, category: FindingsCategoryFilter | null = null) {
    stopRenewal ??= onResultsRemoved('findings', renew);
    if (resume && (readiness()?.findings === 'starting' || !baseline)) return;
    const binding = literalsBinding(baseline, direction, conversation, category);
    const nextSession = next.session?.bridge_session_id;
    const sameOwner = next.creatorAccountId === account && nextSession === sessionId;
    // Results that were opened stay open over a lost connection.
    const open = Boolean(baseline && next.creatorAccountId && (isLive(next) || sameOwner && selected));
    const key = JSON.stringify([binding, baseline, next.creatorAccountId, nextSession, open]);
    if (key === contextKey) return;
    const replace = selected && baseline && sameOwner && store.getState().binding === binding;
    sessionId = nextSession;
    const position = replace ? selected : resume && binding
      === literalsBinding(resume.baseline, resume.direction, resume.conversation_ref, resume.category_filter) ? resume : null;
    const follow = replace && reading && !store.getState().result;
    // A removal can reach this store before the page drops the old publication.
    if (!baseline && selected) resume = selected;
    if (!replace) invalidate();
    contextKey = key; snapshot = null; account = next.creatorAccountId;
    selected = open && baseline
      ? { row_offset: 0, evidence_offset: 0, subject_id: null, category_id: null, expected_normalization_sha256: null, ...position,
        baseline: structuredClone(baseline), direction, conversation_ref: conversation, category_filter: category ? { ...category } : null,
        row_limit: 50, evidence_limit: 50 } : null;
    if (!replace || !selected) store.setState({ ...initial, binding, status: selected ? 'idle' : 'unavailable' });
    if (selected) {
      if (activated && !follow) void read(selected.row_offset, selected.evidence_offset, selected.subject_id, selected.category_id);
      resume = null;
    }
  }
  function load() { activated = true; snapshot = null; if (selected) selected = { ...selected, expected_normalization_sha256: null }; return read(); }
  function pageRows(offset: number) { const r = store.getState().result; if (r) return read(offset, 0, r.subject_id, r.category_id); }
  function pageEvidence(offset: number) { const r = store.getState().result; if (r) return read(r.row_page.offset, offset, r.subject_id, r.category_id); }
  function selectValue(subject: number | null, category: string | null = null) {
    const r = store.getState().result;
    if (r?.availability === 'available' && (subject === null
      || r.row_page.items.some((v) => v.subject_id === subject && v.category_id === category))) {
      return read(r.row_page.offset, 0, subject, category);
    }
  }
  async function openSource(reference: QuestionEvidence) {
    const result = store.getState().result;
    const finding = result?.evidence_page.items.find((v) => evidenceKey(v.reference) === evidenceKey(reference));
    if (!result || !finding) return;
    const row = result.row_page.items.find((v) => v.subject_id === finding.subject_id && v.category_id === finding.category_id);
    abort(); controller = new AbortController(); const signal = controller.signal;
    store.setState({ source: null, sourceLoading: true, sourceFailure: null });
    await quoteRead('findings', signal, async attempt => {
      const context = parseEvidenceContext(await api.evidence(reference, attempt), reference);
      const source = context.items[context.anchor_index];
      if (selected?.direction !== 'all' && selected?.direction !== source.direction) throw new QuestionApiError('stale', 'This message is no longer available.');
      if (row && subjectKey(literalKey(Array.from(source.text).slice(reference.span!.start, reference.span!.end).join('')))
        !== subjectKey(row.literal_key)) throw new QuestionApiError('stale', 'This message is no longer available.');
      return context;
    }, (source, sourceFailure) => store.setState({ source, sourceLoading: !source && !sourceFailure, sourceFailure }));
  }
  function closeSource() { if (!reading) abort(); store.setState({ source: null, sourceLoading: false, sourceFailure: null }); }
  function dispose() { stopRenewal?.(); stopRenewal = undefined; resume = null; invalidate(); selected = null; account = null; contextKey = ''; snapshot = null; activated = false; store.setState({ ...initial }); }
  return { ...store, actions: { setContext, load, pageRows, pageEvidence, selectValue, openSource, closeSource, invalidate, dispose } };
}
export type LiteralsStore = ReturnType<typeof createLiteralsStore>;
