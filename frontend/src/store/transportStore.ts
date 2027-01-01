import type {
  AgentStatePayload,
  CatchupFreshness,
  AnalyticsView,
  CompanionStatePayload,
  BridgeSessionPayload,
  ConversationCoverage,
  ConversationRecord,
  ConversationSummary,
  HistoricalCoverage,
  LiveFreshness,
  MessagePageResponse,
  MessageView,
  PresenceStatePayload,
  ProjectionState,
  ProtocolErrorPayload,
  StateChange,
  StateDeltaPayload,
  StateSnapshotPayload,
  SystemStatePayload,
} from '../protocol';
import { removedAfter } from '../services/startupReadiness';
import { connectionGrace, createConnectionGrace } from '../utils/connectionGrace';
import { coverageProgressPercent, messagesCurrent } from '../utils/dataReadiness';
import type { ReadFailure } from '../utils/failure';

export type BridgeConnectionState =
  | 'idle'
  | 'connecting'
  | 'handshaking'
  | 'connected'
  | 'reconnecting'
  | 'disconnected'
  | 'error';

export type ReadModelState = 'empty' | 'loading' | 'realtime' | 'resyncing' | 'degraded';
export type MessagePageStatus = 'idle' | 'loading' | 'ready' | 'error';

export const DEFAULT_MESSAGE_PAGE_SIZE = 50;
export const MAX_ACTIVE_MESSAGE_PAGES = 20;
export const MAX_INACTIVE_MESSAGE_PAGES = 2;
export const MAX_INACTIVE_CACHED_CONVERSATIONS = 5;
export const MAX_CACHED_CONVERSATIONS = MAX_INACTIVE_CACHED_CONVERSATIONS + 1;
export const MAX_CACHED_MESSAGES_PER_CONVERSATION =
  DEFAULT_MESSAGE_PAGE_SIZE * MAX_ACTIVE_MESSAGE_PAGES;

export interface SnapshotProgress {
  phase: HistoricalCoverage['phase'];
  discoveredConversations: number | null;
  completeConversations: number;
  partialConversations: number;
  percentage: number | null;
}

export interface ConversationMessageState {
  items: MessageView[];
  olderCursor: string | null;
  reading?: { messageId: string; pixelOffset: number };
  /** The number of removals that the messages reflect. */
  removals?: number;
  hasOlderStoredItems: boolean;
  hasNewerUncachedItems: boolean;
  conversationCoverage: ConversationCoverage;
  projection: ProjectionState | null;
  projectionGeneration: string | null;
  readRevision: number | null;
  generatedAt: string | null;
  status: MessagePageStatus;
  /** What follows the read that failed. One that the app repeats stays until it brings the messages. */
  failure: ReadFailure | null;
  /** The last read of earlier messages failed. The messages shown don't depend on it. */
  earlier?: ReadFailure | null;
}

export interface BridgeTransportState {
  connection: BridgeConnectionState;
  /** The first seconds without a connection, in which the header stays quiet. */
  reconnectGrace?: true;
  creatorAccountId: string | null;
  /** Whose data is shown. It outlives its connection, up to the end of the sign-in. */
  session: BridgeSessionPayload | null;
  bindingRevision?: number;
  readModelState: ReadModelState;
  viewRevision: number | null;
  dataRevision?: number;
  /** The number of removals before the list was read. */
  removals?: number;
  window?: StateSnapshotPayload['window'];
  conversations: ConversationSummary[];
  analytics: AnalyticsView | null;
  coverage: HistoricalCoverage;
  projection: ProjectionState;
  liveFreshness: LiveFreshness;
  /** Whether the messages shown are current. A lost connection leaves the answer until the next snapshot. */
  messagesVerified?: boolean;
  catchupFreshness: CatchupFreshness | null;
  snapshotProgress: SnapshotProgress;
  messagePages: Readonly<Record<string, ConversationMessageState>>;
  presence: PresenceStatePayload | null;
  agent: AgentStatePayload | null;
  system: SystemStatePayload | null;
  storage?: SystemStatePayload['storage'];
  publications?: SystemStatePayload['publications'];
  companion: CompanionStatePayload | null;
  protocolError: (ProtocolErrorPayload & { since?: number }) | null;
}

export type TransportListener = (changes?: readonly StateChange[]) => void;

