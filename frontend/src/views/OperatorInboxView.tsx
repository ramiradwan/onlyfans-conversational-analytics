import ArrowBackRoundedIcon from '@mui/icons-material/ArrowBackRounded';
import ViewSidebarOutlinedIcon from '@mui/icons-material/ViewSidebarOutlined';
import {
  Box,
  Button,
  styled,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
  useMediaQuery,
} from '@mui/material';
import { keyframes, useTheme } from '@mui/material/styles';
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from 'react';
import { useInRouterContext, useSearchParams } from 'react-router-dom';

import type {
  AnalyticsConversationInsight,
  AnalyticsReadState,
  AnalyticsWindowSource,
} from '../analytics';
import { createRecurringMentionsClient } from '../analytics/recurringMentions';
import { ChatListPane } from '../components/inbox/ChatListPane';
import { ConversationInsightsPanel } from '../components/inbox/ConversationInsightsPanel';
import { ConversationSubjectsPane, FanReportCard } from '../components/inbox/ConversationSubjectsPane';
import { getConversationTitle, sortConversations } from '../components/inbox/inboxModel';
import { MessageStreamPane } from '../components/inbox/MessageStreamPane';
import { useNarrowMasterDetail } from '../components/inbox/useNarrowMasterDetail';
import { SetupPrompt } from '../components/SetupPrompt';
import { ReservedNotice } from '../components/ui/ReservedRegion';
import { usePermissions } from '../hooks/usePermissions';
import { useStartupMessage } from '../hooks/useStartupMessage';
import {
  messageApi as defaultMessageApi,
  MessageApiError,
  StaleMessageCursorError,
  type MessageApi,
} from '../services/messageApi';
import { quitAndOpen } from '../services/startupCopy';
import { useAnalyticsStore } from '../store/analyticsStore';
import {
  bridgeTransportStore,
  type BridgeTransportStore,
  type BridgeTransportState,
} from '../store/transportStore';
import { effectTokens } from '../theme';
import {
  extensionConnection,
  protocolErrorText,
  setupIncomplete,
  type StatusMessage,
} from '../utils/statusCopy';

const InboxRoot = styled(Box)(({ theme }) => ({
  backgroundColor: theme.vars.palette.background.default,
  display: 'flex',
  flex: 1,
  flexDirection: 'column',
  minHeight: 0,
  minWidth: 0,
}));

const InboxGrid = styled(Box, {
  shouldForwardProp: (property) => property !== '$withInsights',
})<{ $withInsights: boolean }>(({ theme, $withInsights }) => ({
  display: 'grid',
  flex: 1,
  gap: theme.spacing(2),
  gridTemplateColumns: 'minmax(0, 1fr)',
  gridTemplateRows: 'minmax(0, 1fr)',
  minHeight: 0,
  overflow: 'hidden',
  [theme.breakpoints.up('md')]: {
    gridTemplateColumns: $withInsights
      ? 'minmax(18rem, 0.85fr) minmax(0, 2fr) minmax(17rem, 0.85fr)'
      : 'minmax(18rem, 0.85fr) minmax(0, 2fr)',
    gridTemplateRows: 'minmax(0, 1fr)',
  },
}));

const detailEnter = keyframes`
  from {
    opacity: 0;
  }
  to {
    opacity: 1;
  }
`;

const NarrowDetail = styled(Box)(({ theme }) => ({
  animation: `${detailEnter} ${effectTokens.motion.duration.spatial} ${effectTokens.motion.easing.enter} both`,
  display: 'flex',
  flexDirection: 'column',
  gap: theme.spacing(1),
  minHeight: 0,
  '@media (prefers-reduced-motion: reduce)': {
    animation: 'none',
  },
}));

// The inbox grid clips at the button's edge, so the icon meets the content edge and focus draws inside.
const BACK_BUTTON_SX = {
  alignSelf: 'flex-start',
  pl: 0.5,
  '&:focus-visible': { outlineOffset: '-' + effectTokens.focus.width },
} as const;

