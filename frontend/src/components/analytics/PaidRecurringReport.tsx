import { Box, Button, Stack, Typography } from '@mui/material';
import { useEffect, useLayoutEffect, useRef, useState } from 'react';

import { MentionEvidenceDialog } from './MentionEvidenceDialog';
import { RecurringMentionsReport } from './RecurringMentionsReport';
import { RecurringReportProgressCard } from './RecurringReportProgress';
import { reportProgressPresentation } from './reportProgressPresentation';
import type { SourceEvidence } from '../../analytics/questionContract';
import { resolveRecurringQuote, type RecurringMentionsClient } from '../../analytics/recurringMentions';
import { useRecurringReport } from '../../hooks/useRecurringReport';
import { useQuietReturn, useRenewedSource, useReportReset, useResultLayout } from '../../hooks/useStartupMessage';
import type { ReportModelProgress } from '../../services/nlpDependenciesApi';
import { quoteFailure } from '../../services/questionApi';
import { analyticsStoreActions } from '../../store/analyticsStore';
import { StartupState } from '../ui/StateCard';

type Props = { account: string; scope: string; profile: string; files: ReportModelProgress;
  client: RecurringMentionsClient; checkAccess: () => void;
  /** Called once the report has a state to show. */
  onReady?: () => void;
  uncertain?: boolean;
  /** Each change reads progress again at once. */
  wake?: number };
type Quote = { key: string; source: SourceEvidence | null; sourceError: string | null; retrySource?: () => void };

