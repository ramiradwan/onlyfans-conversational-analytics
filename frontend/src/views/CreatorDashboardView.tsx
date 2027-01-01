import {
  Box,
  Button,
  Popover,
  Stack,
  Typography,
} from '@mui/material';
import { useEffect, useId, useRef, useState, useSyncExternalStore, type ReactNode } from 'react';

import { protocolRecovery, recoveryClass } from '../../shared-setup/recovery.js';
import { BrowserExtensionControls } from '../components/BrowserExtensionControls';
import { CommercialActivationControls } from '../components/CommercialActivationControls';
import { DashboardOverview, type OverviewProgress } from '../components/dashboard/DashboardOverview';
import { OpenInbox, RecentConversations } from '../components/dashboard/RecentConversations';
import { ReportOverviewRow } from '../components/dashboard/ReportOverviewRow';
import { MessageHistoryControls } from '../components/MessageHistoryControls';
import { DashboardConnection, OnboardingEmptyActivity } from '../components/OnboardingEmptyActivity';
import { SetupPrompt } from '../components/SetupPrompt';
import { Missing, RestartAdvice, RestartExplained, useReadLight } from '../components/ui/Missing';
import { OnboardingAction, OnboardingCard, OnboardingSpot, OnboardingStatus } from '../components/ui/OnboardingCard';
import { ReadShape } from '../components/ui/ReadShape';
import { RecentConversationsSkeleton } from '../components/ui/Skeletons';
import { StartupStatus } from '../components/ui/StartupStatus';
import { useInterrupted } from '../hooks/useInterrupted';
import { quiet, usePageStatus } from '../hooks/usePageStatus';
import { usePermissions } from '../hooks/usePermissions';
import { useStartupMessage } from '../hooks/useStartupMessage';
import type { AnalyticsMetric, HistoricalCoverage } from '../protocol';
import { browserControlApi, type BrowserControlApi } from '../services/browserControlApi';
import {
  capabilityLicenseApi,
  type CapabilityLicenseApi,
} from '../services/capabilityLicenseApi';
import { desktopOnboardingApi, selectAnalysisReadiness, selectCollectionContinuation, selectFullPresentationIntent, type DesktopOnboardingApi } from '../services/desktopOnboarding';
import type { HistorySettingsApi } from '../services/historySettingsApi';
import { asFailure, type Failure } from '../services/startupCopy';
import { InboxCommandRefused } from '../services/startupReadiness';
import {
  bridgeTransportStore,
  type BridgeTransportState,
  type BridgeTransportStore,
} from '../store/transportStore';
import { ringRoom } from '../theme';
import { componentTokens } from '../theme/generated/tokens';
import { surfaceArrival } from '../theme/presentationMotion';
import {
  collectionOn,
  coverageProgressLabel,
  coverageProgressPercent,
  formatAdditiveMetric,
  humanizeCoverageReason,
  isConfigurationAligned,
  isCounted,
  isFullyCurrent,
  summarizeMetricEvidence,
  type DataReadiness,
  type MetricEvidence,
} from '../utils/dataReadiness';
import {
  catchingUp,
  extensionConnection,
  inboxFailure,
  protocolErrorText,
  setupIncomplete,
  SOFTWARE_UPDATE_REQUIRED_TEXT,
  type StatusMessage,
} from '../utils/statusCopy';

const NUMBER_FORMAT = new Intl.NumberFormat('en-US');
const LOCAL_TIME_FORMAT = new Intl.DateTimeFormat(undefined, { timeStyle: 'short' });
const LOCAL_DATE_FORMAT = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium' });
const DETAILS_BUTTON_SX = {
  justifyContent: 'flex-start',
  minWidth: 0,
  px: 0,
} as const;
/** Lets a text of two lines stand in the row of a button without making it higher, also with large text. */
const TWO_LINES_IN_ROW = '-7px';

type CreatorDashboardState = Omit<
  Pick<
    BridgeTransportState,
    | 'agent'
    | 'analytics'
    | 'connection'
    | 'conversations'
    | 'coverage'
    | 'messagesVerified'
    | 'projection'
    | 'protocolError'
    | 'readModelState'
    | 'removals'
    | 'system'
    | 'viewRevision'
  >,
  'agent' | 'protocolError' | 'system'