export interface BridgeTransportStore {
  getState(): Readonly<BridgeTransportState>;
  subscribe(listener: TransportListener): () => void;
  bindAccount(accountId: string): void;
  setConnection(connection: BridgeConnectionState): void;
  /** `heardAt` is when the program said how long the sign-in lasts. */
  acceptSession(session: BridgeSessionPayload, heardAt?: number): void;
  applySnapshot(snapshot: StateSnapshotPayload): boolean;
  applyDelta(delta: StateDeltaPayload<true>): 'applied' | 'duplicate' | 'gap' | 'invalid';
  beginResync(companion?: CompanionStatePayload): void;
  setActiveConversation(conversationId: string | null): void;
  rememberMessage(conversationId: string, messageId?: string, pixelOffset?: number): void;
  /** Moves a conversation to one of its messages, which loads the page around it when needed. */
  openMessage(conversationId: string, messageId: string, pixelOffset: number): void;
  beginMessagePage(conversationId: string): number;
  applyMessagePage(
    page: MessagePageResponse,
    mode?: 'replace' | 'prepend',
    expectedProjectionEpoch?: number,
  ): 'applied' | 'stale' | 'invalid';
  failMessagePage(conversationId: string, failure: ReadFailure, mode?: 'replace' | 'prepend'): void;
  clearMessagePage(conversationId: string): void;
  clearMessageCache(): void;
  setPresence(presence: PresenceStatePayload): void;
  expirePresence(expectedExpiresAt: string): void;
  setAgent(agent: AgentStatePayload): void;
  setSystem(system: SystemStatePayload): void;
  setCompanion(companion: CompanionStatePayload): void;
  setProtocolError(error: ProtocolErrorPayload): void;
  markDisconnected(holdStatus?: boolean): void;
  reset(): void;
}

export const UNKNOWN_COVERAGE: HistoricalCoverage = {
  status: 'unknown',
  phase: 'not_started',
  generation_id: null,
  as_of: null,
  discovered_conversations: null,
  complete_conversations: 0,
  complete_as_of: null,
  reason: null,
};

export const PENDING_PROJECTION: ProjectionState = {
  status: 'pending',
  canonical_revision: 0,
  projected_revision: 0,
  projected_at: null,
  reason: null,
};

export const UNKNOWN_LIVE_FRESHNESS: LiveFreshness = {
  status: 'unknown',
  last_observed_at: null,
  last_committed_at: null,
  expires_at: null,
  pending_count: null,
  reason: null,
};

type Connection = Pick<BridgeTransportState, 'session' | 'connection' | 'readModelState'>;
/** The messages of this connection are here, so what is told after them is new. */
export const isLive = ({ connection, readModelState }: Connection) => connection === 'connected' && readModelState === 'realtime';
/** The connection is lost or did not come. What is shown stays, and nothing is read before the program is back. */
export const isAway = ({ session, connection }: Pick<Connection, 'session' | 'connection'>) =>
  connection === 'reconnecting' || session !== null && connection !== 'connected';
/** The header warns of it by now. Until the program is back, nothing can be changed. */
export const isInterrupted = (state: Pick<Connection, 'session' | 'connection'> & Pick<BridgeTransportState, 'reconnectGrace'>) =>
  isAway(state) && !state.reconnectGrace;

export function conversationLatestMessage(
  conversation: ConversationRecord,
): MessageView | null {
  return conversation.latest_message;
}

function cloneCoverage(coverage: ConversationCoverage): ConversationCoverage {
  return { ...coverage };
}

function cloneAnalytics(analytics: AnalyticsView): AnalyticsView {
  return Object.fromEntries(
    Object.entries(analytics).map(([name, metric]) => [
      name,
      {
        ...metric,
        observed_range: { ...metric.observed_range },
        complete_range: metric.complete_range ? { ...metric.complete_range } : null,
      },
    ]),
  ) as unknown as AnalyticsView;
}

function cloneConversation(conversation: ConversationRecord): ConversationRecord {
  return {
    ...conversation,
    coverage: cloneCoverage(conversation.coverage),
    latest_message: conversation.latest_message ? { ...conversation.latest_message } : null,
  };
}

function validConversations(conversations: readonly ConversationRecord[]): boolean {
  const conversationIds = new Set<string>();
  for (const conversation of conversations) {
    if (conversationIds.has(conversation.conversation_id)) return false;
    conversationIds.add(conversation.conversation_id);
  }
  return true;
}

