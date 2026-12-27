import { Alert, Box, Button, Stack, Typography } from '@mui/material';
import { useEffect, useRef, useState } from 'react';

import { MentionEvidenceDialog } from './MentionEvidenceDialog';
import { samePublication, type FindingsScope } from '../../analytics/findingsPublication';
import { formatDateLabel, formatMessageTime } from '../../analytics/formatAnalytics';
import { subjectKey } from '../../analytics/literalsContract';
import { evidenceKey, expectedAccountRef, type ReportEvidence, type SourceEvidence } from '../../analytics/questionContract';
import { exportRecurringReport, ReportPublicationChanged, resolveRecurringQuote, savedPhraseGroupingUnavailable, savedReportReadError, type RecurringMentionsClient, type RecurringReport, type RecurringReportRequest, type RecurringRow } from '../../analytics/recurringMentions';
import { textAnalysisDigest } from '../../analytics/textAnalysisContract';
import { useInterrupted } from '../../hooks/useInterrupted';
import { useRenewedSource, useReportReset, useSavedResults } from '../../hooks/useStartupMessage';
import { quoteFailure } from '../../services/questionApi';
import { exportSavedJson } from '../../services/savedDataExport';
import { useAnalyticsStore } from '../../store/analyticsStore';
import { Panel, SectionHeader } from '../ui';
import { ReservedNotice } from '../ui/ReservedRegion';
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
type SourceState = { reference: ReportEvidence; source: SourceEvidence | null; sourceError: string | null; retrySource?: () => void };
type Props = {
  account: string; baseline: FindingsScope | null; client: RecurringMentionsClient;
  progressMessage?: string | null;
  onRefreshBaseline: () => void | Promise<void>; selection?: { current: string | null }; initialPage?: RecurringReport | null;
};

function Coverage({ report }: { report: RecurringReport }) {
  const c = report.coverage;
  if (!c) return null;
  return <Stack spacing={0.5}>
    <Typography variant="body2">
      {number.format(c.complete_messages)} of {number.format(c.eligible_messages)} received messages fully read
      {c.partial_messages > 0 && ` · ${number.format(c.partial_messages)} partly read`}.
    </Typography>
    {c.pending_messages + c.failed_messages + c.uncertain_messages + c.unsupported_messages > 0 &&
      <Typography variant="body2" color="text.secondary">
        Pending {number.format(c.pending_messages)} · Failed {number.format(c.failed_messages)} ·
        {' '}Uncertain {number.format(c.uncertain_messages)} · Unsupported {number.format(c.unsupported_messages)}
      </Typography>}
    {(!c.scan_complete || c.unrepresentable_occurrences > 0) && <Typography variant="body2" color="text.secondary">
      {!c.scan_complete && 'Only part of your message history has been read. '}
      {c.unrepresentable_occurrences > 0 && `${number.format(c.unrepresentable_occurrences)} mentions could not be grouped.`}
    </Typography>}
  </Stack>;
}

