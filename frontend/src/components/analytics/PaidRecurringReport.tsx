import { Alert, Box, Button, Stack, Typography } from '@mui/material';
import { useEffect, useRef, useState } from 'react';

import { MentionEvidenceDialog } from './MentionEvidenceDialog';
import { RecurringMentionsReport } from './RecurringMentionsReport';
import { RecurringReportProgressCard } from './RecurringReportProgress';
import { reportProgressPresentation } from './reportProgressPresentation';
import type { SourceEvidence } from '../../analytics/questionContract';
import { resolveRecurringQuote, type RecurringMentionsClient } from '../../analytics/recurringMentions';
import { useRecurringReport } from '../../hooks/useRecurringReport';
import type { ReportModelProgress } from '../../services/nlpDependenciesApi';
import { analyticsStoreActions } from '../../store/analyticsStore';

type Props = { account: string; scope: string; profile: string; files: ReportModelProgress;
  client: RecurringMentionsClient; checkAccess: () => void };
type Quote = { key: string; source: SourceEvidence | null; error: boolean };

export function PaidRecurringReport({ account, scope, profile, files, client, checkAccess }: Props) {
  const data = useRecurringReport(account, scope, profile, client, checkAccess);
  const { baseline, page, pageKey, current, complete } = data;
  const frame = reportProgressPresentation(files, data);
  const [partial, setPartial] = useState<string | null>(null);
  const [quote, setQuote] = useState<Quote | null>(null);
  const pending = useRef<AbortController | null>(null);
  const focus = useRef<HTMLDivElement>(null);
  const restoreFocus = useRef(false);
  const currentQuoteKey = page && pageKey ? JSON.stringify([pageKey, page.snapshot_sha256]) : null;
  const showReport = complete || Boolean(current && partial === current.enrollment_id);
  useEffect(() => {
    pending.current?.abort();
    setQuote(null);
    return () => pending.current?.abort();
  }, [currentQuoteKey, showReport]);
  useEffect(() => {
    if (restoreFocus.current) { focus.current?.focus(); restoreFocus.current = false; }
  }, [showReport]);

  async function openEarlyQuote(id: string) {
    const row = page?.row_page.items.find(item => item.phrase_id === id);
    if (!page || !baseline || !currentQuoteKey || !row) return;
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    setQuote({ key: currentQuoteKey, source: null, error: false });
    try {
      const evidence = await client.report({ baseline, normalization: page.normalization_sha256, phraseId: id,
        rowOffset: 0, evidenceOffset: 0, limit: 20 }, controller.signal);
      const item = evidence.evidence_page.items.find(candidate => candidate.phrase_id === id);
      if (evidence.snapshot_sha256 !== page.snapshot_sha256 || !item) throw new Error('The saved quote changed.');
      const source = await resolveRecurringQuote(client, evidence, row, item.reference, controller.signal);
      if (!controller.signal.aborted) setQuote({ key: currentQuoteKey, source, error: false });
    } catch {
      if (!controller.signal.aborted) setQuote({ key: currentQuoteKey, source: null, error: true });
    }
  }
  const visibleQuote = quote?.key === currentQuoteKey ? quote : null;
  const findings = page?.row_page.items.map(row => ({ id: row.phrase_id, phrase: row.literal_key, supporters: row.supporting_senders })) ?? [];
  const saved = <RecurringMentionsReport account={account} baseline={showReport && !page ? null : baseline} client={client}
    onRefreshBaseline={analyticsStoreActions.refresh} initialPage={page} />;
  const partialCount = frame.meter.progress || !frame.meter.value ? frame.meter.label : `${frame.meter.value} ${frame.meter.label}`;

  return <Box id="recurring-report" ref={focus} tabIndex={-1} sx={{ width: '100%', maxWidth: 840, mx: 'auto', minWidth: 0 }}>
    {showReport ? <Stack spacing={1}>
      <Stack direction="row" sx={{ alignItems: 'center', justifyContent: 'space-between', gap: 1, minHeight: 64 }}>
        <Typography role="status">{complete ? 'Your full report is ready.' : `${partialCount}. Counts can still change.`}</Typography>
        {!complete && <Button onClick={() => { restoreFocus.current = true; setPartial(null); }}>Back to progress</Button>}
      </Stack>
      {saved}
    </Stack> : <>
      {/* Progress needs an enabled or paused enrollment. */}
      {data.kind !== undefined && data.kind !== 'inactive' && <RecurringReportProgressCard {...frame} scope={JSON.stringify([scope, profile, current?.enrollment_id])}
        findings={findings} totalFindings={page?.row_page.total}
        onOpenPhrase={id => { void openEarlyQuote(id); }}
        onShowAll={current && findings.length ? () => { restoreFocus.current = true; setPartial(current.enrollment_id); } : undefined}
        recovery={data.kind === 'error' ? { label: 'Check again', run: data.retry } : undefined} />}
      {/* Saved reports keep their independent read path while processing is unavailable. */}
      {!current && data.kind !== undefined && saved}
    </>}
    {data.kind === 'denied' && <Alert severity="info">Check module access to continue.</Alert>}
    <MentionEvidenceDialog state={{ source: visibleQuote?.source ?? null, sourceLoading: Boolean(visibleQuote && !visibleQuote.source && !visibleQuote.error),
      sourceError: visibleQuote?.error ? 'This saved quote could not be verified. Check the report for updates.' : null }}
      actions={{ closeSource: () => { pending.current?.abort(); setQuote(null); } }} />
  </Box>;
}
