import ErrorOutlineRoundedIcon from '@mui/icons-material/ErrorOutlineRounded';
import {
  Box,
  Button,
  LinearProgress,
  Paper,
  Stack,
  Typography,
  styled,
} from '@mui/material';
import { useState, type ReactNode } from 'react';

import type { AnalyticsReadState } from '../../analytics';
import { useLongGap, useStartupMessage } from '../../hooks/useStartupMessage';
import { keepsTrying, quitAndOpen, startupCopy } from '../../services/startupCopy';
import { ReservedNotice } from '../ui/ReservedRegion';
import { AnalyticsSummarySkeleton } from '../ui/Skeletons';
import { WaitingWords } from '../ui/StartupStatus';

const StateCard = styled(Paper)(({ theme }) => ({
  alignContent: 'center',
  overflowWrap: 'anywhere',
  alignSelf: 'center',
  display: 'grid',
  gap: theme.spacing(1),
  marginInline: 'auto',
  maxWidth: 640,
  minHeight: theme.spacing(22),
  padding: theme.spacing(3),
  width: '100%',
  ...theme.effects.cardBorder(theme),
}));

const StateIcon = styled(Box)(({ theme }) => ({
  alignItems: 'center',
  backgroundColor: theme.vars.palette.surface.error,
  borderRadius: `${theme.shape.borderRadius}px`,
  color: theme.vars.palette.error.main,
  display: 'flex',
  height: 40,
  justifyContent: 'center',
  marginBottom: theme.spacing(0.5),
  width: 40,
}));

export interface AnalyticsStateFrameProps {
  state: AnalyticsReadState;
  children?: ReactNode;
  onRetry?: () => void;
}

export function AnalyticsStateFrame({ state, children, onRetry }: AnalyticsStateFrameProps) {
  const renewing = state.status === 'renewing';
  const startup = useStartupMessage('analytics', renewing);
  const waiting = useLongGap(renewing);
  const [shown, setShown] = useState(false);
  if (state.data && !shown) setShown(true);
  // Results that this view has not shown yet are still loading, not renewing.
  if ((state.status === 'loading' || (renewing && !shown)) && !startup) {
    return <AnalyticsSummarySkeleton message={state.message ?? startupCopy.analytics.starting} />;
  }

  if (startup || (state.status === 'building' && state.data === null)) {
    const advice = [quitAndOpen, keepsTrying].find(text => startup?.endsWith(text));
    return (
      <StateCard data-visual="analytics-empty-state" role="status" aria-live="polite">
        <Typography component="h2" variant="h6">
          {advice && <ErrorOutlineRoundedIcon color="warning" sx={{ mr: 1, verticalAlign: 'middle' }} />}
          {startup?.replace(' ' + advice, '') ?? startupCopy.analytics.starting}
        </Typography>
        {advice && <Typography>{advice}</Typography>}
      </StateCard>
    );
  }

  if (state.status === 'unavailable') {
    return (
      <StateCard data-visual="analytics-empty-state" role="status">
        <Typography component="h2" variant="h6">
          Analytics are unavailable
        </Typography>
        <Typography sx={{ color: 'text.secondary' }}>{state.message}</Typography>
      </StateCard>
    );
  }

  if (state.status === 'error' && state.data === null) {
    return (
      <StateCard data-visual="analytics-empty-state" role="alert">
        <StateIcon aria-hidden="true">
          <ErrorOutlineRoundedIcon fontSize="small" />
        </StateIcon>
        <Typography component="h2" variant="h6">
          Analytics couldn’t load
        </Typography>
        <Typography variant="body2" sx={{ color: 'text.secondary' }}>
          {state.message}
        </Typography>
        {onRetry && (
          <Button onClick={onRetry} size="small" sx={{ justifySelf: 'start', mt: 1 }} variant="contained">
            Try again
          </Button>
        )}
      </StateCard>
    );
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
            detail: `${state.message} ${
              isBaselineFrame ? 'The early estimates below are still available.' : 'Your last results are shown below.'
            }`,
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
      <Box sx={{ height: 4, visibility: state.isRefreshing || waiting ? 'visible' : 'hidden' }}><LinearProgress aria-label="Refreshing analytics" /></Box>
      <Box aria-busy={state.isRefreshing || renewing} sx={{ position: 'relative' }}>{children}</Box>
    </Stack>
  );
}