export function PaidRecurringReport({ account, scope, profile, files, client, checkAccess, onReady, uncertain, wake = 0 }: Props) {
  const data = useRecurringReport(account, scope, profile, client, checkAccess);
  const { startup, renewing, baseline, page, visibleKey: currentQuoteKey, current, complete } = data;
  const frame = reportProgressPresentation(files, data, uncertain);
  // The report stays open for its enrollment after Show all or completion, until Back to progress.
  const [held, setHeld] = useState<string | null>(null);
  if (complete && current && held !== current.enrollment_id) setHeld(current.enrollment_id);
  const [quote, setQuote] = useState<Quote | null>(null);
  const pending = useRef<AbortController | null>(null);
  const focus = useRef<HTMLDivElement>(null);
  const restoreFocus = useRef(false);
  useReportReset(() => { pending.current?.abort(); setQuote(null); });
  const showReport = complete || Boolean(renewing && held) || Boolean(current && held === current.enrollment_id);
  const known = Boolean(startup) || data.kind !== undefined;
  useEffect(() => { if (known) onReady?.(); }, [known, onReady]);
  const woken = useRef(wake);
  useEffect(() => { if (wake !== woken.current) { woken.current = wake; data.retry(); } }, [wake]);
  useLayoutEffect(() => {
    pending.current?.abort();
    setQuote(null);
    return () => pending.current?.abort();
  }, [currentQuoteKey, showReport]);
  useEffect(() => {
    if (restoreFocus.current) { focus.current?.focus(); restoreFocus.current = false; }
  }, [showReport]);

  async function openEarlyQuote(id: string, retried = false, message?: string) {
    const row = page?.row_page.items.find(item => item.subject_id === Number(id));
    if (!page || !baseline || !currentQuoteKey || !row) return;
    const prior = page.evidence_page.items.find(item => item.subject_id === Number(id));
    if (data.replacing && prior) { dialog.defer(prior.reference); return; }
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    setQuote({ key: currentQuoteKey, source: null, sourceError: null });
    try {
      const evidence = page.evidence_page.items.some(item => item.subject_id === Number(id)) ? page
        : await client.report({ baseline, normalization: page.normalization_sha256, subjectId: Number(id),
          rowCursor: null, evidenceCursor: null, limit: 20 }, controller.signal);
      if (controller.signal.aborted) return;
      const item = evidence.evidence_page.items.find(candidate => candidate.subject_id === Number(id)
        && (!message || candidate.reference.message_ref === message));
      if (evidence.publication.publication_id !== page.publication.publication_id || !item) throw new Error('The saved quote changed.');
      const source = await resolveRecurringQuote(client, evidence, row, item.reference, controller.signal);
      if (!controller.signal.aborted) setQuote({ key: currentQuoteKey, source, sourceError: null });
    } catch (error) {
      if (!controller.signal.aborted) setQuote({ key: currentQuoteKey, source: null, ...quoteFailure(error, retried ? undefined : () => { if (!controller.signal.aborted) void openEarlyQuote(id, true); }) });
    }
  }
  const visibleQuote = quote?.key === currentQuoteKey ? quote : null;
  const dialog = useRenewedSource(visibleQuote && { ...visibleQuote, sourceLoading: !visibleQuote.source && !visibleQuote.sourceError },
    page?.publication.publication_id, renewing || data.replacing, (matches, { id }) => {
      const item = page?.evidence_page.items.find(entry => matches(entry.reference));
      if (item && !showReport) void openEarlyQuote(String(item.subject_id), false, id);
    });
  const findings = page?.row_page.items.map(row => ({ id: String(row.subject_id), phrase: row.literal_key, supporters: row.supporting_senders })) ?? [];
  const showSaved = useResultLayout(data.kind === undefined ? null : !current && data.kind !== 'invalidated', false);
  const allowBack = useResultLayout(renewing ? null : showReport && !complete, false);
  const saved = <RecurringMentionsReport account={account} baseline={showReport && !page ? null : baseline} client={client}
    onRefreshBaseline={analyticsStoreActions.refreshFindings} initialPage={page}
    progressMessage={data.kind === 'error' ? 'Couldn’t check progress. The app keeps trying.'
      : data.kind === 'denied' ? 'We couldn’t check report progress.' : undefined} />;
  const partialCount = frame.meter.progress || !frame.meter.value ? frame.meter.label : `${frame.meter.value} ${frame.meter.label}`;
  const status = complete ? 'Your full report is ready.' : `${partialCount}. Counts can still change.`;
  const live = useQuietReturn(renewing, status);

  return <Box id="recurring-report" ref={focus} tabIndex={-1} sx={{ width: '100%', maxWidth: 840, mx: 'auto', minWidth: 0, display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)' }}>
    {startup && !showReport && !showSaved && <Box sx={{ gridArea: '1 / 1' }}><StartupState message={startup} /></Box>}
    {showReport ? <Stack spacing={1}>
      <Stack direction="row" sx={{ visibility: startup ? 'hidden' : undefined, alignItems: 'center', justifyContent: 'space-between', gap: 1, minHeight: 64 }}>
        <Typography role="status" aria-live={live}>{renewing ? null : status}</Typography>
        {allowBack && <Button onClick={() => { restoreFocus.current = true; setHeld(null); }}>Back to progress</Button>}
      </Stack>
      {saved}
    </Stack> : <>
      {/* Progress needs an enabled or paused enrollment. */}
      {(data.kind === 'current' || renewing) && <Box sx={{ gridArea: '1 / 1', visibility: startup ? 'hidden' : undefined }}>
        <RecurringReportProgressCard {...frame} renewing={renewing} scope={JSON.stringify([scope, profile, current?.enrollment_id])}
          findings={findings} totalFindings={page?.row_page.total}
          onOpenPhrase={id => { void openEarlyQuote(id); }}
          onShowAll={current && findings.length ? () => { restoreFocus.current = true; setHeld(current.enrollment_id); } : undefined} />
      </Box>}
      {/* Saved reports keep their independent read path while processing is unavailable. */}
      {data.kind === 'invalidated' && <Typography role="status">Updating the report after deletion…</Typography>}
      {showSaved && saved}
    </>}
    <MentionEvidenceDialog state={{ ...dialog.display,
      sourceError: visibleQuote?.sourceError ?? null, retrySource: visibleQuote?.retrySource }}
      actions={{ closeSource: () => { dialog.cancel(); pending.current?.abort(); setQuote(null); } }} />
  </Box>;
}