> & {
  creatorAccountId?: string | null;
  catchupFreshness?: BridgeTransportState['catchupFreshness'];
  session?: { connection_id: string } | null;
  agent: Pick<
    NonNullable<BridgeTransportState['agent']>,
    | 'applied_config_revision'
    | 'applied_history_settings_revision'
    | 'degraded_reason'
    | 'required_config_revision'
    | 'required_history_settings_revision'
    | 'status'
  > | null;
  protocolError: Pick<NonNullable<BridgeTransportState['protocolError']>, 'code' | 'fatal'> | null;
  system: Pick<NonNullable<BridgeTransportState['system']>, 'readiness' | 'processing_mode' | 'detail'> | null;
};

interface CreatorDashboardStore {
  getState(): Readonly<CreatorDashboardState>;
  subscribe(listener: () => void): () => void;
}

interface CreatorDashboardViewProps {
  store?: CreatorDashboardStore;
  activationApi?: CapabilityLicenseApi;
  onboardingApi?: DesktopOnboardingApi;
  browserApi?: BrowserControlApi;
  historyApi?: HistorySettingsApi;
  historyStore?: BridgeTransportStore;
}

type DashboardIssue = StatusMessage & { updatesStopped?: boolean };

function getIssue(
  state: ReturnType<CreatorDashboardStore['getState']>,
  hasDisplayedNumbers: boolean,
  softwareUpdateRequired: boolean,
): DashboardIssue | null {
  const protocolError = state.protocolError;
  if (softwareUpdateRequired && !protocolError?.fatal) return {
    title: SOFTWARE_UPDATE_REQUIRED_TEXT, detail: '', severity: 'warning',
  };
  if (protocolError && recoveryClass(protocolRecovery, protocolError.code) === 'version_incompatible') return {
    title: protocolErrorText(protocolError), detail: '', severity: 'error', updatesStopped: protocolError.fatal,
  };
  if (protocolError?.fatal) return { detail: '', severity: 'error', title: protocolErrorText(protocolError), updatesStopped: true };
  if (protocolError || inboxFailure('dashboard', state)) return null;
  if (state.readModelState === 'resyncing') {
    return {
      detail: '',
      severity: 'info',
      title: 'Refreshing your numbers',
    };
  }
  if (state.readModelState === 'degraded') return null;
  if (state.viewRevision === null) return null;
  if (state.projection.status === 'pending' && !hasDisplayedNumbers) {
    return {
      detail: '',
      severity: 'info',
      title: 'Waiting for numbers',
    };
  }
  if (setupIncomplete(state.coverage)) return null;
  if (state.coverage.phase === 'blocked') {
    return {
      detail: humanizeCoverageReason(state.coverage.reason, ''),
      severity: 'warning',
      title: 'History incomplete',
    };
  }
  return null;
}

function formatLocal(date: string | null, format: Intl.DateTimeFormat): string | null {
  if (date === null) return null;
  const timestamp = Date.parse(date);
  return Number.isFinite(timestamp) ? format.format(timestamp) : null;
}

function historyProgress(coverage: HistoricalCoverage): OverviewProgress | null {
  // The app header already reports individual chats catching up after the initial read.
  if (coverage.phase !== 'discovering' && coverage.phase !== 'backfilling') return null;
  return { label: coverageProgressLabel(coverage), percent: coverageProgressPercent(coverage) };
}

function directionSplit(
  inbound: AnalyticsMetric | null | undefined,
  outbound: AnalyticsMetric | null | undefined,
  readiness: DataReadiness,
): { received: number; sent: number; sample: { count: number; asOf: string } | null } | null {
  if (!isCounted(inbound, readiness.projection) || !isCounted(outbound, readiness.projection)) return null;
  const count = inbound.value + outbound.value;
  const sameSample = Number.isSafeInteger(count) && count === inbound.sample_size && count === outbound.sample_size
    && inbound.as_of === outbound.as_of && inbound.basis === outbound.basis
    && inbound.observed_range.start === outbound.observed_range.start
    && inbound.observed_range.end === outbound.observed_range.end
    && inbound.complete_range?.start === outbound.complete_range?.start
    && inbound.complete_range?.end === outbound.complete_range?.end;
  return { received: inbound.value, sent: outbound.value, sample: sameSample ? { count, asOf: inbound.as_of } : null };
}

