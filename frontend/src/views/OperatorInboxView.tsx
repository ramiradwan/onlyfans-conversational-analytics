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
import { ChatListPane } from '../components/inbox/ChatListPane';
import { ConversationInsightsPanel } from '../components/inbox/ConversationInsightsPanel';
import { ConversationSubjectsPane } from '../components/inbox/ConversationSubjectsPane';
import { FanCard, FanNote, HideFanCard } from '../components/inbox/FanCard';
import { heldText } from '../components/inbox/heldText';
import { getConversationTitle, sortConversations } from '../components/inbox/inboxModel';
import type { MarkedMessage } from '../components/inbox/MessageBubble';
import { MessageStreamPane } from '../components/inbox/MessageStreamPane';
import { useNarrowMasterDetail } from '../components/inbox/useNarrowMasterDetail';
import type { SavedWords } from '../components/inbox/useSavedWords';
import { SetupPrompt } from '../components/SetupPrompt';
import { useInterruption } from '../components/ui/ConnectionLine';
import { ReservedNotice } from '../components/ui/ReservedRegion';
import { usePermissions } from '../hooks/usePermissions';
import { useRecurringAccess } from '../hooks/useRecurringReport';
import { useStartupMessage } from '../hooks/useStartupMessage';
import {
  messageApi as defaultMessageApi,
  MessageApiError,
  StaleMessageCursorError,
  type MessageApi,
} from '../services/messageApi';
import { quitAndOpen } from '../services/startupCopy';
import { websocketService } from '../services/websocketService';
import { useAnalyticsStore } from '../store/analyticsStore';
import {
  bridgeTransportStore,
  type BridgeTransportStore,
  type BridgeTransportState,
} from '../store/transportStore';
import { effectTokens } from '../theme';
import { messagesCurrent } from '../utils/dataReadiness';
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

// An opened message leaves room for the date above it.
const OPENED_MESSAGE_OFFSET = 96;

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
      title: 'Catching up',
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
    | 'window'
    | 'coverage'
    | 'liveFreshness'
    | 'messagePages'
    | 'presence'
    | 'projection'
    | 'protocolError'
    | 'readModelState'
    | 'reconnectGrace'
    | 'removals'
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
  rememberMessage?: BridgeTransportStore['rememberMessage'];
  openMessage?: BridgeTransportStore['openMessage'];
  setActiveConversation?: BridgeTransportStore['setActiveConversation'];
}

interface OperatorInboxViewProps {
  messageApi?: MessageApi;
  store?: OperatorInboxStore;
  recurringWorkspace?: boolean;
  /**
   * Session-bound analytics read state (see `store/analyticsStore`). Omitted in
   * production today: the page has no analytics reference for a conversation, and no
   * endpoint returns one conversation's metrics. Passing this prop opts into rendering
   * `ConversationInsightsPanel`.
   */
  analyticsState?: AnalyticsReadState;
  conversationInsight?: AnalyticsConversationInsight | null;
  analyticsWindowSource?: AnalyticsWindowSource;
}