function getIssue(state: ReturnType<OperatorInboxStore['getState']>, opening: boolean): StatusMessage | null {
  if (state.protocolError?.fatal) {
    return { detail: protocolErrorText(state.protocolError), severity: 'error', title: 'The connection stopped.' };
  }
  if (state.system?.readiness === 'unavailable' || state.projection.status === 'unavailable') {
    return { detail: quitAndOpen,
      severity: 'error', title: 'Conversations didn’t load.' };
  }
  if (opening) return null;
  if (state.protocolError) {
    return { detail: protocolErrorText(state.protocolError), severity: 'warning', title: 'We couldn’t get updates.' };
  }
  if (state.readModelState === 'resyncing') {
    return {
      detail: state.conversations.length === 0 ? '' : 'Showing your last conversations.',
      severity: 'info',
      title: 'Refreshing conversations',
    };
  }
  if (state.readModelState === 'degraded' && state.connection === 'connected') {
    return state.viewRevision === null
      ? {
          detail: 'The app tries to reconnect automatically. Check your connection if conversations don’t appear.',
          severity: 'warning',
          title: 'Conversations didn’t load.',
        }
      : {
          detail: state.conversations.length === 0 ? '' : 'Showing your last conversations.',
          severity: 'warning',
          title: 'Updates unavailable',
        };
  }
  if (
    state.viewRevision === null &&
    (state.connection === 'disconnected' || state.connection === 'error')
  ) {
    return {
      detail: 'The app tries to reconnect automatically. Check your connection if conversations don’t appear.',
      severity: 'error',
      title: 'Conversations didn’t load.',
    };
  }
  if (state.viewRevision === null) return null;
  if (setupIncomplete(state.coverage)) {
    return state.conversations.length === 0
      ? null
      : {
          detail: 'Recent conversations are shown.',
          severity: state.session ? 'warning' : 'info',
          title: state.coverage.reason === 'consent_revoked'
            ? 'Message history is off'
            : 'History not started',
        };
  }
  if (state.coverage.status !== 'complete') {
    return {
      detail:
        state.coverage.phase === 'paused' && state.coverage.reason === 'history_sync_paused'
          ? 'Older messages may be missing. Resume history sync in Settings.'
          : 'Older messages may be missing.',
      severity: state.coverage.phase === 'blocked' || state.coverage.phase === 'paused' ? 'warning' : 'info',
      title: state.coverage.reason === 'consent_revoked'
        ? 'Message history is off'
        : state.coverage.phase === 'paused' && state.coverage.reason === 'history_sync_paused'
          ? 'History paused'
          : state.coverage.phase === 'not_started'
            ? 'History not started'
            : 'History incomplete',
    };
  }
  if (
    state.projection.status !== 'current' ||
    state.projection.projected_revision < state.projection.canonical_revision
  ) {
    return {
      detail: state.conversations.length === 0 ? '' : 'Showing your last conversations.',
      severity: 'info',
      title: 'Updates unavailable',
    };
  }
  return null;
}

type OperatorInboxState = Omit<
  Pick<
    BridgeTransportState,
    | 'agent'
    | 'connection'
    | 'conversations'
    | 'coverage'
    | 'liveFreshness'
    | 'messagePages'
    | 'presence'
    | 'projection'
    | 'protocolError'
    | 'readModelState'
    | 'session'
    | 'system'
    | 'viewRevision'
  >,
  'agent' | 'presence' | 'protocolError' | 'system'
> & {
  creatorAccountId?: BridgeTransportState['creatorAccountId'];
  agent: Pick<
    NonNullable<BridgeTransportState['agent']>,
    | 'applied_config_revision'
    | 'applied_history_settings_revision'
    | 'connection_id'
    | 'degraded_reason'
    | 'required_config_revision'
    | 'required_history_settings_revision'
    | 'status'
  > | null;
  presence: Pick<
    NonNullable<BridgeTransportState['presence']>,
    'freshness' | 'online_platform_user_ids'
  > | null;
  protocolError: Pick<NonNullable<BridgeTransportState['protocolError']>, 'code' | 'fatal'> | null;
  system: Pick<NonNullable<BridgeTransportState['system']>, 'readiness'> | null;
};