function NumbersBasis({
  evidence,
  messagesCounted,
  notice,
  sample,
  updatesStopped,
}: {
  /** Without evidence there are no numbers to explain. Their lines keep their place, and the notice stands there. */
  evidence: MetricEvidence | null;
  messagesCounted: number | null;
  notice: ReactNode;
  sample: NonNullable<ReturnType<typeof directionSplit>>['sample'];
  updatesStopped: boolean;
}) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const open = evidence !== null && anchor !== null;
  const detailsId = useId();
  const titleId = useId();
  const updated = updatesStopped ? formatLocal(sample?.asOf ?? null, LOCAL_TIME_FORMAT) : null;
  const start = formatLocal(evidence?.observedStart ?? null, LOCAL_DATE_FORMAT);
  const end = formatLocal(evidence?.observedEnd ?? null, LOCAL_DATE_FORMAT);
  const rows = [
    {
      label: 'Counts include',
      value: evidence?.partial ? 'Messages synced so far' : 'Your full message history',
    },
    {
      label: 'Messages counted',
      value: messagesCounted === null ? 'Not available' : NUMBER_FORMAT.format(messagesCounted),
    },
    {
      label: 'Message dates',
      value: start && end ? `${start} – ${end}` : 'No messages yet',
    },
  ];

  return (
    <Box data-region-content sx={{ pt: { xs: 1.5, sm: 2.5 } }}>
      <Box sx={{
        containerType: 'inline-size', display: 'grid', alignItems: 'center', columnGap: { xs: 1, sm: 2 }, rowGap: 0.5,
        gridTemplateColumns: { xs: 'minmax(0, 1fr) auto', sm: 'minmax(0, 3fr) minmax(0, 2fr) auto' },
        gridTemplateRows: { xs: 'auto minmax(calc(1.422rem + 8px), auto)', sm: 'auto' },
        gridTemplateAreas: { xs: '"basis details" "notice notice"', sm: '"basis notice details"' },
      }}>
        {/* A phone has room for the longer text and for the notice from the start, so they move nothing when they come.
            Where it is narrow, or the text is large, the longer text takes three lines.
            A wider screen gives the notice a column of its own, so it doesn't move with this text. */}
        <Box sx={{ gridArea: 'basis', gridColumnEnd: { sm: notice ? 'basis-end' : 'notice-end' }, typography: 'body2', minBlockSize: { xs: '2lh', sm: 0 }, my: { sm: TWO_LINES_IN_ROW },
          '@container (max-width: 21.5rem)': { minBlockSize: '3lh' } }}>
          {!evidence && !notice && <ReadShape kind="text" width="min(100%, 520px)" step={3} />}
          {evidence && sample && sample.count > 0 && <Typography data-dashboard-saved-basis variant="body2" sx={{ color: 'text.secondary' }}>
            {`Based on ${NUMBER_FORMAT.format(sample.count)} messages saved on this computer so far.${updated ? ` Last updated ${updated}.` : ''}`}
          </Typography>}
        </Box>
        {notice && <Box sx={{ gridArea: evidence ? 'notice' : { xs: '1 / 1 / 2 / -1', sm: 'basis' }, alignSelf: 'stretch', display: 'grid', alignContent: { xs: evidence ? 'center' : 'start', sm: 'center' },
          my: { xs: evidence ? TWO_LINES_IN_ROW : 0, sm: TWO_LINES_IN_ROW } }}>{notice}</Box>}
        <Button
          aria-controls={open ? detailsId : undefined}
          aria-expanded={open}
          aria-haspopup="dialog"
          onClick={(event) => setAnchor(event.currentTarget)}
          size="small"
          // Details keeps the end of the row whether or not a text stands there.
          sx={{ ...DETAILS_BUTTON_SX, gridArea: 'details', justifySelf: 'end', whiteSpace: 'nowrap', visibility: evidence ? undefined : 'hidden' }}
        >
          Details
        </Button>
      </Box>
      <Popover
        anchorEl={anchor}
        anchorOrigin={{ horizontal: 'right', vertical: 'bottom' }}
        id={detailsId}
        onClose={() => setAnchor(null)}
        open={open}
        slotProps={{
          paper: {
            'aria-labelledby': titleId,
            role: 'dialog',
            sx: { maxWidth: 360, p: 2 },
          },
        }}
        transformOrigin={{ horizontal: 'right', vertical: 'top' }}
      >
        <Typography component="h2" id={titleId} variant="subtitle2" sx={{ mb: 1 }}>
          How these numbers are counted
        </Typography>
        <Box
          component="dl"
          sx={{
            columnGap: 3,
            display: 'grid',
            gridTemplateColumns: 'auto 1fr',
            m: 0,
            rowGap: 0.75,
          }}
        >
          {rows.map((row) => (
            <Box key={row.label} sx={{ display: 'contents' }}>
              <Typography component="dt" variant="body2" sx={{ color: 'text.secondary' }}>
                {row.label}
              </Typography>
              <Typography component="dd" variant="body2" sx={{ m: 0 }}>
                {row.value}
              </Typography>
            </Box>
          ))}
        </Box>
      </Popover>
    </Box>
  );
}

