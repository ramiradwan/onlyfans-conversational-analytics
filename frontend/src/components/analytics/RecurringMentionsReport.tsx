import { Alert, Box, Button, Stack, Typography } from '@mui/material';
import { useEffect, useRef, useState } from 'react';

import { MentionEvidenceDialog } from './MentionEvidenceDialog';
import { samePublication, type FindingsScope } from '../../analytics/findingsPublication';
import { formatDateLabel, formatMessageTime } from '../../analytics/formatAnalytics';
import { subjectKey } from '../../analytics/literalsContract';
import { evidenceKey, expectedAccountRef, type ReportEvidence, type SourceEvidence } from '../../analytics/questionContract';
import { exportRecurringReport, ReportPublicationChanged, resolveRecurringQuote, savedPhraseGroupingUnavailable, savedReportReadError, type RecurringMentionsClient, type RecurringReport, type RecurringReportRequest, type RecurringRow } from '../../analytics/recurringMentions';
import { useStartupMessage } from '../../hooks/useStartupMessage';
import { quoteFailure } from '../../services/questionApi';
import { exportSavedJson } from '../../services/savedDataExport';
import { useAnalyticsStore } from '../../store/analyticsStore';
import { Panel, SectionHeader } from '../ui';
import { ReservedNotice } from '../ui/ReservedRegion';
import { StartupStatus } from '../ui/StartupStatus';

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
  const startup = useStartupMessage('report');
  const unavailable = useAnalyticsStore(state => state.publicationStatus === 'unavailable');
  const [requested, setRequested] = useState(Boolean(initialPage));
  const [page, setPage] = useState<Page>(firstPage);
  const [revision, setRevision] = useState(0);
  const [read, setRead] = useState<{ key: string; rowsKey: string; report: RecurringReport | null; error?: string } | null>(null);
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
  const rowsKey = JSON.stringify([account, baseline, page.rows, revision]);
  const report = read?.rowsKey === rowsKey ? read.report : null;
  const readingQuotes = report && read?.key !== key;
  const readError = read?.key === key ? read.error : null;
  const loading = requested && Boolean(baseline) && !report && !readError;

  useEffect(() => {
    const controller = new AbortController();
    sourceController.current?.abort();
    exportController.current?.abort();
    setExportStatus('idle');
    setSource(null);
    const changed = snapshotKey !== previousSnapshot.current;
    previousSnapshot.current = snapshotKey;
    if (!requested || !baseline || !snapshotKey) return;
    if (changed && (page.normalization !== null || page.rows.length > 1 || page.evidence.length > 1)) {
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
      if (page.normalization === null && remembered.current !== null) {
        const match = result.row_page.items.find((row) => subjectKey(row.literal_key) === remembered.current);
        if (match && result.normalization_sha256 !== null) {
          setPage({ ...firstPage, subjectId: match.subject_id, normalization: result.normalization_sha256 });
          return;
        }
        remembered.current = null;
      }
      retried.current = false;
      setRead({ key, rowsKey, report: result });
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
      if (!controller.signal.aborted) setRead({ key, rowsKey, report: null, error: savedReportReadError });
    });
    return () => controller.abort();
  }, [account, baseline, client, initialPage, key, onRefreshBaseline, page, remembered, requested, revision, rowsKey, snapshotKey]);
  useEffect(() => () => { sourceController.current?.abort(); exportController.current?.abort(); }, []);

  function refresh() {
    retried.current = false;
    setPage(firstPage);
    setRequested(true);
    setRevision((value) => value + 1);
    onRefreshBaseline();
  }
  function select(row: RecurringRow) {
    if (readingQuotes || !report?.normalization_sha256) return;
    if (report.subject_id === row.subject_id) {
      remembered.current = null;
      setPage({ ...page, subjectId: null, evidence: [null] });
      return;
    }
    remembered.current = subjectKey(row.literal_key);
    setPage({ ...page, subjectId: row.subject_id, normalization: report.normalization_sha256, evidence: [null] });
  }
  async function openQuote(reference: ReportEvidence, row: RecurringRow, retried = false) {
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
  async function exportReport() {
    if (!baseline || report?.availability !== 'available' || exportController.current) return;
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
  return <Panel component="section" aria-label="Saved recurring mentions">
    <SectionHeader title="Saved report" summary="Phrases used by at least two fans. Capitalization can vary." />
    <Box sx={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)' }}>
      {startup && <StartupStatus message={startup} sx={{ gridArea: '1 / 1' }} />}
      <Stack spacing={2} sx={{ gridArea: '1 / 1', visibility: startup ? 'hidden' : undefined, fontVariantNumeric: 'tabular-nums' }}>
        {exportStatus === 'error' && <Alert severity="warning">The report could not be exported. Try again.</Alert>}
        {progressMessage !== undefined && <ReservedNotice id="report-progress-status" label="Report progress" status={progressMessage} notice={null}
          shortStatus="Can’t check progress" />}
        {loading && <Typography role="status">Finding phrases…</Typography>}
        {requested && !baseline && <Typography role="status">
          {unavailable ? 'The saved report is unavailable right now.' : 'Waiting for a saved report for this account.'}
        </Typography>}
        {readError && <Alert severity="warning">{readError}</Alert>}
        <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
          {(!requested || readError || (!baseline && unavailable)) && <Button variant="outlined" onClick={refresh}>
            {requested ? 'Try again' : 'Open saved report'}
          </Button>}
          {report?.availability === 'available' && <Button variant="outlined" disabled={exportStatus === 'exporting'} onClick={() => void exportReport()}>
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
                <Button size="small" aria-label={`${selected === row ? 'Hide' : 'Show'} quotes for ${row.literal_key}`}
                  sx={{ minWidth: '5.75rem' }} aria-disabled={Boolean(readingQuotes)} aria-expanded={selected === row} onClick={() => select(row)}>{selected === row ? 'Hide quotes' : 'Show quotes'}</Button>
              </Stack>)}
              {report.row_page.total > pageSize && <Stack direction="row" spacing={1}>
                <Button size="small" disabled={page.rows.length === 1} onClick={() => {
                  remembered.current = null;
                  setPage({ ...firstPage, normalization: report.normalization_sha256, rows: page.rows.slice(0, -1) });
                }}>Previous phrases</Button>
                <Button size="small" disabled={!report.row_page.has_more} onClick={() => {
                  remembered.current = null;
                  setPage({ ...firstPage, normalization: report.normalization_sha256, rows: [...page.rows, report.row_page.next_cursor] });
                }}>Next phrases</Button>
              </Stack>}
            </>}
          {readingQuotes && <Typography role="status">Opening quotes…</Typography>}
          {selected && <Stack component="section" spacing={1} aria-label={`Quotes for ${selected.literal_key}`}>
            <Typography component="h3" variant="subtitle2" sx={{ overflowWrap: 'anywhere' }}>Quotes for “{selected.literal_key}”</Typography>
            <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
              {report.evidence_page.items.map((item, index) => <Button key={evidenceKey(item.reference)} size="small" variant="outlined"
                onClick={() => void openQuote(item.reference, selected)}>Open quote {(page.evidence.length - 1) * pageSize + index + 1} · {formatMessageTime(item.reference.sent_at)}</Button>)}
            </Stack>
            {report.evidence_page.total > pageSize && <Stack direction="row" spacing={1}>
              <Button size="small" disabled={page.evidence.length === 1} onClick={() => setPage({ ...page, evidence: page.evidence.slice(0, -1) })}>Previous quotes</Button>
              <Button size="small" disabled={!report.evidence_page.has_more} onClick={() => setPage({ ...page, evidence: [...page.evidence, report.evidence_page.next_cursor] })}>Next quotes</Button>
            </Stack>}
          </Stack>}
        </>}
      </Stack>
    </Box>
    <MentionEvidenceDialog state={{ source: activeSource?.source ?? null, sourceLoading: Boolean(activeSource && !activeSource.sourceError && !activeSource.source),
      sourceError: activeSource?.sourceError ?? null, retrySource: activeSource?.retrySource }}
      actions={{ closeSource: () => { sourceController.current?.abort(); setSource(null); } }} />
  </Panel>;
}
