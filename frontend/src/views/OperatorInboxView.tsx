import ArrowBackRoundedIcon from '@mui/icons-material/ArrowBackRounded';
import ViewSidebarOutlinedIcon from '@mui/icons-material/ViewSidebarOutlined';
import {
  Box,
  Button,
  IconButton,
  styled,
  Typography,
  useMediaQuery,
} from '@mui/material';
import { keyframes } from '@mui/material/styles';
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
import { cardInChat, columnWidths, oneColumn } from '../components/inbox/inboxColumns';
import { getConversationTitle, inboxSelection, sortConversations } from '../components/inbox/inboxModel';
import type { MarkedMessage } from '../components/inbox/MessageBubble';
import { MessageStreamPane } from '../components/inbox/MessageStreamPane';
import type { SavedWords } from '../components/inbox/useSavedWords';
import { OnboardingEmptyActivity } from '../components/OnboardingEmptyActivity';
import { SetupPrompt } from '../components/SetupPrompt';
import { Covered } from '../components/ui/Covered';
import { ReservedNotice } from '../components/ui/ReservedRegion';
import { StartupCard, StateCard } from '../components/ui/StateCard';
import { VisuallyHidden } from '../components/ui/VisuallyHidden';
import { usePermissions } from '../hooks/usePermissions';
import { useRecurringAccess } from '../hooks/useRecurringReport';
import { useStartupMessage } from '../hooks/useStartupMessage';
import {
  messageApi as defaultMessageApi,
  MessageApiError,
  StaleMessageCursorError,
  type MessageApi,
} from '../services/messageApi';
import { isFailure, quitAndOpen } from '../services/startupCopy';
import { websocketService } from '../services/websocketService';
import { useAnalyticsStore } from '../store/analyticsStore';
import {
  bridgeTransportStore,
  isAway,
  isInterrupted,
  type BridgeTransportStore,
  type BridgeTransportState,
} from '../store/transportStore';
import { componentTokens, effectTokens } from '../theme';
import { collectionOn } from '../utils/dataReadiness';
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

const columnsOf = (columns: readonly (keyof typeof columnWidths)[]) =>
  columns.map((column) => `[${column}] ${columnWidths[column]}`).join(' ');
/** The chat has the whole height, or one half of it above the card. */
const rowsOf = (split: boolean) => split ? 'minmax(0, 1fr) minmax(0, 1fr)' : 'minmax(0, 1fr)';

const InboxGrid = styled(Box, {
  shouldForwardProp: (property) => !['$columns', '$split'].includes(property as string),
})<{ $columns: Parameters<typeof columnsOf>[0]; $split: boolean }>(({ theme, $columns, $split }) => ({
  columnGap: theme.spacing(2),
  display: 'grid',
  gridTemplateColumns: columnsOf($columns),
  gridTemplateRows: rowsOf($split),
  height: '100%',
  // Below this height the page scrolls, so both halves can still be read.
  minHeight: $split ? '26rem' : 0,
  overflow: 'hidden',
  '& > *': { gridRow: '1 / -1' },
}));

const detailEnter = keyframes`
  from {
    opacity: 0;
  }
  to {
    opacity: 1;
  }
`;

const Detail = styled(Box)({
  animation: `${detailEnter} ${effectTokens.motion.duration.spatial} ${effectTokens.motion.easing.enter} both`,
  display: 'grid',
  gridTemplateColumns: columnsOf(['chat']),
  minHeight: 0,
  '@media (prefers-reduced-motion: reduce)': {
    animation: 'none',
  },
});

