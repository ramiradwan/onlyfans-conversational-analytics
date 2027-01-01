import { useEffect, useRef } from 'react';

import { RecurringMentionsReport } from './RecurringMentionsReport';
import { reportProgressPresentation } from './reportProgressPresentation';
import type { RecurringMentionsClient } from '../../analytics/recurringMentions';
import { useRecurringReport } from '../../hooks/useRecurringReport';
import type { ReportModelProgress } from '../../services/nlpDependenciesApi';
import { analyticsStoreActions } from '../../store/analyticsStore';
import { StartupStatus } from '../ui/StartupStatus';

type Props = { account: string; scope: string; profile: string; files: ReportModelProgress;
  client: RecurringMentionsClient; checkAccess: () => void;
  /** Called once the report has a state to show. */
  onReady?: () => void;
  uncertain?: boolean;
  /** Each change reads progress again at once. */
  wake?: number };

export function PaidRecurringReport({ account, scope, profile, files, client, checkAccess, onReady, uncertain, wake = 0 }: Props) {
  const data = useRecurringReport(account, scope, profile, client, checkAccess);

  const { startup, renewing, baseline, page, current, kind } = data;
  const known = Boolean(startup) || kind !== undefined;
  useEffect(() => { if (known) onReady?.(); }, [known, onReady]);
  const woken = useRef(wake);
  useEffect(() => { if (wake !== woken.current) { woken.current = wake; data.retry(); } }, [wake]);
  if (kind === 'invalidated') return <StartupStatus message="Updating the report after deletion…" />;
  if (!known && !renewing) return null;
  const progress = current || kind === 'error' || kind === 'denied'
    ? reportProgressPresentation(files, data, uncertain) : undefined;
  return <RecurringMentionsReport account={account} client={client} baseline={baseline}
    onRefreshBaseline={analyticsStoreActions.refreshFindings} initialPage={page} progress={progress} progressLost={data.progressLost || uncertain}
    preparing={Boolean(current)} replacing={data.replacing} renewing={renewing} />;
}