function useRecurringWidth(account: string | null, available: boolean | undefined) {
  const key = account && 'conversation-subjects-workspace-v1:' + account;
  const remembered = useMemo(() => {
    try { return Boolean(key && localStorage.getItem(key) === 'true'); }
    catch { return false; }
  }, [key]);
  useEffect(() => {
    if (key && available !== undefined) {
      try { localStorage.setItem(key, String(available)); } catch { /* Optional width preference. */ }
    }
  }, [key, available]);
  return available ?? remembered;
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
  const checkWorkspace = canViewAnalytics && workspaceOverride === undefined;
  const { access, pending, uncertain } = useRecurringAccess(store, checkWorkspace);
  const width = useRecurringWidth(checkWorkspace ? account : null, pending || uncertain ? undefined : Boolean(access));
  const recurringWorkspace = canViewAnalytics && (workspaceOverride ?? (Boolean(access) && !uncertain));
  const reserve = canViewAnalytics && (workspaceOverride ?? width);
  const publication = useAnalyticsStore(analytics => analytics.publication);
  // A fan's report can be read without the publication of the whole account.
  const publicationStatus = useAnalyticsStore(analytics => analytics.publicationFailed ? 'renewing' : analytics.publicationStatus);
  const [selectedConversationId, setSelectedConversationId] = useState<string | null>(null);
  const conversations = useMemo(
    () => state.window ? state.conversations : sortConversations(state.conversations),
    [state.conversations, state.window],
  );
  const selected = requestedConversationId ?? selectedConversationId;
  const explicitSelection = state.window?.selected?.conversation_id === selected
    ? state.window.selected : conversations.find(conversation => conversation.conversation_id === selected);
  const selectedConversation = explicitSelection ?? (requestedConversationId === null ? conversations[0] : null) ?? null;
  const activeConversationId = selectedConversation?.conversation_id ?? null;
  const shown = isNarrow && !narrow.detailOpen ? null : activeConversationId;
  useEffect(() => {
    if (store === bridgeTransportStore) websocketService.setInboxWindow({ selected, shown });
  }, [selected, shown, store]);
  useEffect(() => () => {
    if (store === bridgeTransportStore) websocketService.setInboxWindow({ selected: null, shown: null, start: '00' });
  }, [store]);
  const messageState =
    activeConversationId === null ? null : state.messagePages[activeConversationId] ?? null;
  const hasSnapshot = state.viewRevision !== null;
  const interruption = useInterruption();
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
          state.projection.canonical_revision,
          state.projection.projected_revision,
          state.projection.projected_at ?? 'not-projected',
        ].join('|')
      : null;

  const loadPage = useCallback(
    async (mode: 'replace' | 'prepend') => {
      if (activeConversationId === null) return;
      const conversationId = activeConversationId;
      initialPageRequest.current?.controller.abort();
      const controller = new AbortController();
      initialPageRequest.current = { conversationId, controller };
      const { signal } = controller;
      const session = store.getState().session;
      let delay = 100;
      try {
        while (!signal.aborted && store.getState().session === session) {
          if (mode === 'replace') lastReplacementAttemptKey.current = pageRecoveryKey;
          const current = store.getState();
          const prior = current.messagePages[conversationId];
          const before = mode === 'prepend' ? prior?.olderCursor : null;
          const position = mode === 'replace' && prior?.reading && current.window?.generation
            ? { around: prior.reading.messageId, generation: current.window.generation } : {};
          const epoch = store.beginMessagePage(conversationId);
          try {
            const page = await messageApi.getPage({ before, ...position, conversationId, limit: 50, signal });
            if (signal.aborted || store.getState().session !== session) return;
            const result = store.applyMessagePage(page, mode, epoch);
            if (result === 'applied') return;
            if (result === 'invalid') throw new MessageApiError('Brain returned a mismatched message page.');
            throw new StaleMessageCursorError();
          } catch (error) {
            if (signal.aborted || store.getState().session !== session) return;
            if (error instanceof StaleMessageCursorError) mode = 'replace';
            else if (!(error instanceof TypeError || error instanceof MessageApiError && [408, 502, 503, 504].includes(error.status ?? 0))) {
              store.failMessagePage(conversationId, 'Messages couldn’t load. Try again.');
              return;
            }
            await new Promise<void>(resolve => {
              const timer = setTimeout(finish, delay);
              function finish() {
                clearTimeout(timer);
                signal.removeEventListener('abort', finish);
                resolve();
              }
              signal.addEventListener('abort', finish);
            });
            delay = Math.min(2000, delay * 2);
          }
        }
      } finally {
        if (initialPageRequest.current?.controller === controller) initialPageRequest.current = null;
      }
    },
    [activeConversationId, messageApi, pageRecoveryKey, store],
  );

  useEffect(() => {
    store.setActiveConversation?.(activeConversationId);
  }, [activeConversationId, store]);

  useEffect(() => () => {
    initialPageRequest.current?.controller.abort();
    initialPageRequest.current = null;
  }, [activeConversationId, state.session, store]);

  useEffect(() => {
    if (activeConversationId === null) return;
    if (messageState === null || messageState.status === 'idle' || (messageState.status === 'loading' && !initialPageRequest.current)
      || (messageState.status === 'error' && pageRecoveryKey !== null
      && lastReplacementAttemptKey.current !== pageRecoveryKey)) void loadPage('replace');
  }, [activeConversationId, loadPage, messageState, pageRecoveryKey]);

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

  const [marked, setMarked] = useState<MarkedMessage & { conversationId: string } | null>(null);
  const selectConversation = (conversationId: string) => {
    restoreListFocus.current = false;
    setMarked(null);
    if (onSelectConversation) onSelectConversation(conversationId);
    else setSelectedConversationId(conversationId);
    narrow.openDetail();
  };

  const closeNarrowDetail = () => {
    restoreListFocus.current = true;
    narrow.closeDetail();
  };

  const readingKey = JSON.stringify([account, (state.session ?? state.reconnectGrace?.session)?.bridge_session_id, activeConversationId, isNarrow, narrow.detailOpen]);
  const [layout, setLayout] = useState({ key: readingKey, column: reserve, fan: false, subject: null as string | null });
  if (layout.key !== readingKey) setLayout({ key: readingKey, column: reserve, fan: false, subject: null });
  const openSubject = useCallback((subject: string | null) => setLayout(previous => ({ ...previous, subject })), []);
  const showInChat = ({ location: { conversation_id: conversationId, message_id: messageId }, text, browser_span: span }: SavedWords) => {
    store.openMessage?.(conversationId, messageId, OPENED_MESSAGE_OFFSET);
    if (conversationId !== activeConversationId) selectConversation(conversationId);
    setMarked({ conversationId, messageId, span, words: span ? text.slice(span.start, span.end) : '' });
    setLayout(previous => ({ ...previous, fan: false }));
  };
  const hasSubjects = Boolean(layout.column && account && activeConversationId);
  // The open card has the button that closes it, and the chat header the one that opens it. The focus goes from one to the other.
  const cardButton = useRef<HTMLButtonElement>(null);
  const toggled = useRef(false);
  const toggleCard = () => {
    toggled.current = true;
    setLayout({ ...layout, column: !layout.column });
  };
  useLayoutEffect(() => {
    if (toggled.current) cardButton.current?.focus({ preventScroll: true });
    toggled.current = false;
  }, [hasSubjects]);
  const showSegments = reserve && !uncertain;
  const segments = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (isNarrow && !showSegments && (layout.fan || segments.current?.contains(document.activeElement))) {
      setLayout(previous => ({ ...previous, fan: false }));
      backButtonRef.current?.focus();
    }
  }, [isNarrow, layout.fan, showSegments]);
  const fanControl = canViewAnalytics && account && activeConversationId && (isNarrow ? (
    <ToggleButtonGroup ref={segments} size="small" exclusive value={layout.fan ? 'fan' : 'messages'} aria-label="Conversation view"
      sx={showSegments ? undefined : {
        visibility: 'hidden',
      }}
      onChange={(_, view) => { if (view) setLayout({ ...layout, column: true, fan: view === 'fan' }); }}>
      <ToggleButton value="messages">Messages</ToggleButton>
      <ToggleButton value="fan" sx={{ visibility: showSegments ? 'visible' : 'hidden' }}>Fan</ToggleButton>
    </ToggleButtonGroup>
  ) : !hasSubjects && (
    <Button ref={cardButton} size="small" startIcon={<ViewSidebarOutlinedIcon />} sx={{ visibility: recurringWorkspace ? 'visible' : 'hidden' }}
      onClick={toggleCard}>What you’ve talked about</Button>
  ));

  const insights = analyticsState !== undefined && (
    <ConversationInsightsPanel
      analyticsState={analyticsState}
      fanName={selectedConversation ? getConversationTitle(selectedConversation) : null}
      insight={conversationInsight}
      windowSource={analyticsWindowSource}
    />
  );

  const subjects = (recurringWorkspace || (checkWorkspace && (pending || uncertain))) && selectedConversation && account && activeConversationId
    ? <ConversationSubjectsPane key={readingKey} account={account} conversationId={activeConversationId} fan={getConversationTitle(selectedConversation)}
        baseline={recurringWorkspace ? publication : null} readiness={recurringWorkspace ? publicationStatus : 'pending'}
        close={!isNarrow && recurringWorkspace && <HideFanCard ref={cardButton} onClick={toggleCard} />}
        opened={layout.subject} onOpen={openSubject} onShowInChat={showInChat} />
    : <FanCard><Box role="status" sx={{ p: 1.25 }}><FanNote>It isn’t available for this account on this computer.</FanNote></Box></FanCard>;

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
      marked={marked?.conversationId === activeConversationId ? marked : null}
      onVisible={store.rememberMessage}
      onLatest={() => setMarked(null)}
      onLoadOlder={() => void loadPage('prepend')}
      onReloadLatest={() => { if (activeConversationId) store.clearMessagePage(activeConversationId); void loadPage('replace'); }}
      onRetry={() => void loadPage('replace')}
      fanControl={fanControl}
      fanView={isNarrow && layout.fan ? subjects : null}
    />
  );

  return (
    <InboxRoot>
      <Typography component="h1" variant="h4">
        Inbox
      </Typography>

      {/* Always mounted at its reserved size, so a notice arriving moves nothing below it. */}
      <Box data-reserved-region="issue-band" ref={notice} sx={{ flexShrink: 0, mb: 0.5 }}>
        <ReservedNotice
          id="inbox-notice" label="Inbox"
          status={startup ?? (issue?.severity === 'error' ? null : interruption)}
          notice={issue && (!interruption || issue.severity === 'error') ? { title: issue.title, body: issue.detail, severity: issue.severity } : null}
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
            '& [data-reading-viewport]': heldText,
          } : undefined}>
          {(!isNarrow || !narrow.detailOpen) && (
            <ChatListPane
              verified={messagesCurrent(state) && state.coverage.status === 'complete'}
              conversations={conversations}
              removals={state.removals}
              window={state.window}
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