function PausedCollection({ api, canReview, current, compact }: {
  api: BrowserControlApi;
  canReview: boolean;
  compact: boolean;
  current: () => boolean;
}) {
  const operation = useRef<AbortController | null>(null);
  const [opening, setOpening] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);
  const interrupted = useInterrupted();
  useEffect(() => () => operation.current?.abort(), []);

  async function review() {
    if (!canReview || !current() || operation.current) return;
    const controller = new AbortController();
    operation.current = controller;
    setOpening(true);
    setFeedback(null);
    try {
      const result = await api.open('setup', controller.signal);
      if (!controller.signal.aborted && result === 'unreachable') setFeedback('The browser didn’t open. Open it to continue.');
    } catch (error) {
      if (!controller.signal.aborted && !(error instanceof InboxCommandRefused && error.reason === 'unavailable')) {
        setFeedback('The change was not confirmed.');
      }
    } finally {
      operation.current = null;
      if (!controller.signal.aborted) setOpening(false);
    }
  }

  if (compact) return feedback || !canReview
    ? <Box role="status" sx={{ py: 0.75 }}>{feedback ?? 'Resume in the extension.'}</Box>
    : <Button size="small" disabled={interrupted} aria-disabled={opening || undefined} onClick={() => void review()}>Review in browser</Button>;
  return <Box sx={{ maxWidth: 760 }}>
    <OnboardingCard title="Paused by you" body="New messages aren’t being collected." spot={<OnboardingSpot icon="pause" />}
      actions={canReview && <OnboardingAction><Button disabled={interrupted} aria-disabled={opening || undefined} aria-busy={opening || undefined}
        onClick={() => void review()} variant="contained">Review in browser</Button></OnboardingAction>}
      status={feedback && <OnboardingStatus tone="attention">{feedback}</OnboardingStatus>} />
  </Box>;
}