function progress(coverage: HistoricalCoverage): SnapshotProgress {
  const discovered = coverage.discovered_conversations;
  const percentage = coverageProgressPercent(coverage);
  return {
    phase: coverage.phase,
    discoveredConversations: discovered,
    completeConversations: coverage.complete_conversations,
    partialConversations:
      coverage.discovered_conversations === null
        ? 0
        : Math.max(0, coverage.discovered_conversations - coverage.complete_conversations),
    percentage,
  };
}

function unknownConversationCoverage(): ConversationCoverage {
  return {
    status: 'unknown',
    boundary: null,
    earliest_available_at: null,
    latest_acquired_at: null,
    data_as_of: null,
    reason_code: 'message_page_not_loaded',
  };
}

function emptyMessagePage(coverage = unknownConversationCoverage()): ConversationMessageState {
  return {
    items: [],
    olderCursor: null,
    hasOlderStoredItems: false,
    hasNewerUncachedItems: false,
    conversationCoverage: cloneCoverage(coverage),
    projection: null,
    projectionGeneration: null,
    readRevision: null,
    generatedAt: null,
    status: 'idle',
    failure: null,
  };
}

const repeating = (page: ConversationMessageState) => page.failure?.recovery === 'repeats' ? page.failure : null;

function initialState(): BridgeTransportState {
  const coverage = { ...UNKNOWN_COVERAGE };
  return {
    connection: 'idle',
    creatorAccountId: null,
    session: null,
    readModelState: 'empty',
    viewRevision: null,
    conversations: [],
    analytics: null,
    coverage,
    projection: { ...PENDING_PROJECTION },
    liveFreshness: { ...UNKNOWN_LIVE_FRESHNESS },
    catchupFreshness: null,
    snapshotProgress: progress(coverage),
    messagePages: {},
    presence: null,
    agent: null,
    system: null,
    companion: null,
    protocolError: null,
  };
}

function sortMessages(messages: MessageView[]): MessageView[] {
  return messages.sort(
    (left, right) =>
      Date.parse(left.sent_at) - Date.parse(right.sent_at) ||
      left.message_id.localeCompare(right.message_id),
  );
}

