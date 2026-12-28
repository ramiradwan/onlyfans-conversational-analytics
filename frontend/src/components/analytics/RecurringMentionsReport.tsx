import ArrowBackRounded from '@mui/icons-material/ArrowBackRounded';
import DownloadOutlined from '@mui/icons-material/DownloadOutlined';
import SearchRounded from '@mui/icons-material/SearchRounded';
import { Alert, Box, Button, IconButton, Stack, TextField, Tooltip, Typography, useMediaQuery } from '@mui/material';
import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from 'react';

import { MessageCard } from './MessageCard';
import { Fans, Phrases, ReportStatus } from './RecurringPhrases';
import type { ReportProgress } from './reportProgressPresentation';
import { samePublication, type FindingsScope } from '../../analytics/findingsPublication';
import { subjectKey } from '../../analytics/literalsContract';
import { evidenceKey, expectedAccountRef, type ReportEvidence, type EvidenceContext } from '../../analytics/questionContract';
import { exportRecurringReport, readEarlier, ReportPublicationChanged, resolveRecurringQuote, savedPhraseGroupingUnavailable, savedReportReadError, type RecurringMentionsClient, type RecurringReport, type RecurringReportRequest, type RecurringRow } from '../../analytics/recurringMentions';
import { textAnalysisDigest } from '../../analytics/textAnalysisContract';
import { useInterrupted } from '../../hooks/useInterrupted';
import { useReportExpiry } from '../../hooks/useReportExpiry';
import { useQuietReturn, useRenewedSource, useReportReset, useSavedResults } from '../../hooks/useStartupMessage';
import { quoteFailure } from '../../services/questionApi';
import { exportSavedJson } from '../../services/savedDataExport';
import { useAnalyticsStore } from '../../store/analyticsStore';
import { ResultSlot } from '../ui/ResultSlot';
import { WaitingWords } from '../ui/StartupStatus';
import { StartupState } from '../ui/StateCard';

const pageSize = 20;
const number = new Intl.NumberFormat();
type Page = {
  subjectId: number | null; normalization: string | null;
  rows: (string | null)[]; evidence: (string | null)[];
};
const firstPage: Page = { subjectId: null, normalization: null, rows: [null], evidence: [null] };
type PhraseOrder = (string | null)[];
const phraseKeys = (report: RecurringReport) => report.row_page.items.map(row => subjectKey(row.literal_key));
function filtered(order: PhraseOrder, query: string | null) {
  const match = subjectKey(query?.trim() ?? '');
  return order.filter(key => key === null || key.includes(match));
}

// A new publication can change the ranking, even pushing the last phrase off a full page.
// Keep only surviving keys, leaving one place for the button that reveals new arrivals.
function keepOrder(keys: string[], previous?: PhraseOrder): PhraseOrder {
  if (!previous?.length || !keys.length) return keys;
  const kept = previous.filter((key): key is string => key !== null && keys.includes(key));
  if (kept.length === keys.length) return kept;
  const gap = previous.findIndex(key => !key || !keys.includes(key));
  const order: PhraseOrder = kept;
  order.splice(gap < 0 ? kept.length : gap, 0, null);
  return order;
}

type SourceState = { reference: ReportEvidence; source: EvidenceContext | null; sourceError: string | null; retrySource?: () => void };
type Props = {
  account: string; baseline: FindingsScope | null; client: RecurringMentionsClient;
  progress?: ReportProgress; preparing?: boolean; replacing?: boolean; renewing?: boolean;
  onRefreshBaseline: () => void | Promise<void>; selection?: { current: string | null }; initialPage?: RecurringReport | null;
};

