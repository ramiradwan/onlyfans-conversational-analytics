import { createStore } from 'zustand';
import { ResultRead } from './resultRead';

import type { BridgeTransportState } from './transportStore';
import { FindingsClientError } from '../analytics/findingsClient';
import type { FindingsCategoryFilter, FindingsDirection } from '../analytics/findingsContract';
import { reportPin, type FindingsScope } from '../analytics/findingsPublication';
import { createLiteralsClient, InvalidPhraseSelection, type LiteralsClient } from '../analytics/literalsClient';
import { LiteralsContractError, literalKey, subjectKey, literalsSnapshot, type LiteralFindings, type LiteralsRequest } from '../analytics/literalsContract';
import { evidenceKey, expectedAccountRef, parseEvidenceContext, parseSourceEvidence, type EvidenceContext, type QuestionEvidence, type SourceEvidence } from '../analytics/questionContract';
import { contextFailure, quoteFailure } from '../services/questionApi';
import { onResultsRemoved, readiness } from '../services/startupReadiness';

type Context = Pick<BridgeTransportState, 'creatorAccountId' | 'session' | 'connection' | 'projection' | 'publications' | 'readModelState' | 'reconnectGrace' | 'protocolError'>;
export interface LiteralsState {
  status: 'idle' | 'loading' | 'ready' | 'building' | 'unavailable' | 'error'; binding: string; result: LiteralFindings | null; message: string | null;
  sourceContext: EvidenceContext | null; contextLoading: boolean; contextError: string | null;
  source: SourceEvidence | null; sourceLoading: boolean; sourceError: string | null; retrySource?: () => void;
}
const initial: LiteralsState = { status: 'idle', binding: '', result: null, message: null, sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false, sourceError: null, retrySource: undefined };
export const literalsBinding = (baseline: FindingsScope | null, direction: FindingsDirection, conversation: string | null, category?: FindingsCategoryFilter | null) =>
  JSON.stringify([baseline?.account_ref, baseline?.profile_sha256, baseline?.requested_window, direction, conversation, category?.task ?? null, category?.category_id ?? null]);
