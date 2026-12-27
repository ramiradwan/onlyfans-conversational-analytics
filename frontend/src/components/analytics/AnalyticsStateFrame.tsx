import { Box, LinearProgress, Stack } from '@mui/material';
import { useState, type ReactNode } from 'react';

import type { AnalyticsDateRange, AnalyticsReadState } from '../../analytics';
import { usePageStatus, type PageStatus } from '../../hooks/usePageStatus';
import { useLongGap, useStartupMessage, useStartupState } from '../../hooks/useStartupMessage';
import { isFailure, startupCopy } from '../../services/startupCopy';
import { ReservedNotice } from '../ui/ReservedRegion';
import { AnalyticsSummarySkeleton } from '../ui/Skeletons';
import { WaitingWords } from '../ui/StartupStatus';
import { StartupCard, StateCard } from '../ui/StateCard';
import { VisuallyHidden } from '../ui/VisuallyHidden';

const waiting = (label: string, sentence: string): PageStatus => ({ label, sentence, waiting: true });
const problem = (label: string, sentence: string): PageStatus => ({ label, sentence, waiting: false });

const sentences = (...parts: (string | null)[]) => parts.filter(Boolean).join(' ');

/** The card in place of results that can't be shown, or null. */
function stateCard(state: AnalyticsReadState, startup: string | null, status?: PageStatus, onRetry?: () => void) {
  if (startup && isFailure(startup)) return <StartupCard message={startup} status={status} />;
  // The service answers so only while it has nothing stored for the account.
  if (state.status === 'unavailable') return <StateCard kind="empty" title="No messages to show yet"
    body="Results will appear when the app receives messages." status={status} />;
  if (state.status !== 'error' || state.data) return null;
  return <StateCard title="Analytics couldn’t load" body={state.message} status={status}
    onRetry={state.recovery === 'retry' ? onRetry : undefined} />;
}

export interface SummaryFrameProps {
  state: AnalyticsReadState;
  /** The line for a start of the app that is still running or failed. */
  startup: string | null;
  dateRange: AnalyticsDateRange | null;
  /** These dates have no messages, and that is known. */
  empty: boolean;
  diskFull?: boolean;
  children: ReactNode;
  onRetry?: () => void;
}

/** Cards that stay in place while their values are missing. The header says what goes on. */
export function SummaryFrame({ state, startup, dateRange, empty, diskFull = false, children, onRetry }: SummaryFrameProps) {
  const full = diskFull ? problem('Disk full · free some space', 'Messages can’t be counted until there’s more space.') : undefined;
  const card = stateCard(state, startup, full, onRetry);
  const missing = !card && !empty && !state.data;
  // Said at once: the program counts, or someone has chosen other dates.
  const counting = missing && state.status === 'building' && state.counting;
  const chosen = state.data && state.isRefreshing && state.data.range !== dateRange;
  // Before its first answer, nobody knows whether the program is getting anything ready.
  const answered = useStartupState('analytics') !== 'checking';
  const long = useLongGap(answered && (missing || Boolean(state.data) && state.status === 'building'));
  // A read that only brings the shown dates up to date says nothing, because every new message starts one.
  const repeating = state.data && state.isRefreshing && state.repeating;
  const told = counting || chosen || repeating || long;
  // The end of a wait is spoken once, and only after its words.
  const [spoken, setSpoken] = useState<'waiting' | 'ready' | null>(null);
  const next = missing ? told ? 'waiting' : spoken === 'ready' ? null : spoken
    : spoken === 'waiting' && state.data && !empty ? 'ready' : spoken;
  if (next !== spoken) setSpoken(next);

  usePageStatus(card ? null : full ? full
    : state.status === 'error' ? problem('Couldn’t refresh analytics', sentences(state.message, 'Your last results are shown below.'))
    : !told ? null
    : missing ? waiting(startup ?? startupCopy.analytics.starting, 'A value appears when all its messages are counted.')
    : waiting('Updating your analytics…', 'Your last results are shown below.'));

  return (
    <>
      {card ?? children}
      <VisuallyHidden role="status">{spoken === 'ready' ? 'Your analytics are ready' : null}</VisuallyHidden>
    </>
  );
}

export interface AnalyticsStateFrameProps {
  state: AnalyticsReadState;
  children?: ReactNode;
  onRetry?: () => void;
}

export function AnalyticsStateFrame({ state, children, onRetry }: AnalyticsStateFrameProps) {
  const renewing = state.status === 'renewing';
  const startup = useStartupMessage('analytics', renewing);
  const long = useLongGap(renewing);
  const [shown, setShown] = useState(false);
  if (state.data && !shown) setShown(true);
  const card = stateCard(state, startup, undefined, onRetry);
  if (card) return card;
  // Results that this view has not shown yet are still loading, not renewing.
  if (startup || state.status === 'loading' || (renewing && !shown) || (state.status === 'building' && !state.data)) {
    return <AnalyticsSummarySkeleton message={startup ?? (state.status === 'loading' && state.message || startupCopy.analytics.starting)} />;
  }

  const isBaselineFrame =
    state.status === 'baseline' ||
    ((state.status === 'error' || state.status === 'building') &&
      state.previousStatus === 'baseline');

  // One notice per frame: a refresh or its failure takes the place of the early-estimate warning.
  const notice =
    state.status === 'building'
      ? {
          severity: 'info' as const,
          title: 'Updating your analytics',
          detail: `${state.message} ${
            isBaselineFrame ? 'The results below are early estimates.' : 'Your last results are shown below.'
          }`,
        }
      : state.status === 'error'
        ? {
            severity: 'error' as const,
            title: 'Couldn’t refresh',
            detail: sentences(state.message,
              isBaselineFrame ? 'The early estimates below are still available.' : 'Your last results are shown below.'),
          }
        : isBaselineFrame
          ? {
              severity: 'warning' as const,
              title: 'Early estimates',
              detail: `${state.message} Use them to spot trends, not for exact numbers.`,
            }
          : null;

  return (
    <Stack spacing={2}>
      {/* The notice and the progress bar keep their space, so a refresh or a notice moves no results. */}
      <Box>
        {/* On a narrow screen both sentences have to fit into the one line of the strip. */}
        <WaitingWords renewing={renewing} sx={{ typography: { xs: 'caption', sm: 'body2' }, lineHeight: { xs: '1rem', sm: '1.25rem' } }}>Updating your analytics…</WaitingWords>
        <ReservedNotice id="analytics-notice" label="Analytics" shortStatus={isBaselineFrame ? 'Last estimates' : 'Last results'}
          status={state.isRefreshing ? isBaselineFrame ? 'Your last results are early estimates.' : 'Your last results are shown below.' : null}
          notice={!state.isRefreshing && notice ? { title: notice.title, body: notice.detail, severity: notice.severity } : null} />
      </Box>
      <Box sx={{ height: 4, visibility: state.isRefreshing || long ? 'visible' : 'hidden' }}><LinearProgress aria-label="Refreshing analytics" /></Box>
      <Box aria-busy={state.isRefreshing || renewing} sx={{ position: 'relative' }}>{children}</Box>
    </Stack>
  );
}
