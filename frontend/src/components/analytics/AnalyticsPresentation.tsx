import { Box, Stack, Tab, Tabs, Typography, styled } from '@mui/material';
import { useEffect, useEffectEvent, useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react';

import { AnalyticsFilterRow } from './AnalyticsFilterRow';
import { SummaryFrame } from './AnalyticsStateFrame';
import { ChartPanel } from './ChartPanel';
import { ResponseOverview } from './ResponseOverview';
import { SentimentEngagementTrend } from './SentimentEngagementTrend';
import { TopicsTable, topicRegionSize } from './TopicsTable';
import {
  lastMonth,
  noResults,
  rangeDates,
  toneDays,
  type AnalyticsDateRange,
  type AnalyticsReadState,
} from '../../analytics';
import { labels } from '../../analytics/findingsCopy';
import { useInterrupted } from '../../hooks/useInterrupted';
import { useStartupMessage, useStartupState } from '../../hooks/useStartupMessage';
import { componentTokens, layoutTokens, ringRoom } from '../../theme';
import { appear } from '../../theme/presentationMotion';
import { ReservedRegion } from '../ui/ReservedRegion';

const Root = styled(Box)(({ theme }) => ({
  backgroundColor: theme.vars.palette.background.default,
  flex: 1,
  minHeight: 0,
  overflowY: 'auto',
  paddingBottom: theme.spacing(4),
}));

const ControlBar = styled(Box)(({ theme }) => ({
  alignItems: 'stretch',
  borderBottom: `1px solid ${theme.vars.palette.divider}`,
  display: 'flex',
  flexDirection: 'column',
  gap: theme.spacing(1.5),
  [theme.breakpoints.up('md')]: {
    alignItems: 'center',
    flexDirection: 'row',
    justifyContent: 'space-between',
  },
}));

const AnalyticsGrid = styled(Box)(({ theme }) => ({
  display: 'grid',
  gap: theme.spacing(2),
  gridTemplateColumns: 'minmax(0, 1fr)',
  [theme.breakpoints.up('md')]: {
    gridTemplateColumns: 'minmax(0, 2fr) minmax(17rem, 1fr)',
  },
  '& [data-result-slot] > *': appear,
}));

const FullWidth = styled(Box)(({ theme }) => ({
  minWidth: 0,
  [theme.breakpoints.up('md')]: {
    gridColumn: '1 / -1',
  },
}));

const Results = styled(Box)({ containerName: 'analytics-results', containerType: 'inline-size' });

// The topics table fits once the results, less their 10px scrollbar and the panel's padding, hold topicTableMinWidth.
const topicTableFits = `@container analytics-results (min-width: calc(${componentTokens.analytics.topicTableMinWidth} + ${layoutTokens.spacingUnit * 5 + 10}px))`;
// The results hold the topics region and a rem allowance for each layout's other content.
const resultsSize = (topics: string) => ({ xs: `calc(81rem + ${topics})`, sm: `calc(71.5rem + ${topics})`, md: `calc(45.5rem + ${topics})` });
const resultsWithTopicTable = { [topicTableFits]: { blockSize: resultsSize(topicRegionSize.table) } };

export interface AnalyticsPresentationProps {
  state: AnalyticsReadState;
  /** Null until Analytics knows which dates it opens on. */
  dateRange: AnalyticsDateRange | null;
  onDateRangeChange(range: AnalyticsDateRange): void;
  onRetry?: () => void;
  diskFull?: boolean;
  questions?: ReactNode;
  findings?: ReactNode;
  recurringMentions?: ReactNode;
  checkingAccess?: boolean;
  wideRecurringReport?: boolean;
}
export function AnalyticsPresentation({
  state,
  dateRange,
  onDateRangeChange,
  onRetry,
  diskFull,
  questions,
  findings,
  recurringMentions,
  checkingAccess,
  wideRecurringReport = false,
}: AnalyticsPresentationProps) {
  const [tab, setTab] = useState<'summary' | 'questions' | 'findings' | 'recurring'>(() =>
    recurringMentions && ['#unlock', '#recurring-report'].includes(window.location.hash) ? 'recurring' : 'summary');
  const unavailable = useStartupState('analytics') === 'unavailable';
  const tabsId = useId();
  const activeTab = (tab === 'questions' && !questions) || (tab === 'findings' && !findings)
    ? 'summary' : tab;
  // Changing tabs disposes the current view and a new view needs a read.
  const interrupted = useInterrupted();
  const canOpenReport = Boolean(recurringMentions);
  const focused = useRef<HTMLElement | null>(null);
  useLayoutEffect(() => {
    if (focused.current && !focused.current.isConnected && document.activeElement === document.body) {
      document.getElementById(tabsId + '-' + activeTab)?.focus({ preventScroll: true });
      focused.current = null;
    }
  }, [recurringMentions, activeTab, tabsId]);
  const openUnlockCard = useEffectEvent(() => {
    if (!interrupted && canOpenReport && ['#unlock', '#recurring-report'].includes(window.location.hash)) setTab('recurring');
  });
  useEffect(() => {
    openUnlockCard();
    window.addEventListener('hashchange', openUnlockCard);
    return () => window.removeEventListener('hashchange', openUnlockCard);
  }, [canOpenReport]);
  const startup = useStartupMessage('analytics', state.status === 'renewing');
  // While the app opens, nothing from before is shown.
  const shown: AnalyticsReadState = startup ? { status: 'loading', data: null, isRefreshing: false, message: '' } : state;
  const days = toneDays(shown);
  const hasTabs = Boolean(questions || findings || recurringMentions);
  // The other dates and a page that can't say its own need the range that stands in.
  const failed = unavailable || !state.data && (state.status === 'error' || state.status === 'unavailable');
  const range = dateRange ?? (failed || activeTab === 'findings' ? lastMonth : null);
  const { startDate, endDate } = rangeDates(range);
  const none = days.points.length || days.countedFrom !== -Infinity ? null
    : startDate || endDate ? 'No results for these dates.' : 'No results yet.';
  const values = shown.data ?? (none ? noResults : null);
  const showDateFilter = activeTab === 'summary' || activeTab === 'findings';
  const widenReport = activeTab === 'recurring' && wideRecurringReport;

  return (
    <Root data-scroll-container sx={widenReport ? theme => ({
      ...ringRoom,
      // Take back the shell gutters only where the rail and gutters constrain the 840px report.
      '@media (min-width: 912px) and (max-width: 967px)': {
        '--recurring-report-gutter': theme.spacing(3),
        marginInline: 'calc(0px - var(--recurring-report-gutter))',
        paddingInline: 0,
        // The narrowest desktop shell has 848px after the rail. Use the existing
        // themed thumb and reserve 8px for a classic Chromium scrollbar.
        scrollbarColor: 'auto',
        scrollbarWidth: 'auto',
        '&::-webkit-scrollbar': { width: '8px' },
      },
    }) : ringRoom}>
      <Stack
        data-visual="analytics-frame"
        spacing={2.5}
        sx={{ maxWidth: componentTokens.shell.dashboardMaxWidth, mx: 'auto', width: '100%',
          paddingInline: 'var(--recurring-report-gutter, 0px)' }}
      >
        <Typography component="h1" variant="h4">Analytics</Typography>

        <ControlBar>
          {hasTabs ? (
            <Tabs
              value={activeTab}
              onChange={(_, value) => setTab(value)}
              aria-label="Analytics views"
              variant="scrollable"
              scrollButtons="auto"
              sx={{
                minHeight: 44,
                mb: { md: '-1px' },
                '& .MuiTab-root': { minHeight: 44, py: 1 },
              }}
            >
              <Tab disabled={interrupted && activeTab !== 'summary'} value="summary" label="Summary" id={`${tabsId}-summary`} aria-controls={tabsId} />
              {questions && <Tab disabled={interrupted && activeTab !== 'questions'} value="questions" label="Conversation questions" id={`${tabsId}-questions`} aria-controls={tabsId} />}
              {findings && <Tab disabled={interrupted && activeTab !== 'findings'} value="findings" label={labels.tab} id={`${tabsId}-findings`} aria-controls={tabsId} />}
              {(recurringMentions || activeTab === 'recurring') && <Tab aria-hidden={checkingAccess && activeTab !== 'recurring'} disabled={(checkingAccess || interrupted) && activeTab !== 'recurring'} value="recurring" label="Recurring mentions" id={tabsId + '-recurring'} aria-controls={tabsId} />}
            </Tabs>
          ) : (
            <Box />
          )}

          {showDateFilter && (
            <Box inert={unavailable} sx={{ pb: { xs: 1.5, md: 1 }, flexShrink: 0, opacity: unavailable ? 0.5 : 1 }}>
              <AnalyticsFilterRow
                value={range}
                onApply={onDateRangeChange}
              />
            </Box>
          )}
        </ControlBar>

        <Box id={hasTabs ? tabsId : undefined} onFocusCapture={event => { focused.current = event.target; }}
          onBlurCapture={event => { if (event.relatedTarget) focused.current = null; }} role={hasTabs ? 'tabpanel' : undefined}
          aria-labelledby={hasTabs ? `${tabsId}-${activeTab}` : undefined}>
        {activeTab === 'questions' ? (
          questions
        ) : activeTab === 'findings' ? (
          findings
        ) : activeTab === 'recurring' ? (
          recurringMentions || <Typography role="status">Reports aren’t enabled for this account on this computer.</Typography>
        ) : (
          // Holds the results at one size, so values come and go inside it. The panels stack in one column below md.
          <Results><ReservedRegion id="analytics-content" regionRole="scroll" size={resultsSize(topicRegionSize.list)} sx={resultsWithTopicTable}>
          <Box data-region-content>
            <SummaryFrame state={shown} startup={startup} dateRange={dateRange} empty={Boolean(none)} diskFull={diskFull} onRetry={onRetry}>
              <AnalyticsGrid>
                <ChartPanel
                  emphasis="dominant"
                  title="Message tone over time"
                  description="Estimated average tone each day."
                  busy={!values}
                >
                  <SentimentEngagementTrend days={days} none={none} />
                </ChartPanel>
                <ChartPanel
                  title="Your replies"
                  busy={!values}
                >
                  <ResponseOverview metrics={values?.response ?? null} />
                </ChartPanel>
                <FullWidth>
                  <ChartPanel
                    title="Topics"
                    description="An estimate of what conversations are about."
                    busy={!values}
                  >
                    <TopicsTable topics={values?.topics ?? null} />
                  </ChartPanel>
                </FullWidth>
              </AnalyticsGrid>
            </SummaryFrame>
          </Box>
          </ReservedRegion></Results>
        )}
        </Box>
      </Stack>
    </Root>
  );
}
