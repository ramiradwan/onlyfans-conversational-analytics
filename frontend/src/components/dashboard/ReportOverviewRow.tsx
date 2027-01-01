import ArrowForwardIcon from '@mui/icons-material/ArrowForward';
import { Box, Button, LinearProgress, Stack, Typography } from '@mui/material';
import { useEffect, useState } from 'react';
import { Link as RouterLink } from 'react-router-dom';

import type { RecurringMentionsClient } from '../../analytics/recurringMentions';
import { useRecurringAccess, useRecurringReport } from '../../hooks/useRecurringReport';
import { useQuietReturn, useResultLayout } from '../../hooks/useStartupMessage';
import { watchModel } from '../../hooks/watchModel';
import { reportModelProgress, type ReportModelProgress } from '../../services/nlpDependenciesApi';
import { asFailure, startingLine } from '../../services/startupCopy';
import { reportProgressPresentation } from '../analytics/reportProgressPresentation';
import { Panel } from '../ui';
import { Missing, ReadSign } from '../ui/Missing';
import { ReadShape } from '../ui/ReadShape';
import { ResultSlot } from '../ui/ResultSlot';
import { WaitingWords } from '../ui/StartupStatus';

function LicensedReportRow({ account, scope, profile, client, checkAccess }: {
  account: string; scope: string; profile: string; client: RecurringMentionsClient; checkAccess: () => void;
}) {
  const [files, setFiles] = useState<ReportModelProgress>({ phase: 'checking', operation: null });
  useEffect(() => {
    return watchModel(account,
      value => setFiles(reportModelProgress(value, profile)),
      () => setFiles({ phase: 'unavailable', operation: null }));
  }, [account, profile, scope]);
  const report = useRecurringReport(account, scope, profile, client, checkAccess, false);
  const { startup, renewing } = report;
  const complete = useResultLayout(renewing ? null : report.complete, false);
  const summary = reportProgressPresentation(files, report);
  const meter = summary.total && summary.processed != null ? { total: summary.total, now: summary.processed } : null;
  const paused = report.current?.mode === 'paused';
  const failure = asFailure(startup) ?? summary.failure;
  const stale = report.progressLost ? { missing: 'report' as const, recovery: 'invalid' as const } : null;
  const title = typeof startup === 'string' ? startup : (paused ? 'Report paused' : report.complete ? 'Full report ready' : report.kind === 'error' ? summary.title : 'Making your full report');
  const caption = report.complete && report.current
    ? new Intl.NumberFormat().format(report.current.discovered) + (report.current.discovered === 1 ? ' message in total' : ' messages in total')
    : report.kind === 'error' ? '' : [paused ? null : summary.title,
      meter ? meter.now.toLocaleString() + ' of ' + meter.total.toLocaleString() : paused || !report.current?.scan_complete ? summary.detail : null,
      summary.estimate].filter(Boolean).join(' · ');
  const titleLive = useQuietReturn(renewing, title);
  const captionLive = useQuietReturn(renewing, caption);
  // Progress needs an enabled or paused enrollment. Without verified progress, a failed read shows its error.
  if (!renewing && !report.current && report.kind !== 'error') return null;
  return <Panel component="section" aria-label="Report preparation" sx={{ mt: 2.5, gap: 1 }}>
    <Stack direction="row" sx={{ alignItems: 'baseline', justifyContent: 'space-between', gap: 1 }}>
      <Box sx={{ minWidth: 0, display: 'flex', alignItems: 'center', flex: 1 }}>
        <WaitingWords variant="subtitle2" renewing={renewing}>{startingLine.report}</WaitingWords>
        {failure ? <Missing failure={failure} sx={{ flex: 1 }}><ReadShape kind="text" width="90%" /></Missing> : <Box role="status" aria-live={titleLive}><ResultSlot empty={renewing}>
          <Typography variant="subtitle2" sx={{ minWidth: 0, overflowWrap: 'anywhere' }}>{title}</Typography>
        </ResultSlot></Box>}
        <ReadSign failure={failure ?? stale} retained={Boolean(stale)} />
      </Box>
      <Button component={RouterLink} endIcon={<ArrowForwardIcon />} size="small" sx={{ whiteSpace: 'nowrap', flexShrink: 0, minWidth: 136 }} to="/analytics#recurring-report">{complete ? 'Open report' : 'View progress'}</Button>
    </Stack>
    {!report.complete && report.current ? <LinearProgress aria-label="Report preparation" variant={meter && meter.total > 0 ? 'determinate' : 'indeterminate'}
      value={meter && meter.total > 0 ? 100 * meter.now / meter.total : undefined}
      sx={{ visibility: startup ? 'hidden' : undefined, height: 8, borderRadius: 999,
        '@media (prefers-reduced-motion: reduce)': { '& .MuiLinearProgress-bar': { animation: 'none', transition: 'none' } } }} /> : <Box aria-hidden sx={{ height: 8 }} />}
    <Box>
      <Box aria-live={captionLive}><ResultSlot empty={renewing}>
        <Box sx={{ minHeight: '1.25rem', visibility: startup ? 'hidden' : undefined, typography: 'body2', color: 'text.secondary' }}>{caption}</Box>
      </ResultSlot></Box>
    </Box>
  </Panel>;
}

export function ReportOverviewRow() {
  const { account, scope, access, client, checkAccess, uncertain } = useRecurringAccess();
  if (uncertain && !access) return null;
  return account && access?.can_process ? <LicensedReportRow key={JSON.stringify([scope, access.profile_sha256])}
    account={account} scope={scope} profile={access.profile_sha256} client={client} checkAccess={checkAccess} /> : null;
}
