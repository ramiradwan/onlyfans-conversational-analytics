import ArrowForwardIcon from '@mui/icons-material/ArrowForward';
import { Box, Button, LinearProgress, Stack, Typography } from '@mui/material';
import { useEffect, useState } from 'react';
import { Link as RouterLink } from 'react-router-dom';

import type { RecurringMentionsClient } from '../../analytics/recurringMentions';
import { useRecurringAccess, useRecurringReport } from '../../hooks/useRecurringReport';
import { useStartupMessage } from '../../hooks/useStartupMessage';
import { watchModel } from '../../hooks/watchModel';
import { reportModelProgress, type ReportModelProgress } from '../../services/nlpDependenciesApi';
import { reportProgressPresentation } from '../analytics/reportProgressPresentation';
import { Panel } from '../ui';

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
  const startup = useStartupMessage('report');
  const summary = reportProgressPresentation(files, report);
  // Progress needs an enabled or paused enrollment. Without verified progress, a failed read shows its error.
  if (!report.current && report.kind !== 'error') return null;
  const meter = summary.meter.progress;
  const paused = report.current?.mode === 'paused';
  const caption = [paused ? null : summary.liveStatus, meter ? summary.meter.label.replace(/ messages$/u, '') : null,
    summary.footer?.estimated ? summary.footer.title : null].filter(Boolean).join(' · ');
  return <Panel component="section" aria-label="Report preparation" sx={{ mt: 2.5, gap: 1 }}>
    <Stack direction="row" sx={{ alignItems: 'baseline', justifyContent: 'space-between', gap: 1 }}>
      <Typography variant="subtitle2" role="status" aria-live="polite" sx={{ minWidth: 0, overflowWrap: 'anywhere' }}>{startup ?? (paused ? 'Report paused' : report.complete ? 'Full report ready' : report.kind === 'error' ? 'Report progress' : 'Making your full report')}</Typography>
      <Button component={RouterLink} endIcon={<ArrowForwardIcon />} size="small" sx={{ whiteSpace: 'nowrap', flexShrink: 0, minWidth: 136 }} to="/analytics#recurring-report">{report.complete ? 'Open report' : 'View progress'}</Button>
    </Stack>
    {!report.complete && report.current ? <LinearProgress aria-label="Report preparation" variant={meter && meter.total > 0 ? 'determinate' : 'indeterminate'}
      value={meter && meter.total > 0 ? 100 * meter.now / meter.total : undefined}
      sx={{ visibility: startup ? 'hidden' : undefined, height: 8, borderRadius: 999,
        '@media (prefers-reduced-motion: reduce)': { '& .MuiLinearProgress-bar': { animation: 'none', transition: 'none' } } }} /> : <Box aria-hidden sx={{ height: 8 }} />}
    <Box aria-live="polite" sx={{ minHeight: '1.25rem', visibility: startup ? 'hidden' : undefined, typography: 'body2', color: 'text.secondary' }}>
      {report.complete && report.current
        ? new Intl.NumberFormat().format(report.current.discovered) + (report.current.discovered === 1 ? ' message in total' : ' messages in total')
        : report.kind === 'error' ? 'Checking report progress…' : caption}
    </Box>
  </Panel>;
}

export function ReportOverviewRow() {
  const { account, scope, access, client, checkAccess, uncertain } = useRecurringAccess();
  if (uncertain && !access) return null;
  return account && access?.can_process ? <LicensedReportRow key={JSON.stringify([scope, access.profile_sha256])}
    account={account} scope={scope} profile={access.profile_sha256} client={client} checkAccess={checkAccess} /> : null;
}