interface OperatorInboxStore {
  getState(): Readonly<OperatorInboxState>;
  subscribe(listener: () => void): () => void;
  beginMessagePage: BridgeTransportStore['beginMessagePage'];
  applyMessagePage: BridgeTransportStore['applyMessagePage'];
  failMessagePage: BridgeTransportStore['failMessagePage'];
  clearMessagePage: BridgeTransportStore['clearMessagePage'];
  setActiveConversation?: BridgeTransportStore['setActiveConversation'];
}

interface OperatorInboxViewProps {
  messageApi?: MessageApi;
  store?: OperatorInboxStore;
  recurringWorkspace?: boolean;
  /**
   * Session-bound analytics read state (see `store/analyticsStore`). Omitted in
   * production today: protocol-v2's `ConversationSummary` carries no reference to the
   * opaque analytics identifier `AnalyticsUpdateDocument.conversation_metrics` uses, so
   * there is no honest way to resolve a canonical conversation to its analytics yet.
   * Passing this prop opts into rendering `ConversationInsightsPanel`.
   */
  analyticsState?: AnalyticsReadState;
  conversationInsight?: AnalyticsConversationInsight | null;
  analyticsWindowSource?: AnalyticsWindowSource;
}

function useRecurringWorkspaceHint(account: string | null) {
  const hintKey = account === null ? null : 'conversation-subjects-workspace-v1:' + account;
  const remembered = useMemo(() => {
    if (hintKey === null) return false;
    try {
      return localStorage.getItem(hintKey) === 'true';
    } catch { return false; }
  }, [hintKey]);
  const [checked, setChecked] = useState<{ key: string; available: boolean } | null>(null);

  useEffect(() => {
    if (hintKey === null) return;
    const controller = new AbortController();
    const client = createRecurringMentionsClient();
    void client.capability(controller.signal).then(access => {
      if (controller.signal.aborted) return;
      const available = access !== null;
      try {
        localStorage.setItem(hintKey, String(available));
      } catch { /* The current inbox still uses the checked result. */ }
      setChecked({ key: hintKey, available });
    }).catch(() => undefined);
    return () => controller.abort();
  }, [hintKey]);

  return checked && checked.key === hintKey ? checked.available : remembered;
}

export default function OperatorInboxView(props: OperatorInboxViewProps) {
  const routed = useInRouterContext();
  return routed ? <RoutedInbox {...props} /> : <Inbox {...props} />;
}

function RoutedInbox(props: OperatorInboxViewProps) {
  const [searchParams, setSearchParams] = useSearchParams();
  const requestedConversationId = searchParams.get('conversation');
  return <Inbox {...props} requestedConversationId={requestedConversationId}
    onSelectConversation={(conversationId) => {
      if (requestedConversationId === conversationId) return;
      const next = new URLSearchParams(searchParams);
      next.set('conversation', conversationId);
      setSearchParams(next, { replace: true });
    }} />;
}

