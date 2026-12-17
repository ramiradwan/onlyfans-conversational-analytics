import { Box, LinearProgress, Link, Stack, Typography } from '@mui/material';
import { useEffect, useState } from 'react';
import { Link as RouterLink } from 'react-router-dom';

import type { RecurringMentionsClient } from '../../analytics/recurringMentions';
import { useRecurringAccess, useRecurringReport } from '../../hooks/useRecurringReport';
import { useStartupMessage } from '../../hooks/useStartupMessage';
import { nlpDependenciesApi, reportModelProgress, type ReportModelProgress } from '../../services/nlpDependenciesApi';
import { reportProgressPresentation } from '../analytics/reportProgressPresentation';

function LicensedReportRow({ account, scope, profile, client, checkAccess }: {
  account: string; scope: string; profile: string; client: RecurringMentionsClient; checkAccess: () => void;
}) {
  const [files, setFiles] = useState<ReportModelProgress>({ phase: 'checking', operation: null });
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function readFiles() {
      try {
        const status = await nlpDependenciesApi.get(controller.signal);
        if (controller.signal.aborted) return;
        const next = reportModelProgress(status, profile);
        setFiles(next);
        if (next.phase === 'ready') return;
      } catch {
        if (controller.signal.aborted) return;
        setFiles({ phase: 'unavailable', operation: null });
      }
      timer = setTimeout(() => { void readFiles(); }, 8000);
    }
    void readFiles();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [profile]);
  const report = useRecurringReport(account, scope, profile, client, checkAccess, false);
  const startup = useStartupMessage('report');
  if (startup) return null;
  const summary = reportProgressPresentation(files, report);
  // Progress needs an enabled or paused enrollment. Without verified progress, a failed read shows its error.
  if (!report.current && report.kind !== 'error') return null;
  const meter = summary.meter.progress;
  const caption = [summary.liveStatus, meter ? summary.meter.label.replace(/ messages$/u, '') : null,
    summary.footer?.estimated ? summary.footer.title : null].filter(Boolean).join(' · ');
  return <Stack component="section" aria-label="Report preparation" spacing={0.75} sx={{ gridColumn: '1 / -1', minWidth: 0, pt: 2 }}>
    <Stack direction="row" sx={{ alignItems: 'baseline', justifyContent: 'space-between', gap: 1 }}>
      <Typography variant="subtitle2">{report.complete ? 'Full report ready' : 'Making your full report'}</Typography>
      <Link component={RouterLink} to="/analytics#recurring-report">{report.complete ? 'Open report' : 'View progress'}</Link>
    </Stack>
    <LinearProgress aria-label="Report preparation" variant={meter && meter.total > 0 ? 'determinate' : 'indeterminate'}
      value={meter && meter.total > 0 ? 100 * meter.now / meter.total : undefined}
      sx={{ height: 8, borderRadius: 999, visibility: report.complete ? 'hidden' : 'visible',
        '@media (prefers-reduced-motion: reduce)': { '& .MuiLinearProgress-bar': { animation: 'none', transition: 'none' } } }} />
    <Box title={report.complete ? undefined : caption} sx={{ height: '2lh', typography: 'caption', color: 'text.secondary',
      display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical', overflow: 'hidden' }}>{report.complete ? '' : caption}</Box>
  </Stack>;
}

export function ReportOverviewRow() {
  const { account, scope, access, client, checkAccess } = useRecurringAccess();
  return account && access?.can_process ? <LicensedReportRow key={JSON.stringify([scope, access.profile_sha256])}
    account={account} scope={scope} profile={access.profile_sha256} client={client} checkAccess={checkAccess} /> : null;
}