export default function CreatorDashboardView({
  store = bridgeTransportStore,
  activationApi = capabilityLicenseApi,
  onboardingApi = desktopOnboardingApi,
  browserApi = browserControlApi,
  historyApi,
  historyStore = bridgeTransportStore,
}: CreatorDashboardViewProps) {
  const state = useSyncExternalStore(store.subscribe, store.getState, store.getState);
  const { canViewInbox, canViewSettings, canManageHistorySync } = usePermissions();
  const desktop = useSyncExternalStore(onboardingApi.subscribe, onboardingApi.getState, onboardingApi.getState);
  const analysis = selectAnalysisReadiness(desktop, state.creatorAccountId);
  const fullAnalyticsReady = analysis.checking ? undefined : analysis.value === null ? null
    : analysis.value.commercial_authority === 'active' && analysis.value.analysis_admission === 'admitted';
  const openingMessage = useStartupMessage('dashboard');
  const startup = typeof openingMessage === 'string' ? openingMessage : null;
  const hasSnapshot = state.viewRevision !== null;
  const readiness: DataReadiness = {
    verified: state.messagesVerified,
    coverage: state.coverage,
    projection: state.projection,
    configurationAligned: isConfigurationAligned(
      state.agent as BridgeTransportState['agent'],
    ),
  };
  const analytics = state.analytics;
  const metrics = [
    analytics?.total_conversations,
    analytics?.total_messages,
    analytics?.inbound_messages,
    analytics?.outbound_messages,
  ];
  const format = (metric: AnalyticsMetric | null | undefined) =>
    formatAdditiveMetric(metric, readiness, (value) => Number(value) > 9_999_999 ? '10M+' : NUMBER_FORMAT.format(value)).replace(/\+\+$/, '+');
  const agent = state.agent as BridgeTransportState['agent'];
  const connection = extensionConnection(agent?.creator_account_id === state.creatorAccountId ? agent : null);
  const browser = connection === 'connected' ? agent?.browser ?? null : null;
  const collecting = collectionOn(browser);
  // The current browser owner can admit collection before commercial activation.
  // A reported off state is not Full intent or consent; review remains explicit.
  const collection = selectCollectionContinuation(desktop, state.creatorAccountId, browser, canManageHistorySync);
  const activationInProgress = analysis.availability === 'current' && Boolean(
    desktop.pending && (desktop.pendingAction?.startsWith('activation.') || desktop.pendingAction?.startsWith('auth.'))
    || desktop.snapshot?.pending_operations.some(operation => operation.action.startsWith('activation.')
      || operation.action.startsWith('auth.'))
      || desktop.snapshot?.decision?.action === 'activate-complimentary' && analysis.value?.commercial_authority !== 'active'
      || desktop.snapshot?.decision_status?.state === 'accepted' && analysis.value?.commercial_authority !== 'active');
  const canShowCollection = collection.current && !activationInProgress && state.creatorAccountId && browser
    && (collection.reviewNeeded || collection.paused) && (collection.actionable || fullAnalyticsReady === true)
    ? state.creatorAccountId : null;
  const visibleMetrics = metrics.filter(metric => isCounted(metric, readiness.projection));
  const hasActivity = state.conversations.length > 0 || visibleMetrics.some(metric => typeof metric?.value === 'number' && metric.value > 0);
  const compact = hasActivity && fullAnalyticsReady === true && !browser?.legal_review_required && browser?.site_access === 'granted';
  const collectionReview = canShowCollection ? collection.paused
    ? <PausedCollection compact={compact} key={canShowCollection} api={browserApi} canReview={collection.canResume}
      current={() => store.getState() === state && onboardingApi.getState() === desktop} />
    : <BrowserExtensionControls compact={compact} key={canShowCollection} browser={browser} api={browserApi}
      onboarding={onboardingApi} connection={connection} canManage={canManageHistorySync}
      continuationCreatorId={canShowCollection} /> : null;
  const fullIntent = canManageHistorySync ? selectFullPresentationIntent(desktop, state.creatorAccountId, browser) : undefined;
  const activationAdmitted = analysis.availability === 'current' && desktop.snapshot?.local_ready
    && desktop.snapshot.allowed_actions.includes('activation.review');
  const showCommercial = fullAnalyticsReady !== true && (connection === 'connected' || activationAdmitted || activationInProgress);
  const showSetup = !collectionReview && hasSnapshot && state.creatorAccountId && fullAnalyticsReady !== undefined
    && (connection !== 'connected' && connection !== 'unknown' || fullAnalyticsReady !== true);

  const historyScope = fullAnalyticsReady === true && analysis.availability === 'current'
    && canManageHistorySync && state.creatorAccountId && collecting
    && desktop.snapshot?.journey_id && desktop.snapshot.generation
    ? JSON.stringify([state.creatorAccountId, desktop.snapshot.journey_id]) : null;
  const historyEligible = historyScope !== null && !collectionReview && !hasActivity
    && state.coverage.phase !== 'complete';
  const historyPrompt = historyEligible && state.creatorAccountId
    ? <MessageHistoryControls key={historyScope} reviewCreatorId={state.creatorAccountId} store={historyStore}
      api={historyApi} browserApi={browserApi} desktopApi={onboardingApi} continuation /> : null;

  const evidence = summarizeMetricEvidence(visibleMetrics);
  const split = directionSplit(analytics?.inbound_messages, analytics?.outbound_messages, readiness);
  const progress = hasSnapshot ? historyProgress(state.coverage) : null;
  const allZero = !hasActivity && visibleMetrics.length === metrics.length && visibleMetrics.every(metric => metric?.value === 0);
  const issue = getIssue(state, hasSnapshot && !allZero && visibleMetrics.length > 0, browser?.history_error_code === 'software_update_required');
  const missing: Failure | null = !issue && state.connection === 'connected'
    ? asFailure(openingMessage) ?? inboxFailure('dashboard', state) ?? (state.readModelState === 'degraded' ? { missing: 'dashboard', recovery: 'repeats' } : null)
    : null;
  const refused = missing?.recovery === 'none';
  usePageStatus(missing ? quiet : null);
  const failed = issue !== null && (issue.severity === 'error' || Boolean(issue.updatesStopped));
  const currentEmpty = hasSnapshot && !hasActivity && issue === null && collecting
    && fullAnalyticsReady === true && analysis.availability === 'current';
  const emptySample = hasSnapshot && allZero && state.coverage.status === 'complete' && fullAnalyticsReady === true && split?.sample?.count === 0
    && metrics.every(metric => metric?.basis === 'complete' && metric.sample_size === 0 && metric.as_of === split.sample?.asOf);
  const completeEmpty = currentEmpty && emptySample && isFullyCurrent(readiness);
  const unverifiedEmpty = emptySample && !completeEmpty && !showSetup && !collectionReview;
  const waitingForMessages = currentEmpty && setupIncomplete(state.coverage)
    && (allZero || state.projection.canonical_revision === 0);
  const hideEmptyOverview = unverifiedEmpty || completeEmpty || waitingForMessages
    || allZero && state.coverage.phase === 'complete' && state.coverage.status === 'partial'
    || !hasActivity && (collectionReview !== null || Boolean(showSetup && !showCommercial));
  const light = useReadLight(missing);
  const withoutNumbers = !hasSnapshot || allZero || Boolean(missing && !visibleMetrics.length);
  const showActivation = showCommercial && (showSetup
    || collectionReview && activationAdmitted && !desktop.pending && !collection.reviewOperation);
  const connectionSummary = <DashboardConnection browser={browser} connection={connection}
    checkingMessages={catchingUp(state) && !missing} action={compact ? collectionReview : null}
    desktopConnected={state.connection === 'connected' && hasSnapshot} canViewSettings={canViewSettings && !collectionReview} />;
  const opening = !startup && !state.creatorAccountId && !hasSnapshot && issue === null;
  const showOverview = Boolean(missing) || (!startup || hasSnapshot) && !opening && !hideEmptyOverview;
  const continuation = (!compact && collectionReview) || showActivation ? <Stack spacing={1}>
    {!compact && collectionReview}
    {showActivation && <CommercialActivationControls api={activationApi} onboarding={onboardingApi} creatorAccountId={state.creatorAccountId}
      presentationIntent={fullIntent} dashboard />}
  </Stack> : historyPrompt ?? (hasActivity ? null : showSetup ? <SetupPrompt title="Set up your browser to see your message counts" />
    : completeEmpty || unverifiedEmpty || waitingForMessages ? <OnboardingEmptyActivity unverified={unverifiedEmpty} waitingForMessages={waitingForMessages} collectionOn={collecting} />
      : !showOverview && hasSnapshot && fullAnalyticsReady === true ? connectionSummary : null);
  const updatesStopped = Boolean(collection.current && collection.paused || issue?.updatesStopped || missing && state.connection === 'connected' || state.connection === 'disconnected');
  const obscured = startup && hasSnapshot ? { visibility: 'hidden', '& *': { visibility: 'hidden' } } : undefined;
  const startupPlace = { pt: 2, position: hasSnapshot ? 'absolute' : 'static', insetInline: 0 } as const;
  const showRecent = !refused && hasSnapshot && state.conversations.length > 0;
  // Conversations that haven't come yet, or that couldn't be prepared, have their place.
  const recentPlace = !refused && showOverview && !showRecent
    && (!hasSnapshot || state.projection.canonical_revision > state.projection.projected_revision || missing !== null);
  // One or two lines stand in the middle of their row, so another notice is another element.
  const notice = issue && (!startup || hasSnapshot) && <Box key={issue.title} role="alert" sx={{
    '& .onboarding-status > svg': { inlineSize: 20, blockSize: 20, flexShrink: 0 },
    '& .onboarding-status[data-tone="pending"] > svg': {
      animation: 'none',
      '& > circle': { animation: 'onboarding-pending 1s linear infinite', transformOrigin: 'center' },
      '@media (prefers-reduced-motion: reduce)': { '& > circle': { animation: 'none' } },
    } }}>
    <OnboardingStatus tone={issue.severity === 'info' ? 'pending' : 'failure'} live={false}>
      {[issue.title, issue.detail].filter(Boolean).join('. ')}
    </OnboardingStatus>
  </Box>;
  const setupTask = [opening, showSetup, showActivation, Boolean(collectionReview),
    Boolean(historyPrompt), Boolean(continuation)].join(':');

  return (
    // Contained, so that Chrome doesn't report the numbers as moved when the page starts or stops scrolling.
    <Box data-scroll-container sx={{ flex: 1, minHeight: 0, overflowY: 'auto', scrollbarGutter: 'stable', contain: 'layout style paint', pb: 3, ...ringRoom }}>
      <Stack data-read={light} data-dashboard-task sx={{ maxWidth: componentTokens.shell.dashboardMaxWidth, mx: 'auto', width: '100%' }}>
        <Typography component="h1" variant="h4" data-dashboard-heading>Dashboard</Typography>
        <Box data-reserved-region="dashboard-connection" sx={{ position: 'relative' }} data-dashboard-section={`${showOverview}:${Boolean(startup)}`}>
          {startup && <StartupStatus message={startup} sx={startupPlace} />}
          <RestartAdvice failure={missing} />
          {showOverview && <Box sx={{ ...obscured, pt: { xs: 1.5, sm: 2.5 } }}>{connectionSummary}</Box>}
        </Box>
        <Box data-reserved-region="dashboard-overview" data-dashboard-section={String(showOverview)}>
          {showOverview && <Box data-region-content sx={{ ...obscured, pt: { xs: 1.5, sm: 2.5 } }}>
            {refused ? <Missing failure={missing}>{null}</Missing> : <DashboardOverview failure={missing} key={state.creatorAccountId} isLoading={withoutNumbers && (!failed || Boolean(missing))} conversations={format(analytics?.total_conversations)}
              messages={format(analytics?.total_messages)} progress={progress}
              progressUnknown={state.connection !== 'connected' && progress?.percent === null} received={format(analytics?.inbound_messages)}
              sent={format(analytics?.outbound_messages)} split={split} />}
          </Box>}
        </Box>
        {/* These lines have their room from the first frame, and a notice stands in them. */}
        <Box data-reserved-region="dashboard-basis" sx={{ ...obscured, pb: '7px', mb: '-7px' }} data-dashboard-section={String(showOverview)}>
          {!refused && showOverview && <NumbersBasis evidence={withoutNumbers ? null : evidence} messagesCounted={isCounted(analytics?.total_messages, readiness.projection)
            ? analytics.total_messages.sample_size ?? null : null} notice={notice} sample={split?.sample ?? null} updatesStopped={updatesStopped} />}
        </Box>
        <Box data-reserved-region="dashboard-notice" sx={obscured} data-dashboard-section={showOverview ? '' : issue?.title ?? ''}>
          {!showOverview && notice && <Box data-region-content sx={{ pt: { xs: 1.5, sm: 2.5 } }}>{notice}</Box>}
        </Box>
        <Box data-reserved-region="dashboard-recent" sx={obscured} data-dashboard-section={showRecent ? 'list' : String(recentPlace)}>
          {showRecent && <Box data-region-content style={{ paddingBlockStart: 20 }}>
            <RecentConversations conversations={state.conversations} removals={state.removals} showInboxLink={canViewInbox} />
          </Box>}
          {recentPlace && <Box data-region-content style={{ paddingBlockStart: 20 }}>
              <RecentConversationsSkeleton action={canViewInbox && <OpenInbox />} />
          </Box>}
        </Box>
        <Box data-reserved-region="dashboard-setup" data-dashboard-section={setupTask}
          sx={{ ...obscured, '& [data-surface-emphasis]': surfaceArrival(0, true) }}>
          {opening ? <Box data-region-content style={{ paddingBlockStart: 20 }} sx={{ maxWidth: 760 }}><OnboardingCard title="Opening the app" spot={<OnboardingSpot icon="app" />}
            status={<OnboardingStatus tone="pending">Checking your connection.</OnboardingStatus>} /></Box>
            : continuation && <Box data-region-content style={{ paddingBlockStart: 20 }}>{continuation}</Box>}
        </Box>
        {showOverview && <Box sx={{ ...obscured, '&:empty': { display: 'none' } }}><RestartExplained.Provider value={missing?.recovery === 'restart'}><ReportOverviewRow /></RestartExplained.Provider></Box>}
      </Stack>
    </Box>
  );
}
