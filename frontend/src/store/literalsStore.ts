import { createStore } from 'zustand';

import type { BridgeTransportState } from './transportStore';
import { FindingsClientError } from '../analytics/findingsClient';
import type { FindingsCategoryFilter, FindingsDirection } from '../analytics/findingsContract';
import { reportPin, type FindingsScope } from '../analytics/findingsPublication';
import { createLiteralsClient, type LiteralsClient } from '../analytics/literalsClient';
import { literalKey, subjectKey, literalsSnapshot, type LiteralFindings, type LiteralsRequest } from '../analytics/literalsContract';
import { evidenceKey, expectedAccountRef, parseEvidenceContext, parseSourceEvidence, type EvidenceContext, type QuestionEvidence, type SourceEvidence } from '../analytics/questionContract';
import { quoteFailure } from '../services/questionApi';

type Context = Pick<BridgeTransportState, 'creatorAccountId' | 'session' | 'connection' | 'projection' | 'readModelState' | 'reconnectGrace' | 'protocolError'>;
export interface LiteralsState {
  status: 'idle' | 'loading' | 'ready' | 'building' | 'unavailable' | 'error'; binding: string; result: LiteralFindings | null; message: string | null;
  sourceContext: EvidenceContext | null; contextLoading: boolean; contextError: string | null;
  source: SourceEvidence | null; sourceLoading: boolean; sourceError: string | null; retrySource?: () => void;
}
const initial: LiteralsState = { status: 'idle', binding: '', result: null, message: null, sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false, sourceError: null, retrySource: undefined };
export const literalsBinding = (baseline: FindingsScope | null, direction: FindingsDirection, conversation: string | null, category?: FindingsCategoryFilter | null) =>
  JSON.stringify([baseline, direction, conversation, category?.task ?? null, category?.category_id ?? null]);
export function createLiteralsStore(api: LiteralsClient = createLiteralsClient()) {
  const store = createStore<LiteralsState>(() => ({ ...initial }));
  let sessionId: string | undefined;
  let revision: number | undefined;
  let held = false;
  let selected: LiteralsRequest | null = null; let account: string | null = null; let contextKey = ''; let sequence = 0;
  let controller: AbortController | null = null; let snapshot: string | null = null; let activated = false;
  const abort = () => { sequence += 1; controller?.abort(); controller = null; };
  const current = (id: number) => Boolean(selected && id === sequence);
  function invalidate() { abort(); store.setState({ result: null, sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false, sourceError: null, retrySource: undefined }); }
  async function read(rowOffset = 0, evidenceOffset = 0, subject: number | null = null, category: string | null = null) {
    if (!selected || !account) return;
    const prior = store.getState().result;
    const request: LiteralsRequest = { ...selected, row_offset: rowOffset, evidence_offset: evidenceOffset, subject_id: subject, category_id: category };
    const accountId = account; abort(); controller = new AbortController(); const signal = controller.signal; const id = sequence;
    store.setState({ status: 'loading', result: prior && snapshot && prior.row_page.offset === rowOffset ? prior : null, sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false, sourceError: null, retrySource: undefined, message: null });
    try {
      const expected = await expectedAccountRef(accountId); if (!current(id)) return;
      if (expected !== request.baseline.account_ref) throw new Error('Account changed');
      const result = await api.read(request, signal); if (!current(id)) return;
      const identity = literalsSnapshot(result);
      if (snapshot !== null && snapshot !== identity) throw new Error('Literal publication changed');
      if (request.expected_normalization_sha256 !== null && prior && prior.subject_id === subject && prior.category_id === category
        && prior.evidence_page.total !== result.evidence_page.total) throw new Error('Evidence changed');
      snapshot = identity;
      selected = { ...request, expected_normalization_sha256: result.normalization_sha256 };
      store.setState({ status: 'ready', result, message: null });
    } catch (error) {
      if (current(id)) store.setState({ result: null, status: error instanceof FindingsClientError ? error.state : 'error',
        message: error instanceof FindingsClientError ? error.message : 'We couldn’t open these phrases. Try again.' });
    }
  }
  function setContext(baseline: FindingsScope | null, next: Context, direction: FindingsDirection, conversation: string | null = null, category: FindingsCategoryFilter | null = null) {
    const binding = literalsBinding(baseline, direction, conversation, category);
    const nextSession = next.session?.bridge_session_id;
    if (next.reconnectGrace && !next.protocolError?.fatal && next.creatorAccountId === account
      && (!next.session || nextSession === sessionId) && store.getState().binding === binding && selected) {
      held = true;
      return;
    }
    const changed = held && revision !== next.projection.canonical_revision;
    held = false;
    revision = next.projection.canonical_revision;
    sessionId = nextSession;
    const key = JSON.stringify([binding, next.creatorAccountId, nextSession, next.connection, next.readModelState]);
    if (!changed && key === contextKey) return;
    invalidate(); contextKey = key; snapshot = null; account = next.creatorAccountId;
    selected = !changed && baseline && account && next.connection === 'connected' && next.readModelState === 'realtime'
      ? { baseline: structuredClone(baseline), direction, conversation_ref: conversation, category_filter: category ? { ...category } : null,
        row_offset: 0, row_limit: 50, evidence_offset: 0, evidence_limit: 50, subject_id: null, category_id: null, expected_normalization_sha256: null } : null;
    store.setState({ ...initial, binding, status: selected ? 'idle' : 'unavailable', message: selected ? null : 'Phrases are unavailable for this selection.' });
    if (activated && selected) void read();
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
    const request = { reference: source.reference, ...reportPin(selected.baseline), before: 5, after: 5 };
    abort(); controller = new AbortController(); const signal = controller.signal; const id = sequence;
    store.setState({ sourceContext: null, contextLoading: true, contextError: null });
    try {
      const result = parseEvidenceContext(await api.context(request, source, signal), request, source);
      if (current(id) && store.getState().source === source) store.setState({ sourceContext: result, contextLoading: false });
    } catch {
      if (current(id) && store.getState().source === source) store.setState({ contextLoading: false,
        contextError: 'We couldn’t open the nearby messages. Try again.' });
    }
  }
  function closeSource() { abort(); store.setState({ sourceContext: null, contextLoading: false, contextError: null, source: null, sourceLoading: false, sourceError: null, retrySource: undefined }); }
  function dispose() { held = false; invalidate(); selected = null; account = null; contextKey = ''; snapshot = null; activated = false; store.setState({ ...initial }); }
  return { ...store, actions: { setContext, load, pageRows, pageEvidence, selectValue, openSource, showContext, closeSource, invalidate, dispose } };
}
export type LiteralsStore = ReturnType<typeof createLiteralsStore>;