export function createBridgeTransportStore(grace = createConnectionGrace()): BridgeTransportStore {
  let state = initialState();
  let messageCacheOrder: string[] = [];
  // Scrolling does not replace a place that is still being opened.
  let reading: { conversationId: string; messageId: string; pixelOffset: number; opening?: boolean } | undefined;
  let activeConversationId: string | null = null;
  let messageProjectionEpoch = 0;
  const listeners = new Set<TransportListener>();

  let established = false;
  let expiry: ReturnType<typeof setTimeout> | undefined;
  // The end of the sign-in on the clock of this page. The program can run on another device.
  let endsAt = Infinity;
  let ending: ReturnType<typeof setTimeout> | undefined;
  // A computer that sleeps stops its timers, so every change and the return to the page check the clock too.
  const checkEnd = () => {
    clearTimeout(ending);
    const left = endsAt - Date.now();
    if (left <= 0) {
      store.setProtocolError({ code: 'unauthorized', fatal: true, retryable: false, related_message_id: null, detail: 'Session ended' });
      return true;
    }
    if (left < Infinity) ending = setTimeout(checkEnd, Math.min(2147483647, left));
    return false;
  };
  globalThis.addEventListener?.('focus', checkEnd);
  globalThis.document?.addEventListener('visibilitychange', checkEnd);

  const publish = (patch: Partial<BridgeTransportState>, changes?: readonly StateChange[]) => {
    if (Date.now() >= endsAt && checkEnd()) return;
    state = { ...state, ...patch };
    if (state.viewRevision === null || !isAway(state) && state.readModelState !== 'loading') state.messagesVerified = messagesCurrent(state);
    if (patch.liveFreshness) {
      clearTimeout(expiry);
      const live = patch.liveFreshness;
      if (live.status === 'current' && live.expires_at) {
        expiry = setTimeout(() => {
          if (state.liveFreshness === live) publish({ liveFreshness: { ...live, status: 'delayed' } });
        }, Math.min(2147483647, Math.max(0, Date.parse(live.expires_at) - Date.now())));
      }
    }
    // A first start has nothing to miss until an attempt to connect has failed.
    const first = state.viewRevision === null && (grace.getSnapshot() === 'connected' ? state.connection !== 'reconnecting' : state.connection === 'connected');
    if (first || state.protocolError?.fatal) { established = false; grace.dispose(); }
    else if (state.connection !== 'connected') grace.observe(false, true);
    else if (state.readModelState === 'realtime' && state.agent) {
      const lost = state.agent.status !== 'connected' || state.catchupFreshness?.reason === 'extension_offline';
      if (!lost) established = true;
      grace.observe(!lost, established || grace.getSnapshot() !== 'connected');
    } else if (!state.reconnectGrace) grace.dispose();
    listeners.forEach((listener) => listener(changes));
  };

  grace.subscribe(() => {
    if (grace.getSnapshot() === 'interrupted' && state.reconnectGrace) publish({ reconnectGrace: undefined });
  });

  const assertAccount = (accountId: string) => {
    if (state.creatorAccountId !== accountId) {
      throw new Error('Message account conflicts with the active Bridge binding');
    }
  };

  const conversationOf = (conversationId: string) => state.window?.selected?.conversation_id === conversationId
    ? state.window.selected : state.conversations.find(item => item.conversation_id === conversationId);

  const placeIn = (conversationId: string) => reading?.conversationId === conversationId
    ? { messageId: reading.messageId, pixelOffset: reading.pixelOffset } : undefined;

  // The open conversation stays on screen, marked by a null projection, until its replacement.
  const awaitPage = (conversationId: string, page: ConversationMessageState): ConversationMessageState =>
    ({ ...page, projection: null, projectionGeneration: null, status: 'idle', failure: repeating(page), reading: placeIn(conversationId) });

  const messageLimit = (conversationId: string) =>
    DEFAULT_MESSAGE_PAGE_SIZE *
    (conversationId === activeConversationId
      ? MAX_ACTIVE_MESSAGE_PAGES
      : MAX_INACTIVE_MESSAGE_PAGES);

  const trimPage = (
    conversationId: string,
    page: ConversationMessageState,
  ): ConversationMessageState => {
    const limit = messageLimit(conversationId);
    if (page.items.length <= limit) return page;
    return {
      ...page,
      items: page.items.slice(-limit),
      hasOlderStoredItems: true,
    };
  };

  const publishMessagePage = (conversationId: string, page: ConversationMessageState) => {
    messageCacheOrder = messageCacheOrder.filter((id) => id !== conversationId);
    messageCacheOrder.push(conversationId);
    const pages = { ...state.messagePages, [conversationId]: trimPage(conversationId, page) };
    const inactiveIds = () =>
      messageCacheOrder.filter((id) => id !== activeConversationId);
    while (inactiveIds().length > MAX_INACTIVE_CACHED_CONVERSATIONS) {
      const evicted = inactiveIds()[0];
      if (evicted !== undefined) delete pages[evicted];
      messageCacheOrder = messageCacheOrder.filter((id) => id !== evicted);
    }
    publish({ messagePages: pages });
  };

  const forget = () => {
    clearTimeout(expiry);
    clearTimeout(ending);
    endsAt = Infinity;
    state = initialState();
    messageCacheOrder = [];
    reading = undefined;
    activeConversationId = null;
    messageProjectionEpoch += 1;
  };

  const store: BridgeTransportStore = {
    getState: () => state,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    bindAccount(accountId) {
      if (state.creatorAccountId !== accountId) forget();
      publish({
        creatorAccountId: accountId,
        connection: 'connecting',
        readModelState: 'loading',
      });
    },
    setConnection(connection) {
      publish({ connection });
    },
    acceptSession(session, heardAt = Date.now()) {
      assertAccount(session.creator_account_id);
      // The same page and sign-in keeps what it shows until the next snapshot.
      const returning = session.binding === state.session?.binding
        && session.bridge_session_id === state.session?.bridge_session_id;
      const end = heardAt + 1000 * (session.session_remaining_seconds ?? Infinity);
      // One sign-in has one end, so an answer that comes late never moves it.
      endsAt = session.binding && session.binding === state.session?.binding ? Math.min(endsAt, end) : end;
      if (checkEnd()) return;
      if (session.binding) {
        messageProjectionEpoch += 1;
        if (!returning) messageCacheOrder = [];
      }
      publish({
        ...(session.binding && !returning && { ...initialState(), creatorAccountId: session.creator_account_id,
          dataRevision: undefined, removals: undefined, window: undefined, reconnectGrace: undefined,
          storage: undefined, publications: undefined }),
        ...(session.binding && { bindingRevision: (state.bindingRevision ?? 0) + 1 }),
        session,
        companion: null,
        catchupFreshness: null,
        // The next frames bring it. Until then the extension's last state stays.
        ...(!returning && { agent: null }),
        connection: 'connected',
        readModelState: 'loading',
        protocolError: null,
      });
    },
    applySnapshot(snapshot) {
      assertAccount(snapshot.creator_account_id);
      const window = snapshot.window;
      if (snapshot.conversations.length > 50 || window && (window.total < snapshot.conversations.length
        || window.unread > window.total)) return false;
      if (!validConversations(snapshot.conversations)) return false;

      const coverage = { ...snapshot.coverage };
      const projection = { ...snapshot.projection };
      const liveFreshness = { ...snapshot.live_freshness };
      const catchupFreshness = snapshot.catchup_freshness ? { ...snapshot.catchup_freshness } : null;
      const conversations = snapshot.conversations.map(cloneConversation);
      const byId = new Map(conversations.map(chat => [chat.conversation_id, chat]));
      const messagePages: Record<string, ConversationMessageState> = {};
      if (window?.selected) byId.set(window.selected.conversation_id, window.selected);
      const sameProjectionActivation = window
        ? window.generation !== null && window.generation === state.window?.generation
        : state.viewRevision === snapshot.view_revision && state.projection.projected_revision === projection.projected_revision;

      const { removals } = snapshot;
      const removal = removals !== state.removals;
      const removed = removedAfter(state.removals, snapshot);
      // A page that is still on its way can be from before the removal.
      if (!sameProjectionActivation || removal) messageProjectionEpoch += 1;

      for (const [conversationId, kept] of Object.entries(state.messagePages)) {
        const chat = byId.get(conversationId);
        if (!chat) continue;
        // Without names, a removal can concern every conversation.
        const lost = !removed || conversationId in removed;
        // Messages that waited for their replacement before still do.
        // A refusal or its recovery can arrive without replacing the cached messages.
        const updated = kept.conversationCoverage.reason_code !== chat.coverage.reason_code
          || kept.conversationCoverage.status !== chat.coverage.status || kept.conversationCoverage.boundary !== chat.coverage.boundary;
        const page = updated || removal && !lost && kept.removals === state.removals
          ? { ...kept, conversationCoverage: cloneCoverage(chat.coverage),
            ...(removal && !lost && kept.removals === state.removals && { removals }) } : kept;
        if (
          sameProjectionActivation && !lost &&
          (page.projection?.projected_revision === projection.projected_revision ||
            (page.status === 'loading' && page.projection === null &&
              state.projection.projected_revision === projection.projected_revision))
        ) {
          messagePages[conversationId] = page;
        } else if (conversationId === activeConversationId) {
          messagePages[conversationId] = awaitPage(conversationId, page);
        }
      }
      if (reading && window?.generation && byId.has(reading.conversationId) && !messagePages[reading.conversationId]) {
        messagePages[reading.conversationId] = { ...emptyMessagePage(), reading: placeIn(reading.conversationId) };
      }
      messageCacheOrder = messageCacheOrder.filter((id) => id in messagePages);

      publish({
        conversations,
        reconnectGrace: undefined,
        analytics: cloneAnalytics(snapshot.analytics),
        coverage,
        projection,
        liveFreshness,
        catchupFreshness,
        snapshotProgress: progress(coverage),
        messagePages,
        viewRevision: snapshot.view_revision,
        window,
        removals,
        dataRevision: window?.revision ?? snapshot.view_revision,
        readModelState: 'realtime',
      });
      return true;
    },
    applyDelta(delta) {
      assertAccount(delta.creator_account_id);
      if (state.readModelState === 'loading') return 'gap';
      const currentRevision = state.viewRevision;
      if (currentRevision !== null && delta.view_revision <= currentRevision) return 'duplicate';
      if (
        currentRevision === null ||
        state.readModelState === 'resyncing' ||
        delta.view_revision !== currentRevision + 1
      ) return 'gap';

      if (delta.changes.every(change => change.type === 'live_freshness.replace' || change.type === 'catchup_freshness.replace')) {
        if (new Set(delta.changes.map(change => change.type)).size !== delta.changes.length) return 'invalid';
        const live = delta.changes.find(change => change.type === 'live_freshness.replace');
        const check = delta.changes.find(change => change.type === 'catchup_freshness.replace');
        publish({
          viewRevision: delta.view_revision,
          liveFreshness: live ? { ...live.live_freshness } : state.liveFreshness,
          catchupFreshness: check ? { ...check.catchup_freshness } : state.catchupFreshness,
        }, delta.changes);
        return 'applied';
      }
      return 'gap';
    },
    beginResync(companion) {
      if (companion) assertAccount(companion.creator_account_id);
      messageProjectionEpoch += 1;
      publish({
        readModelState: 'resyncing', bindingRevision: state.bindingRevision && state.bindingRevision + 1,
        ...(companion && { companion: { ...companion } }),
      });
    },
    rememberMessage(conversationId, messageId, pixelOffset = 0) {
      if (conversationId === activeConversationId && !reading?.opening) reading = messageId === undefined ? undefined : { conversationId, messageId, pixelOffset };
    },
    openMessage(conversationId, messageId, pixelOffset) {
      const page = state.messagePages[conversationId] ?? emptyMessagePage(conversationOf(conversationId)?.coverage);
      const held = Boolean(page.projection && page.items.some(item => item.message_id === messageId));
      reading = { conversationId, messageId, pixelOffset, opening: !held };
      publishMessagePage(conversationId, held ? { ...page, reading: placeIn(conversationId) } : awaitPage(conversationId, page));
    },
    setActiveConversation(conversationId) {
      if (conversationId && conversationId !== reading?.conversationId) reading = undefined;
      activeConversationId = conversationId;
      const pages = { ...state.messagePages };
      // A reading place belongs to the open conversation. Any other one opens at its newest message.
      for (const [id, page] of Object.entries(pages)) {
        const other = conversationId !== null && id !== conversationId;
        if (other && page.hasNewerUncachedItems) delete pages[id];
        else pages[id] = { ...(id === conversationId || page.projection ? trimPage(id, page) : { ...page, items: [] }),
          ...(other && { reading: undefined }) };
      }
      messageCacheOrder = messageCacheOrder.filter(id => id in pages);
      publish({ messagePages: pages });
    },
    beginMessagePage(conversationId) {
      const page = state.messagePages[conversationId] ?? emptyMessagePage(conversationOf(conversationId)?.coverage);
      publishMessagePage(conversationId, { ...page, status: 'loading', failure: repeating(page), earlier: page.earlier?.recovery === 'repeats' ? page.earlier : null });
      return messageProjectionEpoch;
    },
    applyMessagePage(page, mode = 'replace', expectedProjectionEpoch = undefined) {
      assertAccount(page.creator_account_id);
      if (state.window?.selected?.conversation_id !== page.conversation_id &&
        !state.conversations.some(({ conversation_id }) => conversation_id === page.conversation_id)) {
        return 'invalid';
      }
      if (
        (expectedProjectionEpoch !== undefined &&
          expectedProjectionEpoch !== messageProjectionEpoch) ||
        (state.window && state.window.generation !== page.projection_generation) ||
        page.projection.projected_revision !== state.projection.projected_revision
      ) {
        return 'stale';
      }
      const identifiers = new Set<string>();
      for (const item of page.items) {
        if (identifiers.has(item.message_id)) return 'invalid';
        identifiers.add(item.message_id);
      }

      const current = state.messagePages[page.conversation_id];
      if (
        mode === 'prepend' &&
        current?.projectionGeneration !== null &&
        current?.projectionGeneration !== undefined &&
        (current.projectionGeneration !== page.projection_generation ||
          current.readRevision !== page.read_revision)
      ) {
        return 'stale';
      }

      const merged = new Map<string, MessageView>();
      if (mode === 'prepend') {
        for (const item of current?.items ?? []) merged.set(item.message_id, { ...item });
      }
      for (const item of page.items) merged.set(item.message_id, { ...item });
      let items = sortMessages([...merged.values()]);
      if (mode === 'replace' && reading?.conversationId === page.conversation_id && reading.opening) {
        // A message that is gone leaves the conversation at its newest one.
        reading = merged.has(reading.messageId) ? { ...reading, opening: false } : undefined;
      }
      const place = mode === 'replace' ? placeIn(page.conversation_id) : undefined;
      const chat = conversationOf(page.conversation_id);
      const newest = chat?.latest_message?.message_id;
      let hasNewerUncachedItems = mode === 'prepend' ? Boolean(current?.hasNewerUncachedItems)
        : Boolean(place) && !(newest && merged.has(newest));
      const limit = messageLimit(page.conversation_id);
      if (items.length > limit) {
        if (mode === 'prepend') {
          items = items.slice(0, limit);
          hasNewerUncachedItems = true;
        } else {
          items = items.slice(-limit);
        }
      }

      publishMessagePage(page.conversation_id, {
        items,
        removals: mode === 'prepend' && current ? current.removals : state.removals,
        olderCursor: page.older_cursor,
        reading: place,
        hasOlderStoredItems: page.has_older_stored_items,
        hasNewerUncachedItems,
        // A page requested before the snapshot can arrive after it.
        conversationCoverage: cloneCoverage(chat && (chat.coverage.reason_code === 'chat_unreadable'
          || page.conversation_coverage.reason_code === 'chat_unreadable') ? chat.coverage : page.conversation_coverage),
        projection: { ...page.projection },
        projectionGeneration: page.projection_generation,
        readRevision: page.read_revision,
        generatedAt: page.generated_at,
        status: 'ready',
        failure: null,
      });
      return 'applied';
    },
    failMessagePage(conversationId, failure, mode = 'replace') {
      const current = state.messagePages[conversationId] ?? emptyMessagePage();
      publishMessagePage(conversationId, mode === 'prepend' ? { ...current, status: 'ready', earlier: failure }
        // The messages shown stay, unless they are refused now or the creator opened another one.
        : { ...current, items: failure.recovery === 'none' || placeIn(conversationId) && reading!.opening ? [] : current.items, status: 'error', failure });
    },
    clearMessagePage(conversationId) {
      if (reading?.conversationId === conversationId) reading = undefined;
      messageCacheOrder = messageCacheOrder.filter((id) => id !== conversationId);
      const pages = { ...state.messagePages };
      delete pages[conversationId];
      publish({ messagePages: pages });
    },
    clearMessageCache() {
      reading = undefined;
      messageProjectionEpoch += 1;
      messageCacheOrder = [];
      publish({ messagePages: {} });
    },
    setPresence(presence) {
      assertAccount(presence.creator_account_id);
      publish({ presence: { ...presence } });
    },
    expirePresence(expectedExpiresAt) {
      if (
        state.presence?.freshness === 'current' &&
        state.presence.expires_at === expectedExpiresAt
      ) {
        publish({
          presence: {
            ...state.presence,
            freshness: 'unknown',
            online_platform_user_ids: [],
          },
        });
      }
    },
    setAgent(agent) {
      assertAccount(agent.creator_account_id);
      publish({ agent: { ...agent } });
    },
    setSystem(system) {
      assertAccount(system.creator_account_id);
      publish({ system: { ...system }, ...(system.storage && { storage: system.storage }), ...(system.publications && { publications: system.publications }) });
    },
    setCompanion(companion) {
      assertAccount(companion.creator_account_id);
      publish({ companion: { ...companion } });
    },
    setProtocolError(error) {
      if (error.fatal && ['unauthorized', 'wrong_role', 'identity_conflict'].includes(error.code)) store.reset();
      publish({
        protocolError: { ...error, since: state.protocolError?.code === error.code ? state.protocolError.since : Date.now() },
        connection: error.fatal ? 'error' : state.connection,
      });
    },
    markDisconnected(holdStatus = false) {
      publish({
        reconnectGrace: holdStatus && grace.getSnapshot() !== 'interrupted' ? true : undefined,
        connection: 'disconnected',
        // The first state after a reconnect tells which messages were removed, but only to a page that has a binding.
        session: state.session?.binding ? state.session : null,
        readModelState: state.viewRevision === null ? 'empty' : 'degraded',
        liveFreshness: {
          ...state.liveFreshness,
          status: state.liveFreshness.status === 'current' ? 'delayed' : state.liveFreshness.status,
          reason: 'bridge_disconnected',
        },
        system: state.system
          ? {
              ...state.system,
              readiness: 'degraded',
              detail: 'Bridge connection to Brain is unavailable',
            }
          : null,
      });
    },
    reset() {
      established = false;
      grace.dispose();
      forget();
      listeners.forEach((listener) => listener());
    },
  };
  return store;
}

export const bridgeTransportStore = createBridgeTransportStore(connectionGrace);
