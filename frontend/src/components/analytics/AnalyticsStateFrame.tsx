import { Box, LinearProgress, Stack } from '@mui/material';
import { useState, type ReactNode } from 'react';

import type { AnalyticsDateRange, AnalyticsReadState } from '../../analytics';
import { quiet, usePageStatus, type PageStatus } from '../../hooks/usePageStatus';
import { useLongGap, useStartupMessage, useStartupState } from '../../hooks/useStartupMessage';
import { asFailure, startingLine, type Startup } from '../../services/startupCopy';
import { Missing } from '../ui/Missing';
import { ReservedNotice } from '../ui/ReservedRegion';
import { GraphSummarySkeleton } from '../ui/Skeletons';
import { WaitingWords } from '../ui/StartupStatus';
import { StateCard } from '../ui/StateCard';
import { VisuallyHidden } from '../ui/VisuallyHidden';

const waiting = (label: string, sentence: string): PageStatus => ({ label, sentence, waiting: true });
const problem = (label: string, sentence: string): PageStatus => ({ label, sentence, waiting: false });

const lastResults = 'Your last results are shown below.';
const estimateLabel = 'Early estimates';
const estimates = 'The results below are early estimates.';

/** The card in place of results that can't be shown, or null. */
function stateCard(state: AnalyticsReadState, status?: PageStatus) {
  // The service answers so only while it has nothing stored for the account.
  if (state.status === 'unavailable') return <StateCard kind="empty" title="No messages to show yet"
    body="Results will appear when the app receives messages." status={status} />;
  return null;
}

export interface SummaryFrameProps {
  state: AnalyticsReadState;
  /** The line for a start of the app that is still running or failed. */
  startup: Startup | null;
  dateRange: AnalyticsDateRange | null;
  /** These dates have no messages, and that is known. */
  empty: boolean;
  diskFull?: boolean;
  children: ReactNode;
}

/** Cards that stay in place while their values are missing. The header says what goes on. */
export function SummaryFrame({ state, startup, dateRange, empty, diskFull = false, children }: SummaryFrameProps) {
  const full = diskFull ? problem('Disk full · free some space', 'Messages can’t be counted until there’s more space.') : undefined;
  const card = stateCard(state, full);
  const failure = asFailure(startup) ?? (state.status === 'error' && state.failure ? { missing: 'analytics' as const, ...state.failure } : null);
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
    : asFailure(startup) ? quiet
    : state.status === 'error' ? null
    : !told ? null
    : missing ? waiting(typeof startup === 'string' ? startup : startingLine.analytics, 'A value appears when all its messages are counted.')
    : waiting('Updating your analytics…', lastResults));

  return (
    <>
      {card ?? <Missing failure={failure}>{children}</Missing>}
      <VisuallyHidden role="status">{spoken === 'ready' ? 'Your analytics are ready' : null}</VisuallyHidden>
    </>
  );
}

export interface AnalyticsStateFrameProps {
  state: AnalyticsReadState;
  children?: ReactNode;
}

export function AnalyticsStateFrame({ state, children }: AnalyticsStateFrameProps) {
  const renewing = state.status === 'renewing';
  const startup = useStartupMessage('analytics', renewing);
  const long = useLongGap(renewing);
  const [shown, setShown] = useState(false);
  if (state.data && !shown) setShown(true);
  const card = stateCard(state);
  const failure = asFailure(startup) ?? (state.status === 'error' && state.failure ? { missing: 'analytics' as const, ...state.failure } : null);
  if (card) return card;
  if (failure && (!state.data || failure.recovery === 'none')) return <Missing failure={failure}><GraphSummarySkeleton /></Missing>;
  // Results that this view has not shown yet are still loading, not renewing.
  if (startup || state.status === 'loading' || (renewing && !shown) || (state.status === 'building' && !state.data)) {
    return <GraphSummarySkeleton message={typeof startup === 'string' ? startup : state.status === 'loading' && state.message || startingLine.analytics} />;
  }

  const isBaselineFrame =
    state.status === 'baseline' ||
    ((state.status === 'error' || state.status === 'building') &&
      state.previousStatus === 'baseline');

  // A retained estimate still needs a label. Only the sign explains a failed update.
  const notice =
    state.status === 'building'
      ? {
          severity: 'info' as const,
          title: 'Updating your analytics',
          detail: `${state.message} ${
            isBaselineFrame ? estimates : lastResults
          }`,
        }
        : state.status === 'baseline'
          ? {
              severity: 'warning' as const,
              title: estimateLabel,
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
          status={state.isRefreshing ? isBaselineFrame ? 'Your last results are early estimates.' : lastResults
            : state.status === 'error' && isBaselineFrame ? estimateLabel : null}
          notice={!state.isRefreshing && notice ? { title: notice.title, body: notice.detail, severity: notice.severity } : null} />
      </Box>
      <Box sx={{ height: 4, visibility: state.isRefreshing || long ? 'visible' : 'hidden' }}><LinearProgress aria-label="Refreshing analytics" /></Box>
      <Box aria-busy={state.isRefreshing || renewing} sx={{ position: 'relative' }}>{children}</Box>
    </Stack>
  );
}