// An opened message leaves room for the date above it.
const OPENED_MESSAGE_OFFSET = 96;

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
  if (state.coverage.phase !== 'complete' && state.coverage.phase !== 'repairing') {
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
    | 'messagePages'
    | 'messagesVerified'
    | 'presence'
    | 'projection'
    | 'protocolError'
    | 'readModelState'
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
    | 'browser'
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
  const { conversation, message } = inboxSelection(searchParams);
  return <Inbox {...props} requestedConversationId={conversation} requestedMessageId={message}
    onSelectConversation={(conversationId) => {
      if (conversation === conversationId && !message) return;
      const next = new URLSearchParams(searchParams);
      next.set('conversation', conversationId);
      next.delete('message');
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
  requestedMessageId = null,
  onSelectConversation,
}: OperatorInboxViewProps & {
  requestedConversationId?: string | null;
  requestedMessageId?: string | null;
  onSelectConversation?: (conversationId: string) => void;
}) {
  const isNarrow = useMediaQuery(oneColumn);
  // The card and the chat share one column, and the open card stands below the messages.
  const isShared = useMediaQuery(cardInChat);
  // A narrow window shows the list or the opened conversation. It stays opened at every width until the creator goes back.
  const [detailOpen, setDetailOpen] = useState(false);
  const state = useSyncExternalStore(store.subscribe, store.getState, store.getState);
  const interrupted = isInterrupted(state);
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
  const listOnly = isNarrow && (!detailOpen || activeConversationId === null);
  const shown = listOnly ? null : activeConversationId;
  useEffect(() => {
    if (store === bridgeTransportStore) websocketService.setInboxWindow({ selected, shown });
  }, [selected, shown, store]);
  useEffect(() => () => {
    if (store === bridgeTransportStore) websocketService.setInboxWindow({ selected: null, shown: null, start: '00' });
  }, [store]);
  const messageState =
    activeConversationId === null ? null : state.messagePages[activeConversationId] ?? null;
  const hasSnapshot = state.viewRevision !== null;
  const opening = useStartupMessage('inbox');
  const issue = getIssue(state, Boolean(opening));
  const startup = issue ? null : opening;
  const failedStart = startup && isFailure(startup) ? startup : null;
  const showSetup = hasSnapshot && setupIncomplete(state.coverage) && conversations.length === 0;
  // The first records have arrived, and their conversations are still being prepared.
  const preparing = conversations.length === 0 && state.projection.status === 'pending' && state.projection.projected_revision === 0;
  const connection = extensionConnection(state.agent);
  const collecting = collectionOn(state.agent?.browser);
  const pane = issue?.severity === 'error' ? 'failed' : startup && (!hasSnapshot || showSetup) ? failedStart ? 'failed' : 'opening'
    : !hasSnapshot && issue && issue.severity !== 'info' ? 'failed'
    : !hasSnapshot || preparing ? 'loading' : showSetup ? 'setup' : 'ready';
  const isOnline =
    state.connection === 'connected' &&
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
  const failureRef = useRef<HTMLDivElement>(null);
  // Where the focus is in the inbox: on the card or the control that shows it, or elsewhere.
  const focusedAt = useRef<'card' | 'elsewhere' | null>(null);
  useLayoutEffect(() => {
    if (pane === 'failed' && focusedAt.current) {
      focusedAt.current = null;
      failureRef.current?.focus();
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
        // Without a connection nothing is asked. The next snapshot starts the read again.
        while (!signal.aborted && store.getState().session === session && !isAway(store.getState())) {
          if (mode === 'replace') lastReplacementAttemptKey.current = pageRecoveryKey;
          const current = store.getState();
          const prior = current.messagePages[conversationId];
          const before = mode === 'prepend' ? prior?.olderCursor : null;
          const position = mode === 'replace' && prior?.reading && current.window?.generation
            ? { around: prior.reading.messageId, generation: current.window.generation } : {};
          const epoch = store.beginMessagePage(conversationId);
          try {
            const page = await messageApi.getPage({ before, ...position, conversationId, limit: 50, signal });
            if (signal.aborted || store.getState().session !== session || isAway(store.getState())) return;
            const result = store.applyMessagePage(page, mode, epoch);
            if (result === 'applied') return;
            if (result === 'invalid') throw new MessageApiError('Brain returned a mismatched message page.');
            throw new StaleMessageCursorError();
          } catch (error) {
            if (signal.aborted || store.getState().session !== session || isAway(store.getState())) return;
            if (error instanceof StaleMessageCursorError) mode = 'replace';
            else if (!(error instanceof TypeError || error instanceof MessageApiError && [408, 502, 503, 504].includes(error.status ?? 0))) {
              store.failMessagePage(conversationId, 'Messages couldn’t load.');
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

  const [marked, setMarked] = useState<MarkedMessage & { conversationId: string } | null>(null);
  useEffect(() => {
    store.setActiveConversation?.(activeConversationId);
  }, [activeConversationId, store]);

  useEffect(() => () => {
    initialPageRequest.current?.controller.abort();
    initialPageRequest.current = null;
  }, [activeConversationId, requestedMessageId, state.session, store]);

  useEffect(() => {
    if (!activeConversationId || !requestedMessageId) return;
    store.openMessage?.(activeConversationId, requestedMessageId, OPENED_MESSAGE_OFFSET);
    setMarked({ conversationId: activeConversationId, messageId: requestedMessageId, span: null, words: '' });
  }, [activeConversationId, requestedMessageId, store]);

  useEffect(() => {
    if (activeConversationId === null) return;
    if (messageState === null || messageState.status === 'idle' || (messageState.status === 'loading' && !initialPageRequest.current)
      || (messageState.status === 'error' && pageRecoveryKey !== null
      && lastReplacementAttemptKey.current !== pageRecoveryKey)) void loadPage('replace');
  }, [activeConversationId, loadPage, messageState, pageRecoveryKey]);

  const selectedRow = () => inboxGridRef.current?.querySelector<HTMLElement>('[aria-current="true"]');
  // Focus follows the creator into a conversation on a narrow window, and back to the list.
  useEffect(() => {
    if (detailOpen) {
      backButtonRef.current?.focus();
      return;
    }
    if (restoreListFocus.current) {
      restoreListFocus.current = false;
      selectedRow()?.focus();
    }
  }, [detailOpen]);

  useEffect(() => {
    if (requestedConversationId && activeConversationId === requestedConversationId) setDetailOpen(true);
  }, [requestedConversationId, activeConversationId]);

  const selectConversation = (conversationId: string) => {
    restoreListFocus.current = false;
    setMarked(null);
    if (onSelectConversation) onSelectConversation(conversationId);
    else setSelectedConversationId(conversationId);
    setDetailOpen(true);
  };

  // A new conversation starts a new reading. Off line, going back to the list keeps the only copy of the card.
  const readingKey = JSON.stringify([account, state.session?.bridge_session_id, activeConversationId]);
  const newReading = { key: readingKey, column: reserve, fan: false, seen: false, subject: null as string | null };
  const [layout, setLayout] = useState(newReading);
  const hasSubjects = Boolean((layout.column || interrupted && layout.seen) && account && activeConversationId);
  const cardShown = hasSubjects && layout.column && (!isShared || layout.fan);
  if (layout.key !== readingKey) setLayout(newReading);
  // A card that was shown stays mounted. A window that takes its column away starts with the messages alone.
  else if (cardShown && (!layout.seen || !isShared && layout.fan)) setLayout({ ...layout, seen: true, fan: isShared });

  const closeNarrowDetail = () => {
    restoreListFocus.current = true;
    setDetailOpen(false);
    if (!interrupted) setLayout(newReading);
  };
  const openSubject = useCallback((subject: string | null) => setLayout(previous => ({ ...previous, subject })), []);
  const showInChat = ({ location: { conversation_id: conversationId, message_id: messageId }, text, browser_span: span }: SavedWords) => {
    store.openMessage?.(conversationId, messageId, OPENED_MESSAGE_OFFSET);
    if (conversationId !== activeConversationId) selectConversation(conversationId);
    setMarked({ conversationId, messageId, span, words: span ? text.slice(span.start, span.end) : '' });
    setLayout(previous => ({ ...previous, fan: false }));
  };
  // The open card has the button that closes it, and the chat header the one that opens it. The focus goes from one to the other.
  const cardButton = useRef<HTMLButtonElement>(null);
  const cardRef = useRef<HTMLDivElement>(null);
  const toggled = useRef(false);
  const toggleCard = () => {
    toggled.current = true;
    setLayout(isShared ? { ...layout, column: true, fan: !layout.fan } : { ...layout, column: !layout.column });
  };
  useLayoutEffect(() => {
    if (toggled.current) cardButton.current?.focus();
    toggled.current = false;
  }, [cardShown]);
  const mayOpenBelow = reserve && !uncertain;
  useLayoutEffect(() => {
    if (!isShared || mayOpenBelow) return;
    if (layout.fan) setLayout(previous => ({ ...previous, fan: false }));
    if (focusedAt.current === 'card') (backButtonRef.current ?? selectedRow())?.focus();
  }, [isShared, layout.fan, mayOpenBelow]);
  // A new width can take the focused control away. The focus goes to the one in its place.
  useLayoutEffect(() => {
    const { activeElement } = document;
    if (!focusedAt.current || (activeElement !== document.body && !activeElement?.closest('[hidden]'))) return;
    for (const control of [focusedAt.current === 'card' && cardButton.current, backButtonRef.current, selectedRow()]) {
      if (!control) continue;
      control.focus({ preventScroll: true });
      if (document.activeElement === control) return;
    }
  }, [isNarrow, isShared]);
  // Above the open card, the button keeps its place, so the name beside it doesn't wrap anew.
  const fanControl = canViewAnalytics && account && activeConversationId && (isShared || !cardShown) && (
    // The words end at the edge of the header, and the button at the edge of the one that closes the card.
    <Button ref={cardShown ? undefined : cardButton} size="small" startIcon={<ViewSidebarOutlinedIcon />} aria-label="What you’ve talked about"
      sx={{ pr: 1, mr: -1, flex: 'none', visibility: !cardShown && (isShared ? mayOpenBelow : recurringWorkspace) ? 'visible' : 'hidden' }}
      disabled={interrupted && !layout.seen} onClick={toggleCard}>{isShared ? 'Talked about' : 'What you’ve talked about'}</Button>
  );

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
        close={cardShown && (isShared || recurringWorkspace) && <HideFanCard ref={cardButton} onClick={toggleCard} />}
        opened={layout.subject} onOpen={openSubject} onShowInChat={showInChat} />
    : <FanCard><Box role="status" sx={{ p: 1.25 }}><FanNote>It isn’t available for this account on this computer.</FanNote></Box></FanCard>;

  const cardBeside = cardShown && !isShared;
  const cardBelow = cardShown && isShared;
  // One card for every width. It stands in its column, or below the messages as one surface with them.
  const card = hasSubjects && (cardShown || layout.seen) && (
    <Box ref={cardRef} data-reserved-region="inbox-insights" hidden={!cardShown} sx={theme => ({ minWidth: 0, minHeight: 0,
      display: cardShown ? 'flex' : 'none', flexDirection: 'column', gap: 2,
      ...(isShared ? {
        gridColumn: 'chat', gridRow: '2', overflow: 'hidden', borderTop: `1px solid ${theme.vars.palette.divider}`,
        borderRadius: `0 0 ${componentTokens.MuiPaper.borderRadius}px ${componentTokens.MuiPaper.borderRadius}px`,
      } : {
        gridColumn: 'card', gridRow: '1 / -1', overflowY: 'auto',
        '& > section': theme.effects.cardBorder(theme),
        '& > [role=complementary]': { height: 'auto', overflow: 'visible' },
      }) })}>
      {subjects}
      {cardBeside && insights}
    </Box>
  );

  const chatNotice = !listOnly && messageState?.status === 'ready' && messageState.conversationCoverage.status !== 'complete'
    ? { title: 'This chat may be missing messages.', body: '', severity: 'info' as const } : null;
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
      back={isNarrow && (
        <IconButton ref={backButtonRef} aria-label="Back to conversations" color="inherit" onClick={closeNarrowDetail} sx={{ ml: -1, flex: 'none' }}>
          <ArrowBackRoundedIcon />
        </IconButton>
      )}
      fanControl={fanControl}
      cardBelow={cardBelow}
    />
  );

  return (
    <InboxRoot>
      {/* In a narrow window, the messages of an open chat get the room, also while something else stands in their place. */}
      {isNarrow && !listOnly ? <VisuallyHidden as="h1">Inbox</VisuallyHidden>
        : <Typography component="h1" variant="h4">Inbox</Typography>}

      {/* Always mounted at its reserved size, so a notice arriving moves nothing below it. */}
      <Box data-reserved-region="issue-band" sx={{ flexShrink: 0, mb: 0.5 }}>
        <ReservedNotice
          id="inbox-notice" label="Inbox"
          status={failedStart ? null : startup}
          notice={issue && pane !== 'failed' ? { title: issue.title, body: issue.detail, severity: issue.severity }
            : pane === 'ready' ? chatNotice : null}
        />
      </Box>

      <Box data-reserved-region="inbox-content" data-region-role="scroll" sx={{ display: 'flex', flexDirection: 'column', flex: 1, minHeight: 0, overflowY: 'auto', scrollbarGutter: 'stable' }}>
      {pane === 'opening' ? null : pane === 'failed' ? (
        issue ? <StateCard ref={failureRef} title={issue.title} body={issue.detail} />
          : failedStart && <StartupCard ref={failureRef} message={failedStart} />
      ) : pane === 'setup' ? (
        connection === 'connected' ? <OnboardingEmptyActivity shows="Conversations" waitingForMessages={collecting} collectionOn={collecting} />
          : connection === 'unknown' ? null : <SetupPrompt title="Set up your browser to see your conversations" />
      ) : (
        <Covered fill cover={failedStart && <StartupCard message={failedStart} />}>
          <InboxGrid ref={inboxGridRef}
            onFocusCapture={({ target }) => {
              focusedAt.current = [cardRef, cardButton].some(({ current }) => current?.contains(target)) ? 'card' : 'elsewhere';
            }}
            onBlurCapture={() => { focusedAt.current = null; }} aria-busy={pane === 'loading' || Boolean(startup)}
            $columns={isNarrow ? ['chat'] : cardBeside || insights ? ['list', 'chat', 'card'] : ['list', 'chat']}
            $split={cardBelow && !listOnly}
            sx={startup ? {
              // Keep a focused control in place while hiding the previous reading areas.
              '&:not(:focus-within), &:not(:focus-within) *': { visibility: 'hidden' },
              '& [data-reading-viewport]': heldText,
            } : undefined}>
            {(listOnly || !isNarrow) && (
              <ChatListPane
                verified={Boolean(state.messagesVerified) && state.coverage.status === 'complete'}
                conversations={conversations}
                removals={state.removals}
                window={state.window}
                isLoading={pane === 'loading'}
                canSelectConversation={interrupted ? id => id === activeConversationId ||
                  !layout.seen && state.messagePages[id]?.status === 'ready' : undefined}
                onSelectConversation={selectConversation}
                selectedConversationId={activeConversationId}
              />
            )}
            {/* One chat and one card for every width, so a window that gets narrow or wide keeps what is read. */}
            {(!listOnly || interrupted && layout.seen) && (
              <Detail hidden={listOnly} sx={listOnly ? { display: 'none' } : isNarrow ? { gridTemplateRows: rowsOf(cardBelow) } : { display: 'contents' }}>
                {stream}
                {card}
                {isNarrow && !layout.fan && insights}
              </Detail>
            )}
            {!isNarrow && !cardBeside && insights}
          </InboxGrid>
        </Covered>
      )}
      </Box>
    </InboxRoot>
  );
}