function Inbox({
  messageApi = defaultMessageApi,
  store = bridgeTransportStore,
  recurringWorkspace: workspaceOverride,
  analyticsState,
  conversationInsight = null,
  analyticsWindowSource,
  requestedConversationId = null,
  onSelectConversation,
}: OperatorInboxViewProps & {
  requestedConversationId?: string | null;
  onSelectConversation?: (conversationId: string) => void;
}) {
  const theme = useTheme();
  const isNarrow = useMediaQuery(theme.breakpoints.down('md'));
  const narrow = useNarrowMasterDetail(isNarrow);
  const state = useSyncExternalStore(store.subscribe, store.getState, store.getState);
  const account = state.creatorAccountId ?? null;
  const { canViewAnalytics } = usePermissions();
  const workspaceHint = useRecurringWorkspaceHint(canViewAnalytics && workspaceOverride === undefined ? account : null);
  const recurringWorkspace = canViewAnalytics && (workspaceOverride ?? workspaceHint);
  const publication = useAnalyticsStore(analytics => analytics.publication);
  const publicationStatus = useAnalyticsStore(analytics => analytics.publicationStatus);
  const [selectedConversationId, setSelectedConversationId] = useState<string | null>(null);
  const conversations = useMemo(
    () => sortConversations(state.conversations),
    [state.conversations],
  );
  const explicitSelection = conversations.find(
    (conversation) => conversation.conversation_id === (requestedConversationId ?? selectedConversationId),
  );
  const selectedConversation = explicitSelection ?? (requestedConversationId === null ? conversations[0] : null) ?? null;
  const activeConversationId = selectedConversation?.conversation_id ?? null;
  const messageState =
    activeConversationId === null ? null : state.messagePages[activeConversationId] ?? null;
  const hasSnapshot = state.viewRevision !== null;
  const opening = useStartupMessage('inbox');
  const issue = getIssue(state, Boolean(opening));
  const startup = issue ? null : opening;
  const showSetup = hasSnapshot && setupIncomplete(state.coverage) && conversations.length === 0;
  const pane = issue?.severity === 'error' ? 'failed' : startup && (!hasSnapshot || showSetup) ? 'opening'
    : !hasSnapshot && issue && issue.severity !== 'info' ? 'failed'
    : showSetup ? 'setup' : hasSnapshot ? 'ready' : 'loading';
  const isOnline =
    selectedConversation !== null &&
    selectedConversation.platform_user_id !== null &&
    state.presence?.freshness === 'current' &&
    state.presence.online_platform_user_ids.includes(
      selectedConversation.platform_user_id,
    );
  const initialPageRequest = useRef<{
    conversationId: string;
    controller: AbortController;
  } | null>(null);
  const lastReplacementAttemptKey = useRef<string | null>(null);
  const inboxGridRef = useRef<HTMLDivElement | null>(null);
  const backButtonRef = useRef<HTMLButtonElement | null>(null);
  const restoreListFocus = useRef(false);
  const notice = useRef<HTMLDivElement>(null);
  const gridFocused = useRef(false);
  useLayoutEffect(() => {
    if (pane === 'failed' && gridFocused.current) {
      gridFocused.current = false;
      notice.current?.querySelector('button')?.focus();
    }
  }, [pane]);
  const pageRecoveryKey =
    activeConversationId !== null &&
    state.viewRevision !== null &&
    state.readModelState === 'realtime' &&
    state.projection.status === 'current' &&
    state.projection.projected_revision >= state.projection.canonical_revision &&
    !['disconnected', 'error'].includes(state.connection)
      ? [
          activeConversationId,
          state.session?.connection_id ?? 'no-bridge-session',
          state.agent?.connection_id ?? 'no-agent-session',
          state.agent?.status ?? 'no-agent-status',
          state.projection.canonical_revision,
          state.projection.projected_revision,
          state.projection.projected_at ?? 'not-projected',
          state.viewRevision,
        ].join('|')
      : null;

  const loadPage = useCallback(
    async function loadConversationPage(
      mode: 'replace' | 'prepend',
      signal?: AbortSignal,
      retryStale = true,
    ): Promise<void> {
      if (activeConversationId === null) return;
      if (mode === 'replace' && pageRecoveryKey !== null) {
        lastReplacementAttemptKey.current = pageRecoveryKey;
      }
      const current = store.getState().messagePages[activeConversationId];
      const before = mode === 'prepend' ? current?.olderCursor ?? null : null;
      const projectionEpoch = store.beginMessagePage(
        activeConversationId,
        mode === 'replace',
      );
      try {
        const page = await messageApi.getPage({
          before,
          conversationId: activeConversationId,
          limit: 50,
          signal,
        });
        const result = store.applyMessagePage(page, mode, projectionEpoch);
        if (result === 'stale') throw new StaleMessageCursorError();
        if (result === 'invalid') throw new MessageApiError('Brain returned a mismatched message page.');
      } catch (error) {
        if (signal?.aborted) return;
        if (error instanceof StaleMessageCursorError) {
          store.clearMessagePage(activeConversationId);
          if (retryStale) {
            await loadConversationPage('replace', signal, false);
            return;
          }
          store.failMessagePage(
            activeConversationId,
            'Messages changed while loading. Try again.',
          );
          return;
        }
        store.failMessagePage(activeConversationId, 'Messages couldn’t load. Try again.');
      }
    },
    [activeConversationId, messageApi, pageRecoveryKey, store],
  );

  useEffect(() => {
    store.setActiveConversation?.(activeConversationId);
  }, [activeConversationId, store]);

  useEffect(() => {
    return () => {
      initialPageRequest.current?.controller.abort();
      initialPageRequest.current = null;
    };
  }, [activeConversationId]);

  useEffect(() => {
    if (
      activeConversationId === null ||
      messageState !== null ||
      initialPageRequest.current?.conversationId === activeConversationId
    ) return;
    const controller = new AbortController();
    initialPageRequest.current = { conversationId: activeConversationId, controller };
    void loadPage('replace', controller.signal).finally(() => {
      if (initialPageRequest.current?.controller === controller) {
        initialPageRequest.current = null;
      }
    });
  }, [activeConversationId, loadPage, messageState]);

  useEffect(() => {
    if (
      activeConversationId === null ||
      messageState?.status !== 'error' ||
      pageRecoveryKey === null ||
      lastReplacementAttemptKey.current === pageRecoveryKey
    ) return;

    lastReplacementAttemptKey.current = pageRecoveryKey;
    initialPageRequest.current?.controller.abort();
    const controller = new AbortController();
    initialPageRequest.current = { conversationId: activeConversationId, controller };
    void loadPage('replace', controller.signal, false).finally(() => {
      if (initialPageRequest.current?.controller === controller) {
        initialPageRequest.current = null;
      }
    });
  }, [activeConversationId, loadPage, messageState?.status, pageRecoveryKey]);

  // Narrow screens show the list or one conversation. Focus follows the switch in both directions.
  useEffect(() => {
    if (!isNarrow) return;
    if (narrow.detailOpen) {
      backButtonRef.current?.focus();
      return;
    }
    if (restoreListFocus.current) {
      restoreListFocus.current = false;
      inboxGridRef.current?.querySelector<HTMLElement>('[aria-current="true"]')?.focus();
    }
  }, [isNarrow, narrow.detailOpen]);

  useEffect(() => {
    if (isNarrow && requestedConversationId && activeConversationId === requestedConversationId) narrow.openDetail();
  }, [isNarrow, narrow.openDetail, requestedConversationId, activeConversationId]);

  const selectConversation = (conversationId: string) => {
    restoreListFocus.current = false;
    if (onSelectConversation) onSelectConversation(conversationId);
    else setSelectedConversationId(conversationId);
    narrow.openDetail();
  };

  const closeNarrowDetail = () => {
    restoreListFocus.current = true;
    narrow.closeDetail();
  };

  const readingKey = JSON.stringify([account, state.session?.bridge_session_id, activeConversationId, isNarrow, narrow.detailOpen]);
  const [layout, setLayout] = useState({ key: readingKey, column: recurringWorkspace, fan: false });
  if (layout.key !== readingKey) setLayout({ key: readingKey, column: recurringWorkspace, fan: false });
  const hasSubjects = Boolean(layout.column && account && activeConversationId);
  const segments = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (isNarrow && !recurringWorkspace && (layout.fan || segments.current?.contains(document.activeElement))) {
      setLayout(previous => ({ ...previous, fan: false }));
      backButtonRef.current?.focus();
    }
  }, [isNarrow, layout.fan, recurringWorkspace]);
  const fanControl = canViewAnalytics && account && activeConversationId && (isNarrow ? (
    <ToggleButtonGroup ref={segments} size="small" exclusive value={layout.fan ? 'fan' : 'messages'} aria-label="Conversation view"
      sx={recurringWorkspace ? undefined : {
        visibility: 'hidden',
      }}
      onChange={(_, view) => { if (view) setLayout({ ...layout, column: true, fan: view === 'fan' }); }}>
      <ToggleButton value="messages">Messages</ToggleButton>
      <ToggleButton value="fan" sx={{ visibility: recurringWorkspace ? 'visible' : 'hidden' }}>Fan</ToggleButton>
    </ToggleButtonGroup>
  ) : (
    <Button size="small" startIcon={<ViewSidebarOutlinedIcon />} sx={{ visibility: recurringWorkspace ? 'visible' : 'hidden' }} aria-expanded={hasSubjects}
      onClick={() => setLayout({ ...layout, column: !layout.column })}>What this fan raised</Button>
  ));

  const insights = analyticsState !== undefined && (
    <ConversationInsightsPanel
      analyticsState={analyticsState}
      fanName={selectedConversation ? getConversationTitle(selectedConversation) : null}
      insight={conversationInsight}
      windowSource={analyticsWindowSource}
    />
  );

  const subjects = recurringWorkspace && account && activeConversationId
    ? <ConversationSubjectsPane key={readingKey} account={account} conversationId={activeConversationId}
        baseline={publication} readiness={publicationStatus} />
    : <FanReportCard><Typography role="status" variant="body2">This fan’s report isn’t available right now.</Typography></FanReportCard>;

  const sidePane = hasSubjects && !isNarrow ? (
    <Box data-reserved-region="inbox-insights" sx={{ minWidth: 0, minHeight: 0, overflowY: 'auto', scrollbarGutter: 'stable',
      display: 'flex', flexDirection: 'column', gap: 2,
      '& > [role=complementary]': { height: 'auto', overflow: 'visible' } }}>
      {subjects}
      {insights}
    </Box>
  ) : insights;

  const stream = (
    <MessageStreamPane
      conversation={selectedConversation}
      isLoading={pane === 'loading'}
      isOnline={isOnline}
      messageState={messageState}
      onLoadOlder={() => void loadPage('prepend')}
      onReloadLatest={() => void loadPage('replace')}
      fanControl={fanControl}
      fanView={isNarrow && layout.fan ? subjects : null}
    />
  );

  return (
    <InboxRoot>
      <Typography component="h1" variant="h4" sx={{ mb: 2 }}>
        Inbox
      </Typography>

      {/* Always mounted at its reserved size, so a notice arriving moves nothing below it. */}
      <Box ref={notice} sx={{ flexShrink: 0, mb: 2 }}>
        <ReservedNotice
          id="inbox-notice" label="Inbox"
          status={startup}
          notice={issue ? { title: issue.title, body: issue.detail, severity: issue.severity } : null}
        />
      </Box>

      <Box data-reserved-region="inbox-content" data-region-role="scroll" sx={{ display: 'flex', flexDirection: 'column', flex: 1, minHeight: 0, overflowY: 'auto', scrollbarGutter: 'stable' }}>
      {pane === 'opening' || pane === 'failed' ? null : pane === 'setup' ? (
        <SetupPrompt
          extensionConnected={extensionConnection(state.agent) === 'connected'}
          title="Finish setup to see your conversations"
        />
      ) : (
        <InboxGrid ref={inboxGridRef} onFocusCapture={() => { gridFocused.current = true; }}
          onBlurCapture={() => { gridFocused.current = false; }} aria-busy={pane === 'loading' || Boolean(startup)}
          $withInsights={(!isNarrow && hasSubjects) || analyticsState !== undefined}
          sx={startup ? {
            // Keep a focused control in place while hiding the previous reading areas.
            '&:not(:focus-within), &:not(:focus-within) *': { visibility: 'hidden' },
            '& [data-reading-viewport]:not(:focus-within)': { visibility: 'hidden' },
          } : undefined}>
          {(!isNarrow || !narrow.detailOpen) && (
            <ChatListPane
              conversations={conversations}
              isLoading={pane === 'loading'}
              onSelectConversation={selectConversation}
              selectedConversationId={activeConversationId}
            />
          )}
          {isNarrow && narrow.detailOpen ? (
            <NarrowDetail>
              <Button
                ref={backButtonRef}
                startIcon={<ArrowBackRoundedIcon />}
                onClick={closeNarrowDetail}
                sx={BACK_BUTTON_SX}
              >
                Back to conversations
              </Button>
              {stream}
              {!layout.fan && insights}
            </NarrowDetail>
          ) : !isNarrow ? (
            <>
              {stream}
              {sidePane}
            </>
          ) : null}
        </InboxGrid>
      )}
      </Box>
    </InboxRoot>
  );
}