/** Entry is keyed by the authenticated desktop session. The snapshot key also excludes stale report or source reads. */
export function RecurringMentionsReport({ account, baseline, client, onRefreshBaseline, selection, initialPage, progressMessage }: Props) {
  const unavailable = useAnalyticsStore(state => state.publicationStatus === 'unavailable');
  const [requested, setRequested] = useState(Boolean(initialPage));
  const [page, setPage] = useState<Page>(firstPage);
  const [revision, setRevision] = useState(0);
  const [read, setRead] = useState<{ key: string; rowsKey: string; page: Page; report: RecurringReport | null; error?: string } | null>(null);
  const [source, setSource] = useState<SourceState | null>(null);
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
  const prior = read?.rowsKey === rowsKey ? read.report : null;
  const replacing = prior && baseline && !samePublication(prior.publication, baseline);
  const visible = replacing ? read!.page : page;
  const report = read?.page.rows === visible.rows ? prior : null;
  const readingQuotes = !replacing && report && read?.key !== key;
  const readError = read?.key === key ? read.error : null;
  const loading = requested && Boolean(baseline) && !report && !readError;
  const { startup, renewing, blocked, version } = useSavedResults('report', Boolean(report), requested && !report && !readError && !unavailable);
  const readController = useRef<AbortController | null>(null);
  const resume = useRef<{ rows: number; evidence: number; phrase: Promise<string> | null } | null>(null);
  useReportReset(() => {
    readController.current?.abort();
    sourceController.current?.abort();
    exportController.current?.abort();
    resume.current ??= { rows: visible.rows.length, evidence: visible.evidence.length,
      phrase: remembered.current ? textAnalysisDigest(remembered.current) : null };
    remembered.current = null;
    setPage(firstPage);
    setRead(null);
    setSource(null);
    setRevision(value => value + 1);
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
      // Page cursors and numeric subject IDs belong to one publication only.
      const target = resume.current;
      const normalization = result.normalization_sha256;
      if (target && normalization && page.rows.length < target.rows && result.row_page.next_cursor) {
        setPage({ ...firstPage, normalization, rows: [...page.rows, result.row_page.next_cursor] });
        return;
      }
      if (!page.subjectId && normalization && (target?.phrase || remembered.current && (target || page.normalization === null))) {
        const keys = result.row_page.items.map(row => subjectKey(row.literal_key));
        const index = target?.phrase ? (await Promise.all(keys.map(textAnalysisDigest))).indexOf(await target.phrase)
          : keys.indexOf(remembered.current!);
        if (controller.signal.aborted) return;
        const match = result.row_page.items[index];
        remembered.current = keys[index] ?? null;
        if (match) {
          setPage({ ...page, subjectId: match.subject_id, normalization });
          return;
        }
      }
      if (target && page.subjectId && page.evidence.length < target.evidence && result.evidence_page.next_cursor) {
        setPage({ ...page, evidence: [...page.evidence, result.evidence_page.next_cursor] });
        return;
      }
      resume.current = null;
      retried.current = false;
      setRead({ key, rowsKey, page, report: result });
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
      if (!controller.signal.aborted) setRead({ key, rowsKey, page, report: null, error: savedReportReadError });
    });
    return () => controller.abort();
  }, [account, baseline, client, initialPage, key, onRefreshBaseline, page, remembered, requested, revision, rowsKey, snapshotKey, version, blocked]);
  useEffect(() => () => { sourceController.current?.abort(); exportController.current?.abort(); }, []);

  function refresh() {
    retried.current = false;
    setPage(firstPage);
    setRequested(true);
    setRevision((value) => value + 1);
    onRefreshBaseline();
  }
  function select(row: RecurringRow) {
    if (replacing || readingQuotes || !report?.normalization_sha256) return;
    if (report.subject_id === row.subject_id) {
      remembered.current = null;
      setPage({ ...page, subjectId: null, evidence: [null] });
      return;
    }
    remembered.current = subjectKey(row.literal_key);
    setPage({ ...page, subjectId: row.subject_id, normalization: report.normalization_sha256, evidence: [null] });
  }
  async function openQuote(reference: ReportEvidence, row: RecurringRow, retried = false) {
    if (replacing) { dialog.defer(reference); return; }
    if (!report?.evidence_page.items.some((item) => item.subject_id === row.subject_id && evidenceKey(item.reference) === evidenceKey(reference))) return;
    sourceController.current?.abort();
    const controller = new AbortController();
    sourceController.current = controller;
    setSource({ reference, source: null, sourceError: null });
    try {
      const resolved = await resolveRecurringQuote(client, report, row, reference, controller.signal);
      if (!controller.signal.aborted) setSource({ reference, source: resolved, sourceError: null });
    } catch (error) {
      if (!controller.signal.aborted) setSource({ reference, source: null, ...quoteFailure(error, retried ? undefined : () => { if (!controller.signal.aborted) void openQuote(reference, row, true); }) });
    }
  }
  const selected = !readingQuotes && report?.row_page.items.find((row) => row.subject_id === report.subject_id);
  const activeSource = report && source && report.evidence_page.items.some((item) => evidenceKey(item.reference) === evidenceKey(source.reference)) ? source : null;
  const dialog = useRenewedSource(activeSource && { ...activeSource, sourceLoading: !activeSource.source && !activeSource.sourceError },
    report?.publication.publication_id, renewing || loading || Boolean(readingQuotes || replacing), matches => {
    const item = report?.evidence_page.items.find(item => matches(item.reference));
    if (item && selected && item.subject_id === selected.subject_id) void openQuote(item.reference, selected);
  });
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
  return <Panel component="section" aria-label="Saved recurring mentions">
    <SectionHeader title="Saved report" />
    <Box sx={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)' }}>
      {startup && <Box sx={{ gridArea: '1 / 1' }}><StartupState message={startup} /></Box>}
      <Box sx={{ gridArea: '1 / 1', visibility: startup ? 'hidden' : undefined }}>
      <WaitingWords renewing={renewing}>Finding phrases…</WaitingWords>
      <ResultSlot empty={renewing}><Stack spacing={2} sx={{ fontVariantNumeric: 'tabular-nums' }}>
        {exportStatus === 'error' && <Alert severity="warning">The report could not be exported. Try again.</Alert>}
        {progressMessage !== undefined && <ReservedNotice id="report-progress-status" label="Report progress" status={progressMessage} notice={null}
          shortStatus="Can’t check progress" />}
        {loading && <Typography role="status">Finding phrases…</Typography>}
        {requested && !baseline && <Typography role="status">
          {unavailable ? 'The saved report is unavailable right now.' : 'Waiting for a saved report for this account.'}
        </Typography>}
        {readError && <Alert severity="warning">{readError}</Alert>}
        <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
          {(!requested || readError || (!baseline && unavailable)) && <Button variant="outlined" disabled={interrupted} onClick={refresh}>
            {requested ? 'Try again' : 'Open saved report'}
          </Button>}
          {report?.availability === 'available' && <Button variant="outlined" aria-disabled={Boolean(replacing)} disabled={interrupted || exportStatus === 'exporting'} onClick={() => void exportReport()}>
            {exportStatus === 'exporting' ? 'Preparing export…' : 'Export saved report'}
          </Button>}
        </Stack>
        {report && <>
          <Typography variant="body2">Report period · {formatDateLabel(report.requested_window.start!)} – {formatDateLabel(report.requested_window.end!)}</Typography>
          <Coverage report={report} />
          {report.availability === 'unavailable' ? <Typography>{savedPhraseGroupingUnavailable}</Typography> :
            report.row_page.total === 0 ? <Typography>No recurring phrases found in the messages read.</Typography> : <>
              {report.row_page.items.map((row) => <Stack key={row.subject_id} spacing={0.5} sx={{ alignItems: 'flex-start' }}>
                <Typography component="h3" variant="subtitle1" sx={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{row.literal_key}</Typography>
                <Typography variant="body2">{number.format(row.supporting_senders)} fans · {number.format(row.supporting_messages)} messages</Typography>
                <Button size="small" data-result-key={subjectKey(row.literal_key)} aria-label={`${selected === row ? 'Hide' : 'Show'} quotes for ${row.literal_key}`}
                  sx={{ minWidth: '5.75rem' }} disabled={interrupted} aria-disabled={Boolean(readingQuotes || replacing)} aria-expanded={selected === row} onClick={() => select(row)}>{selected === row ? 'Hide quotes' : 'Show quotes'}</Button>
              </Stack>)}
              {report.row_page.total > pageSize && <Stack direction="row" spacing={1}>
                <Button size="small" disabled={interrupted || Boolean(replacing) || page.rows.length === 1} onClick={() => {
                  remembered.current = null;
                  setPage({ ...firstPage, normalization: report.normalization_sha256, rows: page.rows.slice(0, -1) });
                }}>Previous phrases</Button>
                <Button size="small" disabled={interrupted || Boolean(replacing) || !report.row_page.has_more} onClick={() => {
                  remembered.current = null;
                  setPage({ ...firstPage, normalization: report.normalization_sha256, rows: [...page.rows, report.row_page.next_cursor] });
                }}>Next phrases</Button>
              </Stack>}
            </>}
          {readingQuotes && <Typography role="status">Opening quotes…</Typography>}
          {selected && <Stack component="section" spacing={1} aria-label={`Quotes for ${selected.literal_key}`}>
            <Typography component="h3" variant="subtitle2" sx={{ overflowWrap: 'anywhere' }}>Quotes for “{selected.literal_key}”</Typography>
            <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
              {report.evidence_page.items.map((item, index) => <Button key={evidenceKey(item.reference)} size="small" variant="outlined" disabled={interrupted}
                data-result-key={JSON.stringify([item.reference.conversation_ref, item.reference.message_ref, item.reference.span])} onClick={() => void openQuote(item.reference, selected)}>Open quote {(visible.evidence.length - 1) * pageSize + index + 1} · {formatMessageTime(item.reference.sent_at)}</Button>)}
            </Stack>
            {report.evidence_page.total > pageSize && <Stack direction="row" spacing={1}>
              <Button size="small" disabled={interrupted || Boolean(replacing) || page.evidence.length === 1} onClick={() => setPage({ ...page, evidence: page.evidence.slice(0, -1) })}>Previous quotes</Button>
              <Button size="small" disabled={interrupted || Boolean(replacing) || !report.evidence_page.has_more} onClick={() => setPage({ ...page, evidence: [...page.evidence, report.evidence_page.next_cursor] })}>Next quotes</Button>
            </Stack>}
          </Stack>}
        </>}
      </Stack></ResultSlot></Box>
    </Box>
    <MentionEvidenceDialog state={{ ...dialog.display,
      sourceError: activeSource?.sourceError ?? null, retrySource: activeSource?.retrySource }}
      actions={{ closeSource: () => { dialog.cancel(); sourceController.current?.abort(); setSource(null); } }} />
  </Panel>;
}