/** Entry is keyed by the authenticated desktop session. The snapshot key also excludes stale report or source reads. */
export function RecurringMentionsReport({ account, baseline, client, onRefreshBaseline, selection, initialPage, progress, preparing, replacing: updating, renewing: restoring }: Props) {
  const unavailable = useAnalyticsStore(state => state.publicationStatus === 'unavailable');
  const requested = !preparing || Boolean(initialPage);
  const phone = useMediaQuery('(max-width: 899px)');
  const [details, setDetails] = useState(false);
  const [query, setQuery] = useState<string | null>(null);
  const search = useRef<HTMLInputElement>(null);
  const searching = query !== null;
  useLayoutEffect(() => { if (searching) search.current?.focus(); }, [searching]);
  const back = useRef<HTMLButtonElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const wasOpen = useRef(false);
  useLayoutEffect(() => {
    if (!phone) return;
    if (details) back.current?.focus();
    else if (wasOpen.current) list.current?.querySelector<HTMLButtonElement>('[data-result-key][aria-current=true]')?.focus();
    wasOpen.current = details;
  }, [phone, details]);
  const [page, setPage] = useState<Page>(firstPage);
  const [revision, setRevision] = useState(0);
  const [read, setRead] = useState<{ key: string; rowsKey: string; page: Page; order: PhraseOrder; expanded?: RecurringReport[]; reopening?: boolean; report: RecurringReport | null; error?: string } | null>(null);
  const [source, setSource] = useState<SourceState | null>(null);
  const messages = useRef<HTMLDivElement>(null);
  const expandedFans = useRef(new Map<string, number>());
  const focusMessage = useRef<string | null>(null);
  function restoreFocus() {
    // A replacement page may have remounted the button while the dialog was open.
    const match = Array.from(messages.current?.querySelectorAll<HTMLButtonElement>('[data-result-key]') ?? [])
      .find(button => button.dataset.resultKey === focusMessage.current);
    if (document.activeElement === document.body || document.activeElement?.closest('[role="dialog"]')) {
      match?.focus({ preventScroll: true });
    }
    focusMessage.current = null;
  }
  const sourceController = useRef<AbortController | null>(null);
  const exportController = useRef<AbortController | null>(null);
  const [exportStatus, setExportStatus] = useState<'idle' | 'exporting' | 'error'>('idle');
  const localSelection = useRef<string | null>(null);
  const remembered = selection ?? localSelection;
  const snapshotKey = baseline && JSON.stringify([baseline.account_ref, baseline.publication_id]);
  const previousSnapshot = useRef<string | null>(null);
  const retried = useRef(false);
  const key = JSON.stringify([snapshotKey, page, revision]);
  const rowsKey = JSON.stringify([account, baseline?.account_ref, baseline?.profile_sha256, baseline?.requested_window, revision]);
  const prior = requested && baseline && read?.rowsKey === rowsKey ? read.report : null;
  const replacing = Boolean(prior && (updating || baseline && !samePublication(prior.publication, baseline)));
  const visible = replacing ? read!.page : page;
  const report = read?.page.rows === visible.rows ? prior : null;
  const readingQuotes = !replacing && report && read?.key !== key;
  const readError = read?.key === key ? read.error : null;
  const loading = requested && Boolean(baseline) && !report && !readError;
  const { startup, renewing: clearing, blocked, version } = useSavedResults('report', Boolean(report), requested && !report && !readError && !unavailable);
  const renewing = restoring || clearing;
  const live = useQuietReturn(Boolean(renewing), progress?.title ?? null);
  const readController = useRef<AbortController | null>(null);
  const resume = useRef<{ rows: number; evidence: number; phrase: Promise<string> | null } | null>(null);
  const orderFor = useEffectEvent((keys: string[]) => {
    const order = keepOrder(keys, read?.rowsKey === rowsKey && read.page.rows.length === page.rows.length ? read.order : undefined);
    return { order, shown: filtered(order, query) };
  });
  function reset() {
    expandedFans.current.clear();
    readController.current?.abort();
    sourceController.current?.abort();
    exportController.current?.abort();
    resume.current ??= { rows: visible.rows.length, evidence: visible.evidence.length,
      phrase: remembered.current ? textAnalysisDigest(remembered.current) : null };
    remembered.current = null;
    setPage(firstPage);
    setQuery(null);
    setRead(null);
    setSource(null);
    setRevision(value => value + 1);
  }
  useReportReset(reset);
  useReportExpiry(report?.expires_at, () => {
    reset();
    dialog.cancel();
    if (!preparing) void onRefreshBaseline();
  });

  useEffect(() => {
    if (blocked) return;
    const controller = new AbortController();
    readController.current = controller;
    sourceController.current?.abort();
    exportController.current?.abort();
    setExportStatus('idle');
    setSource(null);
    const changed = snapshotKey !== previousSnapshot.current;
    previousSnapshot.current = snapshotKey;
    if (!requested || !baseline || !snapshotKey) return;
    if (changed && (page.normalization !== null || page.rows.length > 1 || page.evidence.length > 1)) {
      resume.current ??= { rows: page.rows.length, evidence: page.evidence.length, phrase: null };
      setPage(firstPage);
      return;
    }
    const request: RecurringReportRequest = { baseline, limit: pageSize, subjectId: page.subjectId,
      normalization: page.normalization, rowCursor: page.rows.at(-1) ?? null, evidenceCursor: page.evidence.at(-1) ?? null };
    void (async () => {
      if (await expectedAccountRef(account) !== baseline.account_ref) throw new Error('The account changed.');
      if (controller.signal.aborted) return;
      const reuseFirst = revision === 0 && page === firstPage && initialPage && samePublication(initialPage.publication, baseline);
      const result = reuseFirst ? initialPage : await client.report(request, controller.signal);
      if (controller.signal.aborted) return;
      if (result.expires_at && Date.parse(result.expires_at) <= Date.now()) throw new ReportPublicationChanged();
      // Page cursors and numeric subject IDs belong to one publication only.
      const target = resume.current;
      const normalization = result.normalization_sha256;
      if (target && normalization && page.rows.length < target.rows && result.row_page.next_cursor) {
        setPage({ ...firstPage, normalization, rows: [...page.rows, result.row_page.next_cursor] });
        return;
      }
      const keys = phraseKeys(result);
      const { order, shown } = orderFor(keys);
      if (!page.subjectId && normalization) {
        const requestedKey = target?.phrase ? keys[(await Promise.all(keys.map(textAnalysisDigest))).indexOf(await target.phrase)]
          : remembered.current;
        if (controller.signal.aborted) return;
        const samePhrase = requestedKey && shown.includes(requestedKey);
        const chosenKey = samePhrase ? requestedKey : shown.find(Boolean);
        const match = result.row_page.items[keys.indexOf(chosenKey ?? '')];
        if (!samePhrase) {
          // A message can also contain the replacement phrase. Its page and quote belong to the old selection.
          resume.current = null;
          expandedFans.current.clear();
          cancelQuote();
        }
        if (match && (match.subject_id !== result.subject_id || samePhrase && target && target.evidence > 1)) {
          setRead({ key, rowsKey, page, order, report: result });
          setPage({ ...page, subjectId: match.subject_id, normalization });
          return;
        }
      }
      if (target && page.subjectId && page.evidence.length < target.evidence && result.evidence_page.next_cursor) {
        setPage({ ...page, evidence: [...page.evidence, result.evidence_page.next_cursor] });
        return;
      }
      const chosen = result.row_page.items.find(row => row.subject_id === result.subject_id);
      remembered.current = chosen && shown.includes(subjectKey(chosen.literal_key)) ? subjectKey(chosen.literal_key) : null;
      resume.current = null;
      retried.current = false;
      const next = { key, rowsKey, page, order, report: result };
      const expanded: RecurringReport[] = [];
      const reopen = result.evidence_page.items.filter(item => item.additional_messages && expandedFans.current.has(item.speaker_ref));
      if (reopen.length) {
        setRead({ ...next, reopening: true });
        withdraw();
        // An earlier page has its own cursor. Replay only the pages that were open.
        for (const item of reopen) {
          let cursor: string | null = null;
          const depth = expandedFans.current.get(item.speaker_ref) ?? 0;
          for (let i = 0; i < depth; i++) {
            const earlier = await readEarlier(client, result, item, controller.signal, cursor);
            expanded.push(earlier);
            cursor = earlier.evidence_page.next_cursor;
            if (!cursor) break;
          }
        }
      }
      if (!controller.signal.aborted) setRead({ ...next, expanded });
    })().catch(async (error) => {
      if (controller.signal.aborted) return;
      if (error instanceof ReportPublicationChanged && !retried.current) {
        retried.current = true;
        try {
          await onRefreshBaseline();
          // A new baseline starts its own read and aborts this effect.
          if (!controller.signal.aborted) setRevision((value) => value + 1);
          return;
        } catch {
          // A failed refresh uses the same manual recovery as a failed read.
        }
      }
      if (!controller.signal.aborted) setRead({ key, rowsKey, page, order: [], report: null, error: savedReportReadError });
    });
    return () => controller.abort();
  }, [account, baseline, client, initialPage, key, onRefreshBaseline, page, remembered, requested, revision, rowsKey, snapshotKey, version, blocked]);
  useEffect(() => () => { sourceController.current?.abort(); exportController.current?.abort(); }, []);

  function refresh() {
    retried.current = false;
    setPage(firstPage);
    setRevision((value) => value + 1);
    onRefreshBaseline();
  }
  function reveal() {
    if (!report || !read) return;
    const order = phraseKeys(report);
    remembered.current ??= order[0] ?? null;
    setRead({ ...read, order });
  }
  function expand(speaker: string, pages: RecurringReport[]) {
    if (pages.length) expandedFans.current.set(speaker, pages.length);
    else expandedFans.current.delete(speaker);
    setRead(last => last && last.report === report ? { ...last,
      expanded: [...(last.expanded ?? []).filter(page => page.speaker_ref !== speaker), ...pages] } : last);
  }
  function select(row: RecurringRow) {
    if (replacing || readingQuotes || !report?.normalization_sha256) return;
    if (phone) setDetails(true);
    if (report.subject_id === row.subject_id) return;
    expandedFans.current.clear();
    remembered.current = subjectKey(row.literal_key);
    setPage({ ...page, subjectId: row.subject_id, normalization: report.normalization_sha256, evidence: [null] });
  }
  async function openQuote(reference: ReportEvidence, row: RecurringRow, from = report, retried = false) {
    if (replacing) { dialog.defer(reference); return; }
    if (!from?.evidence_page.items.some((item) => item.subject_id === row.subject_id && evidenceKey(item.reference) === evidenceKey(reference))) return;
    sourceController.current?.abort();
    const controller = new AbortController();
    sourceController.current = controller;
    setSource({ reference, source: null, sourceError: null });
    try {
      const resolved = await resolveRecurringQuote(client, from, row, reference, controller.signal);
      if (!controller.signal.aborted) setSource({ reference, source: resolved, sourceError: null });
    } catch (error) {
      if (!controller.signal.aborted) setSource({ reference, source: null, ...quoteFailure(error, retried ? undefined : () => { if (!controller.signal.aborted) void openQuote(reference, row, from, true); }) });
    }
  }
  const shown = filtered(read?.order ?? [], query);
  const selected = !readingQuotes && report?.row_page.items.find(row =>
    row.subject_id === report.subject_id && shown.includes(subjectKey(row.literal_key)));
  const activeSource = selected ? source : null;
  const dialog = useRenewedSource(activeSource && { ...activeSource, sourceLoading: !activeSource.source && !activeSource.sourceError },
    report?.publication.publication_id, renewing || loading || Boolean(readingQuotes || replacing || read?.reopening), matches => {
    if (!report || !selected) return;
    for (const from of [report, ...read?.expanded ?? []]) {
      const item = from.evidence_page.items.find(item => matches(item.reference));
      if (item && item.subject_id === selected.subject_id) { void openQuote(item.reference, selected, from); return; }
    }
  });
  const withdraw = useEffectEvent(dialog.withdraw);
  const cancelQuote = useEffectEvent(dialog.cancel);
  async function exportReport() {
    if (replacing || !baseline || report?.availability !== 'available' || exportController.current) return;
    const controller = new AbortController(); exportController.current = controller; setExportStatus('exporting');
    try {
      await exportSavedJson('recurring-mentions.json', async () => {
        const saved = await exportRecurringReport(client, baseline, report, controller.signal);
        return new Response(JSON.stringify(saved, null, 2), { headers: { 'Content-Type': 'application/json' } });
      }, controller.signal);
      setExportStatus('idle');
    } catch (error) {
      if (!controller.signal.aborted) setExportStatus(error instanceof DOMException && error.name === 'AbortError' ? 'idle' : 'error');
    }
    finally { if (exportController.current === controller) exportController.current = null; }
  }
  const interrupted = useInterrupted();
  const available = report?.availability === 'available';
  const disabled = interrupted || replacing || Boolean(read?.reopening);
  const searchLabel = report && report.row_page.total > pageSize ? 'Search phrases on this page' : 'Search phrases';
  const detail = phone && details;
  return <Box component="section" aria-label="What fans keep saying" data-journey-state="textanalysis.report" data-phrase-detail={detail || undefined}>
    {startup && !renewing && <StartupState message={startup} />}
    <WaitingWords renewing={renewing}>Finding phrases…</WaitingWords>
    <ResultSlot empty={Boolean(renewing || startup)}>
      <Stack spacing={2} sx={{ fontVariantNumeric: 'tabular-nums' }}>
        {exportStatus === 'error' && <Alert severity="warning">The report could not be exported. Try again.</Alert>}
        <Box sx={{ display: 'grid', gridTemplateColumns: phone ? 'minmax(0, 1fr)' : 'min(35%, 360px) minmax(0, 1fr)', columnGap: 5, rowGap: 2, alignItems: 'start' }}>
          <Stack spacing={1.5} sx={{ display: detail ? 'none' : 'flex' }}>
            {!detail && <Stack spacing={1}>
              <Stack direction="row" sx={{ alignItems: 'center' }}>
                <ReportStatus live={live} progress={progress} report={report} />
                {available && report.row_page.total > 10 && <IconButton aria-label={searchLabel}
                  aria-expanded={query !== null} onClick={() => setQuery(query === null ? '' : null)}><SearchRounded /></IconButton>}
                {available && report.row_page.total > 0 && <Tooltip title="Export report"><IconButton aria-label="Export report" disabled={disabled || exportStatus === 'exporting'}
                  onClick={() => void exportReport()}><DownloadOutlined /></IconButton></Tooltip>}
              </Stack>
              {query !== null && <TextField inputRef={search} size="small" placeholder="Search phrases" slotProps={{ htmlInput: { 'aria-label': searchLabel } }} value={query} onChange={event => setQuery(event.target.value)}
                onKeyDown={event => { if (event.key === 'Escape') setQuery(null); }} />}
            </Stack>}
            {loading && !progress && <Typography role="status">Finding phrases…</Typography>}
            {requested && !baseline && !progress && <Typography role="status">
              {unavailable ? 'The saved report is unavailable right now.' : 'Waiting for a saved report for this account.'}
            </Typography>}
            {readError && <Alert severity="warning">{readError}</Alert>}
            {(readError || (!baseline && unavailable)) && <Button variant="outlined" disabled={interrupted} onClick={refresh}>Try again</Button>}
            {report?.availability === 'unavailable' ? <Typography>{savedPhraseGroupingUnavailable}</Typography> :
              !report?.row_page.items.length ? (progress && !progress.complete || available) && <Typography>
                {progress && !progress.complete ? 'A phrase appears here when two or more fans use it.'
                  : report?.coverage?.eligible_messages === 0 && report.coverage.scan_complete ? 'No fan messages to check'
                  : 'We didn’t find a phrase used by two or more fans.'}
              </Typography> :
            <Stack ref={list} spacing={1} sx={{ display: detail ? 'none' : 'flex' }}>
              <Phrases report={report} shown={shown} added={report.row_page.items.length - read!.order.filter(Boolean).length}
                reveal={reveal} phone={phone} searching={Boolean(query?.trim())} disabled={interrupted} select={select} />
              {report.row_page.total > pageSize && <Stack direction="row" sx={{ flexWrap: 'wrap' }}>
                <Button size="small" disabled={disabled || page.rows.length === 1} onClick={() => {
                  expandedFans.current.clear();
                  remembered.current = null;
                  setPage({ ...firstPage, normalization: report.normalization_sha256, rows: page.rows.slice(0, -1) });
                }}>Previous phrases</Button>
                <Button size="small" disabled={disabled || !report.row_page.has_more} onClick={() => {
                  expandedFans.current.clear();
                  remembered.current = null;
                  setPage({ ...firstPage, normalization: report.normalization_sha256, rows: [...page.rows, report.row_page.next_cursor] });
                }}>Next phrases</Button>
              </Stack>}
            </Stack>}
          </Stack>
          {(!phone && Boolean(selected || readingQuotes) || detail) && <Stack spacing={2}>
            {detail && <Stack direction="row" spacing={1} sx={{ alignItems: 'center' }}>
              <IconButton aria-label="Back to phrases" ref={back} onClick={() => setDetails(false)}><ArrowBackRounded /></IconButton>
              {selected && <Typography component="h1" sx={{ fontWeight: 700, fontSize: 26, overflowWrap: 'anywhere' }}>{selected.literal_key}</Typography>}
            </Stack>}
            {report && selected ? <Stack ref={messages} component="section" spacing={2} aria-label={selected.literal_key}>
              <Box>
                {!phone && <Typography component="h2" sx={{ fontSize: 30, fontWeight: 700, overflowWrap: 'anywhere' }}>{selected.literal_key}</Typography>}
                <Typography color="text.secondary">{number.format(selected.supporting_senders)} fans · {number.format(selected.supporting_messages)} messages</Typography>
              </Box>
              <Fans key={report.publication.publication_id} report={report} client={client} disabled={interrupted || Boolean(read?.reopening)}
                expanded={read?.expanded ?? []} onExpand={expand} onOpen={(message, from) => void openQuote(message.reference, selected, from)} />
              {report.evidence_page.total > pageSize && <Stack direction="row" sx={{ flexWrap: 'wrap' }}>
                <Button size="small" disabled={disabled || page.evidence.length === 1} onClick={() => setPage({ ...page, subjectId: selected.subject_id, evidence: page.evidence.slice(0, -1) })}>Previous messages</Button>
                <Button size="small" disabled={disabled || !report.evidence_page.has_more} onClick={() => setPage({ ...page, subjectId: selected.subject_id, evidence: [...page.evidence, report.evidence_page.next_cursor] })}>Next messages</Button>
              </Stack>}
            </Stack> : <Typography role="status">{readError ?? (loading || readingQuotes ? 'Loading messages…' : 'This phrase is no longer available.')}</Typography>}
          </Stack>}
        </Box>
      </Stack>
    </ResultSlot>
    <MessageCard state={{ ...dialog.display,
      sourceError: activeSource?.sourceError ?? null, retrySource: activeSource?.retrySource }}
      actions={{ restoreFocus, closeSource: () => {
        focusMessage.current = source?.reference.message_ref ?? null;
        dialog.cancel();
        sourceController.current?.abort();
        setSource(null);
      } }} />
  </Box>;
}