export function createLiteralsStore(api: LiteralsClient = createLiteralsClient()) {
  const store = createStore<LiteralsState>(() => ({ ...initial }));
  let sessionId: string | undefined;
  let revision: number | undefined;
  let held = false;
  let selected: LiteralsRequest | null = null; let account: string | null = null; let contextKey = ''; let sequence = 0;
  let controller: AbortController | null = null; let snapshot: string | null = null; let activated = false;
  let reading = false;
  const abort = () => { reading = false; sequence += 1; controller?.abort(); controller = null; };
  const current = (id: number) => Boolean(selected && id === sequence);
  function invalidate() { retry.reset(); abort(); store.setState({ result: null, sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false, sourceError: null, retrySource: undefined }); }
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
    const accountId = account; abort(); reading = true; controller = new AbortController(); const signal = controller.signal; const id = sequence;
    if (prior && !snapshot) store.setState({ status: 'loading' });
    else if (!retry.retrying) store.setState({ status: 'loading', result: prior && snapshot && prior.row_page.offset === rowOffset ? prior : null, sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false, sourceError: null, retrySource: undefined, message: null });
    try {
      const expected = await expectedAccountRef(accountId); if (!current(id)) return;
      if (expected !== request.baseline.account_ref) throw new LiteralsContractError();
      const result = await retry.run(controller, () => api.read(request, signal)); if (!current(id)) return;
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
      const same = shown?.row_page.offset === rowOffset && shown.evidence_page.offset === evidenceOffset
        && shown.subject_id === subject && shown.category_id === category;
      const failed = () => store.setState({ ...initial, binding: store.getState().binding,
        status: error instanceof FindingsClientError ? error.state : 'error',
        message: error instanceof FindingsClientError ? error.message : 'We couldn’t open these phrases. Try again.' });
      if (!retry.failed(error, () => read(rowOffset, evidenceOffset, subject, category), same ? undefined : failed)) failed();
    } finally { if (current(id)) reading = false; }
  }
  function setContext(baseline: FindingsScope | null, next: Context, direction: FindingsDirection, conversation: string | null = null, category: FindingsCategoryFilter | null = null) {
    stopRenewal ??= onResultsRemoved('findings', renew);
    if (resume && (readiness()?.findings === 'starting' || !baseline)) return;
    const binding = literalsBinding(baseline, direction, conversation, category);
    const nextSession = next.session?.bridge_session_id;
    if (next.reconnectGrace && !next.protocolError?.fatal && next.creatorAccountId === account
      && (!next.session || nextSession === sessionId) && store.getState().binding === binding && selected) {
      held = true;
      return;
    }
    const changed = held && !next.publications && revision !== next.projection.canonical_revision;
    held = false;
    revision = next.projection.canonical_revision;
    const key = JSON.stringify([binding, baseline, next.creatorAccountId, nextSession, next.connection, next.readModelState]);
    if (!changed && key === contextKey) return;
    const replace = !changed && selected && baseline && next.creatorAccountId === account
      && store.getState().binding === binding && nextSession === sessionId;
    sessionId = nextSession;
    const position = replace ? selected : resume && binding
      === literalsBinding(resume.baseline, resume.direction, resume.conversation_ref, resume.category_filter) ? resume : null;
    const follow = replace && reading && !store.getState().result;
    // A removal can reach this store before the page drops the old publication.
    if (!baseline && selected) resume = selected;
    if (!replace) invalidate();
    contextKey = key; snapshot = null; account = next.creatorAccountId;
    selected = !changed && baseline && account && next.connection === 'connected' && next.readModelState === 'realtime'
      ? { row_offset: 0, evidence_offset: 0, subject_id: null, category_id: null, expected_normalization_sha256: null, ...position,
        baseline: structuredClone(baseline), direction, conversation_ref: conversation, category_filter: category ? { ...category } : null,
        row_limit: 50, evidence_limit: 50 } : null;
    if (!replace || !selected) store.setState({ ...initial, binding, status: selected ? 'idle' : 'unavailable', message: selected ? null : 'Phrases are unavailable for this selection.' });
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
  async function openSource(reference: QuestionEvidence, retried = false) {
    const result = store.getState().result;
    const finding = result?.evidence_page.items.find((v) => evidenceKey(v.reference) === evidenceKey(reference));
    if (!result || !finding) return;
    const row = result.row_page.items.find((v) => v.subject_id === finding.subject_id && v.category_id === finding.category_id);
    abort(); controller = new AbortController(); const signal = controller.signal; const id = sequence;
    store.setState({ sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: true, sourceError: null, retrySource: undefined });
    try {
      const source = parseSourceEvidence(await api.evidence(reference, signal), reference);
      if (!current(id)) return;
      if (selected?.direction !== 'all' && selected?.direction !== source.direction) throw new Error('Direction changed');
      if (row && subjectKey(literalKey(Array.from(source.text).slice(reference.span!.start, reference.span!.end).join('')))
        !== subjectKey(row.literal_key)) throw new Error('Literal changed');
      store.setState({ source, sourceLoading: false });
    } catch (error) { if (current(id)) store.setState({ sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false, ...quoteFailure(error, retried ? undefined : () => { if (current(id)) void openSource(reference, true); }) }); }
  }
  async function showContext() {
    const source = store.getState().source;
    if (!source || !selected || store.getState().contextLoading) return;
    if (!('report_publication' in source.reference) || source.reference.report_publication !== selected.baseline.publication_id) return;
    const request = { reference: source.reference, ...reportPin(selected.baseline), before: 5, after: 5, include_reply: true };
    abort(); controller = new AbortController(); const signal = controller.signal; const id = sequence;
    store.setState({ sourceContext: null, contextLoading: true, contextError: null });
    try {
      const result = parseEvidenceContext(await api.context(request, source, signal), request, source);
      if (current(id) && store.getState().source === source) store.setState({ sourceContext: result, contextLoading: false });
    } catch (error) {
      if (current(id) && store.getState().source === source) store.setState({ contextLoading: false, ...contextFailure(error) });
    }
  }
  function closeSource() { if (!reading) abort(); store.setState({ sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false, sourceError: null, retrySource: undefined }); }
  function dispose() { stopRenewal?.(); stopRenewal = undefined; resume = null; held = false; invalidate(); selected = null; account = null; contextKey = ''; snapshot = null; activated = false; store.setState({ ...initial }); }
  return { ...store, actions: { setContext, load, pageRows, pageEvidence, selectValue, openSource, showContext, closeSource, invalidate, dispose } };
}
export type LiteralsStore = ReturnType<typeof createLiteralsStore>;
