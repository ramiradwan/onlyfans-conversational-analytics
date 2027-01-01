import { findingsSource } from '../src/story-only/findingsFixtures';
import { ThemeProvider } from '@mui/material/styles';
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type {
  AgentStatePayload,
  AnalyticsMetric,
  ConversationCoverage,
  ConversationSummary,
  MessagePageResponse,
  MessageView,
  Removals,
  StateSnapshotPayload,
} from '../src/protocol';
import { getStatusPresentation } from '../src/layouts/AppAppBar';
import type { MessageApi } from '../src/services/messageApi';
import { acceptList, acceptReadiness, connectionLost, recheck, startReadiness } from '../src/services/startupReadiness';
import { startWith } from './programFixture';
import { bridgeTransportStore, createBridgeTransportStore } from '../src/store/transportStore';
import { theme } from '../src/theme';
import OperatorInboxView from '../src/views/OperatorInboxView';
import { emptyHeader, PageHeader, pageStatus } from './pageHeader';
import { announcements, longGap, pass } from './renewal';

const ACCOUNT_ID = 'creator-account';
const AS_OF = '2026-07-18T13:00:00Z';
const EARLIER = '2026-07-10T09:00:00Z';

const named = (name: string, hidden = false) => ({ name: new RegExp(name), hidden });
/** A subject in the list of what a fan raised. */
const subject = (name: string) => screen.getByRole('button', named(name));
const findSubject = (name: string) => screen.findByRole('button', named(name));
/** The closed card has a button in the chat header, and the open one closes itself. */
const showCard = () => screen.queryByRole('button', { name: 'What you’ve talked about' });
const hideCard = () => screen.queryByRole('button', { name: 'Hide what you’ve talked about' });
const card = () => screen.queryByRole('region', { name: 'What you’ve talked about' });
const listedConversation = () => within(screen.getByRole('list', { name: 'Conversation list' })).getByRole('button');
const inboxGrid = () => document.querySelector('[data-reserved-region="chat-list"]')!.parentElement!;
/** The names of the columns that have room, and the one the card stands in. */
const columns = () => getComputedStyle(inboxGrid()).gridTemplateColumns.match(/\w+(?=\])/g);
const cardStyle = () => getComputedStyle(document.querySelector('[data-reserved-region="inbox-insights"]')!);
/** How many rows share the height: the messages alone, or the messages and the card. */
const rowsIn = (grid: Element) => getComputedStyle(grid).gridTemplateRows.match(/1fr/g)?.length;
const rows = () => {
  const { parentElement: detail } = document.querySelector('[data-reserved-region="message-stream"]')!;
  return rowsIn(getComputedStyle(detail!).display === 'contents' ? detail!.parentElement! : detail!);
};

const PARTIAL_COVERAGE: ConversationCoverage = {
  status: 'partial',
  boundary: null,
  earliest_available_at: null,
  latest_acquired_at: AS_OF,
  data_as_of: AS_OF,
  reason_code: 'history_boundary_not_observed',
};

const COMPLETE_CONVERSATION_COVERAGE: ConversationCoverage = {
  status: 'complete',
  boundary: 'history_start',
  earliest_available_at: '2026-01-01T00:00:00Z',
  latest_acquired_at: AS_OF,
  data_as_of: AS_OF,
  reason_code: null,
};

function message(
  messageId: string,
  text: string,
  sentAt: string,
  direction: MessageView['direction'] = 'inbound',
  sentiment: MessageView['sentiment'] = 'neutral',
): MessageView {
  return { message_id: messageId, text, sent_at: sentAt, direction, sentiment };
}

function conversation(
  conversationId: string,
  displayName: string,
  lastMessageAt: string,
  preview: MessageView | null,
  unreadCount = 0,
  coverage: ConversationCoverage = PARTIAL_COVERAGE,
): ConversationSummary {
  return {
    conversation_id: conversationId,
    platform_user_id: `fan-${conversationId}`,
    display_name: displayName,
    unread_count: unreadCount,
    last_message_at: lastMessageAt,
    latest_message: preview,
    coverage,
  };
}

function metric(value: number): AnalyticsMetric {
  return {
    value,
    basis: 'synced_subset',
    observed_range: { start: null, end: AS_OF },
    complete_range: null,
    sample_size: value,
    as_of: AS_OF,
    projection_revision: 7,
  };
}

function snapshot(
  conversations: ConversationSummary[],
  viewRevision = 1,
): StateSnapshotPayload {
  return {
    creator_account_id: ACCOUNT_ID,
    view_revision: viewRevision,
    generated_at: AS_OF,
    conversations,
    analytics: {
      total_conversations: metric(conversations.length),
      total_messages: metric(conversations.filter(({ latest_message }) => latest_message).length),
      inbound_messages: metric(0),
      outbound_messages: metric(0),
    },
    coverage: {
      status: 'partial',
      phase: 'backfilling',
      generation_id: '90000000-0000-4000-8000-000000000001',
      as_of: AS_OF,
      discovered_conversations: conversations.length,
      complete_conversations: conversations.filter(
        ({ coverage }) => coverage.status === 'complete',
      ).length,
      complete_as_of: null,
      reason: 'conversation_evidence_missing',
    },
    projection: {
      status: 'current',
      canonical_revision: 7,
      projected_revision: 7,
      projected_at: AS_OF,
      reason: null,
    },
    live_freshness: {
      status: 'current',
      last_observed_at: AS_OF,
      last_committed_at: AS_OF,
      expires_at: '2026-07-18T13:02:00Z',
      pending_count: 0,
      reason: null,
    },
  };
}

function page(
  conversationId: string,
  items: MessageView[],
  {
    coverage = PARTIAL_COVERAGE,
    hasOlder = false,
    olderCursor = null,
  }: {
    coverage?: ConversationCoverage;
    hasOlder?: boolean;
    olderCursor?: string | null;
  } = {},
): MessagePageResponse {
  return {
    creator_account_id: ACCOUNT_ID,
    conversation_id: conversationId,
    projection_generation: 'projection-generation-7',
    read_revision: 7,
    generated_at: AS_OF,
    items,
    older_cursor: olderCursor,
    has_older_stored_items: hasOlder,
    conversation_coverage: coverage,
    projection: {
      status: 'current',
      canonical_revision: 7,
      projected_revision: 7,
      projected_at: AS_OF,
      reason: null,
    },
  };
}

function apiFor(
  pages: Record<string, MessagePageResponse>,
): MessageApi & { getPage: ReturnType<typeof vi.fn> } {
  const getPage = vi.fn(async ({ conversationId }: { conversationId: string }) => {
    const result = pages[conversationId];
    if (!result) throw new Error(`No test page for ${conversationId}`);
    return result;
  });
  return { getPage };
}

function renderInbox(
  store: ReturnType<typeof createBridgeTransportStore>,
  messageApi: MessageApi,
  recurringWorkspace?: boolean,
) {
  return render(
    <ThemeProvider theme={theme} defaultMode="light">
      <MemoryRouter><OperatorInboxView messageApi={messageApi} store={store} recurringWorkspace={recurringWorkspace} /></MemoryRouter>
    </ThemeProvider>,
  );
}

beforeEach(() => {
  Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', {
    configurable: true,
    value: vi.fn(),
  });
});

afterEach(() => cleanup());

it.each([true, false])('opens the requested chat around a quote and accepts the latest page if deleted (found = %s)', async found => {
  const store = createBridgeTransportStore();
  store.bindAccount(ACCOUNT_ID);
  store.setConnection('connected');
  const latest = message('new', 'Latest words', AS_OF);
  const selected = conversation('alice', 'Alice', AS_OF, latest);
  const result = page('alice', found ? [message('m&2', 'Quoted words', EARLIER), latest] : [latest]);
  store.applySnapshot({ ...snapshot([selected]), window: { generation: result.projection_generation, start: '00', revision: 7,
    selected, previous: null, next: null, total: 1, unread: 0 } });
  const api = apiFor({ alice: result });
  render(<ThemeProvider theme={theme}>
    <MemoryRouter initialEntries={['/inbox?conversation=alice&message=m%262']}>
      <OperatorInboxView messageApi={api} store={store} recurringWorkspace={false} />
    </MemoryRouter>
  </ThemeProvider>);
  await waitFor(() => expect(store.getState().messagePages.alice.status).toBe('ready'));
  expect(api.getPage).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
    around: 'm&2', generation: result.projection_generation, conversationId: 'alice',
  }));
  expect(store.getState().messagePages.alice.reading?.messageId).toBe(found ? 'm&2' : undefined);
  const quote = screen.queryByText('Quoted words');
  if (found) expect(quote?.closest('li')?.tabIndex).toBe(-1);
  else expect(quote).toBeNull();
  expect(screen.getAllByText('Latest words').length).toBeGreaterThan(0);
});

describe('OperatorInboxView summary and REST-page integration', () => {
  it('keeps the conversation shapes during a first connection failure', () => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.setConnection('error');
    renderInbox(store, apiFor({}));
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('status', { name: 'Loading conversations' })).toBeTruthy();
    expect(screen.getByRole('status', { name: 'Loading messages' }).querySelectorAll('[data-placeholder="message"]')).toHaveLength(7);
    expect(screen.queryByText('No conversations to show')).toBeNull();
    expect(document.querySelector('button:not(:disabled)')).toBeNull();
  });

  it.each(['resync', 'empty', 'setup', 'terminal'])('prioritizes an unavailable inbox over %s', mode => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    if (mode !== 'resync') {
      const current = snapshot([]);
      if (mode === 'setup') current.coverage = { ...current.coverage, phase: 'not_started' };
      store.applySnapshot(current);
    } else store.beginResync();
    if (mode === 'terminal') store.setProtocolError({
      code: 'validation_failed', fatal: true, retryable: false, detail: 'Unavailable', related_message_id: null,
    });
    else store.setSystem({ creator_account_id: ACCOUNT_ID, processing_mode: 'resyncing',
      readiness: 'unavailable', updated_at: AS_OF, detail: null });
    renderInbox(store, apiFor({}));
    if (mode === 'terminal') expect(screen.getByRole('alert').textContent).toMatch(/connection stopped/);
    else {
      expect(screen.queryByRole('alert')).toBeNull();
      expect(document.querySelector('[data-read="resting"]')).toBeTruthy();
    }
    expect(screen.queryByText(/Refreshing conversations|Finish setup to see|No conversations to show/)).toBeNull();
    expect(screen.queryByRole('list', { name: 'Conversation list' })).toBeNull();
  });

  it('renders loading state before the bounded state snapshot exists', () => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);

    renderInbox(store, apiFor({}));

    expect(screen.getByRole('status', { name: 'Loading conversations' }).children).toHaveLength(4);
    expect(screen.getByRole('textbox', { name: 'Search conversations' }).hasAttribute('disabled')).toBe(true);
    expect(screen.getByRole('group', { name: 'Filter conversations' }).querySelector('button:not(:disabled)')).toBeNull();
    expect(screen.getByRole('status', { name: 'Loading messages' }).querySelectorAll('[data-placeholder="message"]')).toHaveLength(7);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('reserves the count without claiming zero during an open check', () => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    const data = snapshot([]);
    store.applySnapshot({ ...data, projection: { ...data.projection, canonical_revision: data.projection.projected_revision + 1 },
      catchup_freshness: { status: 'checking', reason: 'canary', last_closed_at: data.generated_at,
        gap_epoch: 1, check_id: null, observing_since: data.generated_at, uncertain_since: null, evaluated_at: data.generated_at } });
    renderInbox(store, apiFor({}));
    expect(document.querySelector('[data-reserved-region="chat-count"]')?.textContent).toBe('—');
  });

  it('renders the empty state after a bounded snapshot with no conversations', () => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.applySnapshot(snapshot([]));

    renderInbox(store, apiFor({}));

    expect(screen.getByText('No conversations to show')).toBeTruthy();
    expect(screen.queryByText(/read model|New chats will appear/iu)).toBeNull();
    expect(screen.getByText('Select a conversation')).toBeTruthy();
  });

  it('uses summary previews for the list and authenticated REST rows for the stream', async () => {
    const alicePreview = message(
      'alice-preview',
      'Alice summary preview',
      '2026-07-18T09:00:00Z',
    );
    const baileyPreview = message(
      'bailey-preview',
      'Bailey summary preview',
      '2026-07-18T10:00:00Z',
      'outbound',
    );
    const conversations = [
      conversation('alice', 'Alice North', alicePreview.sent_at, alicePreview),
      conversation('bailey', 'Bailey Hart', baileyPreview.sent_at, baileyPreview, 3),
    ];
    const messageApi = apiFor({
      bailey: page('bailey', [
        message('bailey-1', 'Hey creator', '2026-07-18T09:58:00Z'),
        message(
          'bailey-2',
          'Hello Bailey from REST',
          '2026-07-18T10:00:00Z',
          'outbound',
        ),
      ]),
    });
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.applySnapshot(snapshot(conversations));

    renderInbox(store, messageApi);

    const conversationList = screen.getByRole('list', { name: 'Conversation list' });
    const conversationButtons = within(conversationList).getAllByRole('button');
    expect(conversationButtons[0].textContent).toContain('Bailey Hart');
    expect(conversationButtons[0].textContent).toContain('Bailey summary preview');
    expect(conversationButtons[1].textContent).toContain('Alice North');

    const stream = screen.getByRole('region', { name: 'Bailey Hart' });
    expect(await within(stream).findByText('Hey creator')).toBeTruthy();
    expect(within(stream).getByText('Hello Bailey from REST')).toBeTruthy();
    expect(within(stream).queryByText('Bailey summary preview')).toBeNull();
    expect(within(stream).getByRole('article', { name: 'Inbound message' })).toBeTruthy();
    expect(within(stream).getByRole('article', { name: 'Outbound message' })).toBeTruthy();
    expect(messageApi.getPage).toHaveBeenCalledWith(
      expect.objectContaining({ before: null, conversationId: 'bailey', limit: 50 }),
    );
  });

  it('replaces the window and reloads the selected conversation', async () => {
    const alexPreview = message('alex-preview', 'Alex preview', '2026-07-18T12:00:00Z');
    const blairPreview = message('blair-preview', 'Blair preview', '2026-07-18T11:00:00Z');
    const alex = conversation('alex', 'Alex River', alexPreview.sent_at, alexPreview);
    const blair = conversation('blair', 'Blair Stone', blairPreview.sent_at, blairPreview);
    const messageApi = apiFor({
      alex: page('alex', [message('alex-1', 'Alex body', alexPreview.sent_at)]),
      blair: page('blair', [message('blair-1', 'Before delta', blairPreview.sent_at)]),
    });
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.applySnapshot(snapshot([alex, blair]));
    renderInbox(store, messageApi);

    expect(await screen.findByText('Alex body')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /Conversation with Blair Stone/ }));
    expect(await screen.findByText('Before delta')).toBeTruthy();

    const fresh = message(
      'blair-2',
      'Fresh bounded tail',
      '2026-07-18T13:00:00Z',
      'inbound',
      'positive',
    );
    act(() => {
      expect(
        store.applySnapshot(snapshot([conversation('blair', 'Blair Stone', fresh.sent_at, fresh, 1), alex], 2)),
      ).toBe(true);
    });

    const conversationList = screen.getByRole('list', { name: 'Conversation list' });
    expect(within(conversationList).getAllByRole('button')[0].textContent).toContain(
      'Blair Stone',
    );
    expect(within(conversationList).getByText('Fresh bounded tail')).toBeTruthy();
    const stream = screen.getByRole('region', { name: 'Blair Stone' });
    expect(await within(stream).findByText('Before delta')).toBeTruthy();
    expect(within(stream).queryByText('Fresh bounded tail')).toBeNull();
  });

  it('shows a single note for the affected chat after reading ends', async () => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.setConnection('connected');
    const item = message('item', 'Saved body', AS_OF);
    const data = snapshot([conversation('a', 'Alex', AS_OF, item)]);
    data.coverage.phase = 'complete';
    store.applySnapshot(data);
    renderInbox(store, apiFor({ a: page('a', [item]) }));
    await screen.findByText('Saved body');
    expect(screen.getAllByText('This chat may be missing messages.')).toHaveLength(1);
    expect(screen.queryByText('History incomplete')).toBeNull();
    const slot = screen.getByRole('group', { name: 'Inbox updates' });
    act(() => { store.applyMessagePage(page('a', [item], { coverage: COMPLETE_CONVERSATION_COVERAGE })); });
    expect(screen.queryByText('This chat may be missing messages.')).toBeNull();
    expect(screen.getByRole('group', { name: 'Inbox updates' })).toBe(slot);
  });

  it('marks only refused chats and updates a cached page even if an earlier read arrives late', async () => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.setConnection('connected');
    const item = message('item', 'Cached body', AS_OF);
    const complete = COMPLETE_CONVERSATION_COVERAGE;
    const refused = { ...PARTIAL_COVERAGE, reason_code: 'chat_unreadable' };
    const data = snapshot([conversation('a', 'Alex', AS_OF, item, 2, complete), conversation('b', 'Blair', AS_OF, null)]);
    data.coverage.phase = 'complete';
    const show = (coverage: ConversationCoverage) => store.applySnapshot({ ...data,
      conversations: [{ ...data.conversations[0], coverage }, data.conversations[1]] });
    show(complete);
    const read = (coverage: ConversationCoverage) => page('a', [item], { coverage });
    const api = apiFor({ a: read(complete) });
    renderInbox(store, api);
    await screen.findByText('Start of conversation');
    act(() => { show(refused); });
    const row = screen.getByRole('button', { name: 'Conversation with Alex, 2 unread messages, incomplete history' });
    expect(screen.getAllByText('Incomplete history')).toEqual([within(row).getByText('Incomplete history')]);
    expect(screen.queryByText('Start of conversation')).toBeNull();
    act(() => { store.applyMessagePage(read(complete)); });
    expect(screen.getByText('This chat may be missing messages.')).toBeTruthy();
    act(() => { show(complete); });
    expect(screen.getByText('Start of conversation')).toBeTruthy();
    act(() => { store.applyMessagePage(read(refused)); });
    expect(screen.queryByText('Incomplete history')).toBeNull();
    expect(screen.queryByText('This chat may be missing messages.')).toBeNull();
    expect(api.getPage).toHaveBeenCalledTimes(1);
  });

  it('only claims start of available history when REST coverage proves the boundary', async () => {
    const preview = message('preview', 'Preview', AS_OF);
    const summary = conversation(
      'complete-chat',
      'Complete Chat',
      AS_OF,
      preview,
      0,
      COMPLETE_CONVERSATION_COVERAGE,
    );
    const messageApi = apiFor({
      'complete-chat': page(
        'complete-chat',
        [message('first', 'First available message', '2026-01-01T00:00:00Z')],
        { coverage: COMPLETE_CONVERSATION_COVERAGE },
      ),
    });
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.applySnapshot(snapshot([summary]));

    renderInbox(store, messageApi);

    expect(await screen.findByText('First available message')).toBeTruthy();
    expect(screen.getByText('Start of conversation')).toBeTruthy();
    expect(screen.queryByText('No earlier messages on this computer')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Load earlier messages' })).toBeNull();
  });

  it('retains an already loaded REST page when live freshness degrades', async () => {
    const preview = message('casey-preview', 'Casey preview', AS_OF);
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.applySnapshot(
      snapshot([conversation('casey', 'Casey Lane', preview.sent_at, preview)]),
    );
    renderInbox(
      store,
      apiFor({ casey: page('casey', [message('casey-1', 'Still visible', AS_OF)]) }),
    );

    expect(await screen.findByText('Still visible')).toBeTruthy();
    act(() => store.markDisconnected());

    expect(screen.queryByText('Updates paused')).toBeNull();
    expect(screen.getByText('Still visible')).toBeTruthy();
    await waitFor(() => expect(store.getState().liveFreshness.status).toBe('delayed'));
  });
});

it.each(['the first messages', 'the earlier messages', 'a read that is repeated'])('asks for %s again after a short disconnect', async wanted => {
  const store = createBridgeTransportStore();
  store.bindAccount(ACCOUNT_ID);
  const session = { creator_account_id: ACCOUNT_ID, binding: 'scope', connection_id: 'one',
    bridge_session_id: 'session', negotiated_protocol_version: '2', server_version: 'example' } as const;
  const newest = message('newest', 'Newest words', AS_OF);
  const data = snapshot([conversation('a', 'Alex', AS_OF, newest)]);
  // New messages are still being added to the list, so the next snapshot names the same messages.
  data.projection = { ...data.projection, status: 'pending', canonical_revision: 8 };
  act(() => { store.acceptSession(session); store.applySnapshot(data); });
  const saved = { ...page('a', [newest], { hasOlder: true, olderCursor: 'older' }), projection: data.projection };
  const api = apiFor({ a: saved });
  const answer = vi.mocked(api.getPage);
  const waiting = () => new Promise<never>(() => {});
  if (wanted === 'the first messages') answer.mockImplementation(waiting);
  renderInbox(store, api);
  if (wanted !== 'the first messages') await screen.findByText('Newest words', { selector: '[role="article"] *' });
  vi.useFakeTimers();
  try {
    if (wanted === 'the earlier messages') {
      answer.mockImplementation(waiting);
      fireEvent.click(screen.getByRole('button', { name: /earlier/i }));
    } else if (wanted === 'a read that is repeated') {
      answer.mockRejectedValue(new TypeError('offline'));
      act(() => store.openMessage!('a', 'another', 0));
      await pass(14_500);
      expect(store.getState().messagePages.a.failure?.recovery).toBe('repeats');
      answer.mockImplementation(waiting);
      await pass(16_000);
    }
    const asked = answer.mock.calls.length;
    const { before } = answer.mock.lastCall![0];
    act(() => store.markDisconnected(true));
    await pass(1000);
    expect(answer).toHaveBeenCalledTimes(asked);
    answer.mockResolvedValue(wanted === 'the earlier messages'
      ? { ...saved, items: [message('old', 'Earlier words', EARLIER)], older_cursor: null, has_older_stored_items: false } : saved);
    act(() => { store.acceptSession({ ...session, connection_id: 'two' }); store.applySnapshot(data); });
    await pass(1000);
    expect(answer.mock.calls.length).toBeGreaterThan(asked);
    expect(answer.mock.lastCall![0].before).toBe(before);
    expect(store.getState().messagePages.a).toMatchObject({ status: 'ready', failure: null });
  } finally { vi.useRealTimers(); }
});

describe('OperatorInboxView of an account without conversations', () => {
  const collecting = { capture: 'active' as const, site_access: 'granted' as const, history_permission: 'missing' as const,
    legal_review_required: false, reported_at: AS_OF };

  function show({ projection = {}, agent = {} }: {
    projection?: Partial<StateSnapshotPayload['projection']>;
    agent?: Partial<AgentStatePayload> | null;
  } = {}) {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.setConnection('connected');
    store.applySnapshot({ ...snapshot([], 0),
      coverage: { ...snapshot([]).coverage, status: 'unknown', phase: 'not_started', generation_id: null, reason: null },
      projection: { status: 'current', canonical_revision: 0, projected_revision: 0, projected_at: null, reason: null, ...projection } });
    if (agent) store.setAgent({ creator_account_id: ACCOUNT_ID, status: 'connected', agent_installation_id: 'installation',
      connection_id: 'connection', required_config_revision: 'config-1', applied_config_revision: 'config-1',
      required_history_settings_revision: 0, applied_history_settings_revision: 0, last_heartbeat_at: AS_OF, degraded_reason: null,
      browser: collecting, ...agent });
    renderInbox(store, apiFor({}));
    expect(screen.queryByRole('alert')).toBeNull();
    return screen.queryAllByRole('heading').map(({ textContent }) => textContent);
  }

  it('waits for messages once the extension collects them', () => {
    expect(show()).toEqual(['Inbox', 'Waiting for messages']);
    expect(screen.getByText('Conversations will appear when the app receives messages.')).toBeTruthy();
    expect(screen.queryByRole('link')).toBeNull();
  });

  it('leaves the reason to the header while collection needs consent', () => {
    expect(show({ agent: { browser: { ...collecting, legal_review_required: true } } })).toEqual(['Inbox', 'No messages to show yet']);
    expect(screen.queryByText(/will appear when/)).toBeNull();
  });

  it('leads to the browser extension while none is connected', () => {
    expect(show({ agent: { status: 'disconnected', connection_id: null, browser: null } }))
      .toEqual(['Inbox', 'Set up your browser to see your conversations']);
    expect(screen.getByRole('link', { name: 'Continue in browser' }).getAttribute('href')).toBe('/settings#browser-extension');
  });

  it('claims nothing about an extension it has not heard of', () => {
    expect(show({ agent: null })).toEqual(['Inbox']);
  });

  it('loads while the first records are being prepared', () => {
    show({ projection: { status: 'pending', canonical_revision: 3, reason: 'projection_missing' } });
    expect(screen.getByRole('status', { name: 'Loading conversations' })).toBeTruthy();
    expect(screen.queryByText(/Waiting for messages|No messages to show yet/)).toBeNull();
  });
});

describe('OperatorInboxView projection reason presentation', () => {
  /** An extension and a check that leave only the projection to say whether the messages are current. */
  function observed(store: ReturnType<typeof createBridgeTransportStore>, from: StateSnapshotPayload): StateSnapshotPayload {
    store.setConnection('connected');
    store.setAgent({ creator_account_id: ACCOUNT_ID, status: 'connected', agent_installation_id: 'installation', connection_id: 'connection',
      required_config_revision: 'config-8', applied_config_revision: 'config-8',
      required_history_settings_revision: 12, applied_history_settings_revision: 12, last_heartbeat_at: AS_OF, degraded_reason: null,
      browser: { capture: 'active', site_access: 'granted', history_permission: 'granted', legal_review_required: false } });
    return { ...from,
      live_freshness: { ...from.live_freshness, expires_at: new Date(Date.now() + 60_000).toISOString() },
      catchup_freshness: { status: 'current', gap_epoch: 1, check_id: null, evaluated_at: AS_OF, reason: null, uncertain_since: null,
        last_closed_at: AS_OF, observing_since: AS_OF } };
  }
  it.each([false, true])('names the failed read with a visible list (%s)', async retained => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.setConnection('connected');
    if (retained) store.applySnapshot(snapshot([conversation('sample', 'Example', AS_OF, null, 3)]));
    renderInbox(store, apiFor({ sample: page('sample', []) }), false);
    const title = retained ? 'Conversations couldn’t update.' : 'Conversations couldn’t load.';
    act(() => store.setSystem({ creator_account_id: ACCOUNT_ID, processing_mode: 'resyncing', updated_at: AS_OF,
      readiness: 'unavailable', detail: 'projection_failed' }));
    expect(screen.getByRole('button', { name: title + ' Show details' })).toBeTruthy();
    act(() => {
      store.setSystem({ creator_account_id: ACCOUNT_ID, processing_mode: 'realtime', updated_at: AS_OF, readiness: 'ready', detail: null });
      store.setProtocolError({ code: 'internal_error', fatal: false, retryable: true, detail: 'Private', related_message_id: null });
    });
    const sign = screen.getByRole('button', { name: title + ' Show details' });
    fireEvent.click(sign);
    const dialog = screen.getByRole('dialog', { name: title });
    expect(dialog.textContent).toMatch(/internal_error · \d+:\d+/);
    expect(dialog.textContent).not.toContain('Private');
    expect(within(dialog).getByRole('button', { name: 'Copy details' })).toBeTruthy();
  });

  const catchingUp = { label: 'Catching up', detail: 'New messages appear here as the app catches up.' };

  it.each([
    'projection_missing',
    'projection_activation_pending',
    'projection_lag',
    'projection_degraded',
    'projection_exploded_unexpectedly',
  ])('states availability without inventing active work for %s', (reason) => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.applySnapshot({
      ...snapshot([]),
      projection: {
        status: 'unavailable',
        canonical_revision: 7,
        projected_revision: 0,
        projected_at: null,
        reason,
      },
    });

    renderInbox(store, apiFor({}));

    expect(screen.getByText('Conversations aren’t available for this account.')).toBeTruthy();
    expect(document.querySelector('[role=alert], [data-phase], [data-placeholder]')).toBeNull();
    expect(screen.queryByRole('button', { name: /Check|Retry|Connect/iu })).toBeNull();
  });

  it('explains the next connection attempt after a failed first read', () => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    const messageApi = apiFor({});
    store.beginResync();

    renderInbox(store, messageApi);

    expect(screen.getByText('Refreshing conversations').closest('[role="status"]')?.textContent).toBe('Refreshing conversations');
    act(() => store.markDisconnected());
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('retains the loaded conversation through refresh and connected degradation without assuming a reconnect', async () => {
    const preview = message('retained-preview', 'Retained preview', AS_OF);
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.setConnection('connected');
    store.applySnapshot(snapshot([
      conversation('retained', 'Retained Fan', AS_OF, preview),
    ]));
    const messageApi = apiFor({
      retained: page('retained', [message('retained-body', 'Retained message', AS_OF)]),
    });
    renderInbox(store, messageApi);
    expect(await screen.findByText('Retained message')).toBeTruthy();

    act(() => store.beginResync());
    const refreshing = screen.getByText('Refreshing conversations').closest('[role="status"]')!;
    expect(refreshing.textContent).toContain('Refreshing conversations');
    expect(refreshing.textContent).toContain('Showing your last conversations.');
    fireEvent.click(screen.getByRole('button', { name: 'Inbox details' }));
    expect(within(screen.getByRole('dialog')).getByText('Showing your last conversations.')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByText('Retained message')).toBeTruthy();

    act(() => {
      store.markDisconnected();
      store.setConnection('connected');
    });
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByText('Retained message')).toBeTruthy();
    expect(messageApi.getPage).toHaveBeenCalledTimes(1);
  });

  it.each(['pending', 'degraded'] as const)(
    'does not claim retained conversations for an empty %s projection',
    (status) => {
      const store = createBridgeTransportStore();
      store.bindAccount(ACCOUNT_ID);
      const ready = observed(store, snapshot([]));
      ready.coverage = { ...ready.coverage, status: 'complete', phase: 'complete' };
      store.applySnapshot(ready);
      expect(getStatusPresentation(store.getState()).label).toBe('Up to date');
      store.applySnapshot({
        ...ready,
        projection: { ...ready.projection, status, projected_revision: 6, reason: 'projection_lag' },
      });
      renderInbox(store, apiFor({}));

      expect(getStatusPresentation(store.getState())).toMatchObject(catchingUp);
      expect(screen.getByText('No conversations to show')).toBeTruthy();
      expect(screen.queryByText(/Catching up|Showing your last/)).toBeNull();
    },
  );

  it.each(['pending', 'degraded'] as const)(
    'keeps the retained conversation for a %s projection, and only the header says that the app catches up',
    async (status) => {
      const store = createBridgeTransportStore();
      store.bindAccount(ACCOUNT_ID);
      const preview = message('pending-preview', 'Pending preview', AS_OF);
      const ready = observed(store, snapshot([conversation('pending', 'Pending Fan', AS_OF, preview)]));
      ready.coverage = {
        ...ready.coverage, status: 'complete', phase: 'complete', complete_conversations: 1,
        complete_as_of: AS_OF, reason: null,
      };
      store.applySnapshot(ready);
      const messageApi = apiFor({
        pending: page('pending', [message('pending-body', 'Retained conversation body', AS_OF)]),
      });
      renderInbox(store, messageApi);
      expect(await screen.findByText('Retained conversation body')).toBeTruthy();
      expect(getStatusPresentation(store.getState()).label).toBe('Up to date');

      act(() => store.applySnapshot({
        ...ready,
        projection: { ...ready.projection, status, canonical_revision: 8, reason: 'projection_lag' },
      }));
      expect(getStatusPresentation(store.getState())).toMatchObject(catchingUp);
      expect(screen.queryByText(/Catching up|Showing your last/)).toBeNull();
      expect(screen.getByText('Retained conversation body')).toBeTruthy();
      expect(messageApi.getPage).toHaveBeenCalledTimes(1);
    },
  );

  it('does not claim retained conversations during refresh or degradation of an empty snapshot', () => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.applySnapshot(snapshot([]));
    const messageApi = apiFor({});
    renderInbox(store, messageApi);

    act(() => store.beginResync());
    expect(screen.getByText('Refreshing conversations').closest('[role="status"]')?.textContent).toBe('Refreshing conversations');
    expect(screen.getByText('No conversations to show')).toBeTruthy();
    act(() => {
      store.markDisconnected();
      store.setConnection('connected');
    });
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByText('No conversations to show')).toBeTruthy();
    expect(messageApi.getPage).not.toHaveBeenCalled();
  });
});

describe('OperatorInboxView confirmed history phase', () => {
  it('announces missing history in a live inbox without removing the conversation', async () => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.acceptSession({ creator_account_id: ACCOUNT_ID, connection_id: 'sample',
      bridge_session_id: 'session', negotiated_protocol_version: '2', server_version: 'example' });
    const recent = message('recent', 'History preview', AS_OF);
    const ready = snapshot([conversation('history', 'History Fan', AS_OF, recent)]);
    store.applySnapshot({ ...ready, coverage: { ...ready.coverage, phase: 'not_started', status: 'unknown',
      generation_id: null, discovered_conversations: null, as_of: null, reason: null } });
    renderInbox(store, apiFor({ history: page('history', [recent]) }));
    expect(await screen.findByRole('article')).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toContain('History not started');
    expect(screen.getByRole('button', { name: 'Inbox details' })).toBeTruthy();
  });


  it.each([
    ['blocked', 'configuration_not_applied', 'History incomplete', false],
    ['not_started', 'configuration_not_applied', 'History not started', false],
    ['paused', 'consent_revoked', 'Message history is off', false],
    ['not_started', 'consent_revoked', 'Message history is off', false],
    ['paused', 'history_sync_paused', 'History paused', true],
  ] as const)('describes %s / %s without an ineligible resume instruction', async (phase, reason, title, canResume) => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    const preview = message('history-preview', 'History preview', AS_OF);
    const ready = snapshot([conversation('history', 'History Fan', AS_OF, preview)]);
    store.applySnapshot({
      ...ready,
      coverage: { ...ready.coverage, phase, reason },
    });
    const messageApi = apiFor({
      history: page('history', [message('history-body', 'Available recent message', AS_OF)]),
    });
    renderInbox(store, messageApi);

    expect(await screen.findByText('Available recent message')).toBeTruthy();
    const alert = screen.getByText(title).closest('[role="status"],[role="alert"]')!;
    expect(alert.textContent).toContain(title);
    expect(alert.textContent).not.toMatch(/still syncing|Turn on|will/iu);
    expect(alert.textContent?.includes('Resume history sync in Settings.')).toBe(canResume);
    expect(messageApi.getPage).toHaveBeenCalledTimes(1);
  });
});



it('shows saved subjects without graph insights and advances by the returned cursor', async () => {
  const { useUserStore } = await import('../src/store/userStore');
  useUserStore.getState().actions.setUserRole('creator-ceo');
  const { analyticsStore } = await import('../src/store/analyticsStore');
  const { expectedAccountRef } = await import('../src/analytics/questionContract');
  const { findingsBaselineFixture } = await import('../src/story-only/findingsFixtures');
  const account_ref = await expectedAccountRef(ACCOUNT_ID);
  const { requested_window: _, ...baseline } = findingsBaselineFixture;
  const publication = { ...baseline, account_ref };
  const following = { account_ref, conversation_ref: 'c1:' + 'a'.repeat(64), message_ref: 'm1:' + 'f'.repeat(64),
    source_revision: publication.source_revision, source_version_digest: 'sha256:' + 'd'.repeat(64),
    sent_at: '2026-09-20T10:00:00Z', span: null, report_publication: publication.publication_id };
  const makeReport = (label: string, subject_id: number, more: boolean) => ({
    schema_version: 'analytics-conversation-subjects.v1', conversations: ['alice'], publication,
    normalization_sha256: 'sha256:' + 'a'.repeat(64), availability: 'available', unavailable_reason: null, expires_at: null,
    effective_window: { scope: 'effective', start: AS_OF, end: AS_OF },
    reading: more ? { complete: true, unread: 0, messages: null, paused: false } : null,
    row_page: { next_cursor: more ? 'next' : null, has_more: more, items: [{
      subject_id, label, occurrences: 1, messages: 1, first_seen: AS_OF, last_seen: AS_OF, earlier: null,
      mentions: [{ literal_key: label, sent_at: AS_OF, next: more ? { state: 'found', reference: following } : { state: 'none_yet', reference: null },
        reference: { account_ref, conversation_ref: 'c1:' + 'a'.repeat(64), message_ref: 'm1:' + (more ? 'b' : 'e').repeat(64),
          source_revision: publication.source_revision, source_version_digest: 'sha256:' + 'c'.repeat(64),
          sent_at: AS_OF, span: { start: 0, end: label.length }, report_publication: publication.publication_id } }],
    }] },
  });
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') {
      const { reference } = JSON.parse(String(init.body));
      return Response.json({ ...findingsSource(reference, { text: reference.span ? 'Custom video, please!' : 'The next saved message.',
        direction: reference.span ? 'inbound' : 'outbound', browser_span: reference.span }), checked_at: AS_OF,
        location: { conversation_id: 'alice', message_id: 'synthetic' } });
    }
    const params = new URL(url, 'http://localhost').searchParams;
    return Response.json(params.has('row_cursor') ? makeReport('Another subject', 2, false) : makeReport('Custom video', 1, true));
  });
  vi.stubGlobal('fetch', fetcher);
  const csrf = document.createElement('meta');
  csrf.name = 'csrf-token';
  csrf.content = 'test';
  document.head.append(csrf);
  analyticsStore.setState({ publication });
  try {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.applySnapshot(snapshot([conversation('alice', 'Alice', AS_OF, null)]));
    renderInbox(store, apiFor({ alice: page('alice', []) }), true);
    const subjects = await screen.findByRole('region', { name: 'What you’ve talked about' });
    const { formatMessageDateHeading } = await import('../src/components/inbox/inboxModel');
    const day = formatMessageDateHeading(AS_OF);
    const video = await within(subjects).findByRole('button', { name: `${day}, Custom video, Raised once, Alice, Custom video, please! You wrote next, ${formatMessageDateHeading(following.sent_at)}, The next saved message.` });
    fireEvent.click(video);
    expect((await within(subjects).findByText('Custom video', { selector: 'mark' }))).toBeTruthy();
    expect(within(subjects).getByRole('heading', { name: day })).toBeTruthy();
    expect(await within(subjects).findByText('The next saved message.')).toBeTruthy();
    fireEvent.click(within(subjects).getByRole('button', { name: 'All subjects' }));
    fireEvent.click(await within(subjects).findByRole('button', { name: 'Show more' }));
    expect(await findSubject('Another subject')).toBeTruthy();
    expect(subject('Custom video')).toBeTruthy();
    expect(within(subjects).queryByRole('button', { name: 'Show more' })).toBeNull();
    expect(fetcher.mock.calls.filter(([, init]) => init?.method !== 'POST').map(([url]) => url)).toEqual([
      expect.stringContaining('conversation_id=alice'),
      expect.stringMatching(/row_cursor=next&expected_normalization_sha256=sha256%3A[a]{64}/u),
    ]);
  } finally {
    cleanup();
    csrf.remove();
    analyticsStore.setState({ publication: null, publicationStatus: 'pending' });
    useUserStore.setState({ role: null, roleResolved: false });
    vi.unstubAllGlobals();
  }
});



async function reviewedSubjectsFixture() {
  const { useUserStore } = await import('../src/store/userStore');
  useUserStore.getState().actions.setUserRole('creator-ceo');
  const { analyticsStore, analyticsStoreActions } = await import('../src/store/analyticsStore');
  const { expectedAccountRef } = await import('../src/analytics/questionContract');
  const { findingsBaselineFixture } = await import('../src/story-only/findingsFixtures');
  const { requested_window: _, ...baseline } = findingsBaselineFixture;
  const account_ref = await expectedAccountRef(ACCOUNT_ID);
  const publication = { ...baseline, account_ref };
  const mention = { account_ref, conversation_ref: 'c1:' + 'a'.repeat(64), message_ref: 'm1:' + 'b'.repeat(64),
    source_revision: publication.source_revision, source_version_digest: 'sha256:' + 'c'.repeat(64),
    sent_at: AS_OF, span: { start: 0, end: 4 }, report_publication: publication.publication_id };
  const before = { ...mention, message_ref: 'm1:' + '2'.repeat(64), sent_at: EARLIER };
  const following = { ...mention, message_ref: 'm1:' + 'd'.repeat(64), span: null,
    sent_at: '2026-07-10T10:00:00Z' };
  const saved = {
    schema_version: 'analytics-conversation-subjects.v1', conversations: ['alice'], publication, expires_at: null,
    normalization_sha256: 'sha256:' + 'a'.repeat(64), availability: 'available', unavailable_reason: null,
    effective_window: { scope: 'effective', start: '2026-07-01T00:00:00Z', end: AS_OF },
    reading: { complete: true, unread: 0, messages: null as number | null, paused: false },
    row_page: { next_cursor: 'next', has_more: true, items: [{
      subject_id: 1, label: 'Ping', occurrences: 2, messages: 2, first_seen: EARLIER, last_seen: AS_OF, earlier: null as string | null,
      mentions: [
        { literal_key: 'Ping', sent_at: AS_OF, reference: mention, next: { state: 'none_yet', reference: null as typeof following | null } },
        { literal_key: 'Ping', sent_at: EARLIER, reference: before, next: { state: 'found', reference: following } },
      ],
    }] },
  };
  const store = createBridgeTransportStore();
  store.bindAccount(ACCOUNT_ID);
  store.acceptSession({ creator_account_id: ACCOUNT_ID, binding: 'scope', connection_id: 'sample',
    bridge_session_id: 'session', negotiated_protocol_version: '2', server_version: 'example' });
  store.applySnapshot(snapshot([conversation('alice', 'Alice', AS_OF, null)]));
  const refresh = vi.spyOn(analyticsStoreActions, 'refreshFindings').mockResolvedValue(undefined);
  const csrf = document.createElement('meta');
  csrf.name = 'csrf-token';
  csrf.content = 'test';
  document.head.append(csrf);
  const evidence = (init?: RequestInit, words = 'Ping me later') => {
    const { reference } = JSON.parse(String(init?.body));
    return Response.json({ ...findingsSource(reference, { text: reference.span ? words : 'The later message.',
      direction: reference.span ? 'inbound' : 'outbound', browser_span: reference.span }), checked_at: following.sent_at,
      location: { conversation_id: 'alice', message_id: 'synthetic' } });
  };
  return { store, analyticsStore, publication, saved, refresh, evidence,
    render: (recurringWorkspace = true) => renderInbox(store, apiFor({ alice: page('alice', []) }), recurringWorkspace),
    renderCheckingAccess: () => renderInbox(store, apiFor({ alice: page('alice', []) })),
    dispose: () => {
      cleanup();
      csrf.remove();
      analyticsStore.setState({ publication: null, publicationStatus: 'pending', publicationFailure: null });
      useUserStore.setState({ role: null, roleResolved: false });
      refresh.mockRestore();
      vi.unstubAllGlobals();
    },
  };
}

type Answer = Response | Promise<Response>;

/** An open subject, or the second subject of a paged list. */
async function openedFixture(expires_at: string | null = null, paged = false) {
  const f = await reviewedSubjectsFixture();
  const [row] = f.saved.row_page.items;
  const saved = { ...f.saved, expires_at, row_page: { next_cursor: null as string | null, has_more: false, items: [row] } };
  const second = JSON.parse(JSON.stringify({ ...row, subject_id: 2 }).replaceAll('"Ping"', '"Second"').replaceAll('"end":4', '"end":6').replaceAll('b'.repeat(64), '7'.repeat(64))) as typeof row;
  const readSubjects = vi.fn((url: string): Answer => {
    if (!paged) return Response.json(saved);
    if (url.includes('row_cursor=')) return Response.json({ ...saved, reading: null, row_page: { ...saved.row_page, items: [second] } });
    return Response.json({ ...saved, row_page: { ...saved.row_page, has_more: true, next_cursor: readSubjects.mock.calls.length === 1 ? 'initial' : 'fresh' } });
  });
  const readWords = vi.fn((init: RequestInit): Answer => f.evidence(init, String(init.body).includes('"end":6') ? 'Second try' : 'Ping me later'));
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => init?.method === 'POST' ? readWords(init) : readSubjects(url));
  f.analyticsStore.setState({ publication: f.publication });
  f.render();
  const back = () => screen.queryByRole('button', { name: 'All subjects' });
  return { ...f, saved, second, readSubjects, readWords, back,
    pane: () => document.querySelector<HTMLElement>('[data-reserved-region="conversation-subjects-content"]')!,
    messages: () => [...document.querySelectorAll<HTMLElement>('[data-mention]')],
    open: async (name = 'Ping') => {
      const button = await findSubject(name);
      await screen.findByText('Ping me later');
      button.focus();
      fireEvent.click(button);
      expect(document.activeElement).toBe(back());
    },
    replacement: () => {
      const publication = { ...f.publication, publication_revision: f.publication.publication_revision + 1, publication_id: '11111111111141118111111111111111' };
      const next = JSON.parse(JSON.stringify(saved).replaceAll(f.publication.publication_id, publication.publication_id)) as typeof saved;
      return { publication, next: { ...next, publication } };
    },
  };
}

it('opens a subject with each message and what came next, and goes back to its place in the list', async () => {
  const f = await openedFixture();
  try {
    await screen.findByText('Ping me later');
    f.pane().scrollTop = 42;
    await f.open();
    expect(f.pane().scrollTop).toBe(0);
    expect(screen.getByRole('heading', { level: 2, name: 'Ping' })).toBeTruthy();
    await waitFor(() => expect(f.messages()).toHaveLength(2));
    expect(f.messages().map(item => item.querySelector('mark')?.textContent)).toEqual(['Ping', 'Ping']);
    expect(f.messages().map(item => item.textContent?.includes('The later message.'))).toEqual([false, true]);
    expect(f.pane().textContent).not.toMatch(/answer|repl(y|ied)|report/i);
    expect(f.readWords).toHaveBeenCalledTimes(3);
    fireEvent.click(f.back()!);
    expect(document.activeElement).toBe(subject('Ping'));
    expect(f.pane().scrollTop).toBe(42);
    expect(f.readSubjects).toHaveBeenCalledOnce();
  } finally { f.dispose(); }
});

it('leaves an opened subject with a message that is gone, and asks once whether the mentions changed', async () => {
  const f = await openedFixture();
  try {
    await screen.findByText('Ping me later');
    const { message_ref } = f.saved.row_page.items[0].mentions[1].reference;
    f.readWords.mockImplementation(init => String(init.body).includes(message_ref) ? Response.json({}, { status: 404 }) : f.evidence(init));
    await f.open();
    await waitFor(() => expect(f.refresh).toHaveBeenCalledOnce());
    expect(f.pane().textContent).toBe('Nothing raised yetSubjects show up here as this fan raises them.');
    expect(document.activeElement).toBe(f.pane());
    expect(f.readSubjects).toHaveBeenCalledTimes(2);
  } finally { f.dispose(); }
});

it.each(['report_evidence_changed', 'report_selection_changed', 'report_expired', 'report_publication_changed'])(
  'clears an opened subject on %s and opens it again by itself', async code => {
    const f = await openedFixture();
    try {
      await screen.findByText('Ping me later');
      vi.useFakeTimers();
      f.readWords.mockImplementationOnce(() => Response.json({ detail: { code } }, { status: 503 }));
      f.pane().scrollTop = 42;
      fireEvent.click(subject('Ping'));
      await pass(0);
      expect(document.body.textContent).not.toMatch(/Ping|The later message/);
      expect(f.refresh).not.toHaveBeenCalled();
      expect(document.activeElement).toBe(screen.getByRole('group', { name: 'Updating' }));
      await pass(2500);
      expect(f.readSubjects).toHaveBeenCalledTimes(2);
      expect(f.messages()).toHaveLength(2);
      expect(document.activeElement).toBe(f.back());
      fireEvent.click(f.back()!);
      expect(f.pane().scrollTop).toBe(42);
    } finally { vi.useRealTimers(); f.dispose(); }
  });

it.each([true, false])('keeps the focus in the card while an open subject can’t be read, present afterwards %s', async present => {
  const f = await openedFixture();
  try {
    await screen.findByText('Ping me later');
    vi.useFakeTimers();
    f.readWords.mockImplementationOnce(() => Response.json({ detail: { code: 'report_expired' } }, { status: 503 }));
    const answer = f.readSubjects.getMockImplementation()!;
    f.readSubjects.mockImplementation(() => new Response(null, { status: 500 }));
    fireEvent.click(subject('Ping'));
    const wait = async (seconds: number) => { while (seconds--) await pass(1000); };
    await wait(14);
    expect(f.messages()).toHaveLength(0);
    expect(screen.getByRole('button', { name: 'Subjects couldn’t load. Show details' })).toBeTruthy();
    expect(f.pane().contains(document.activeElement)).toBe(true);
    const { next } = f.replacement();
    f.readSubjects.mockImplementation(present ? answer : () => Response.json({ ...next, row_page: { ...next.row_page, items: [] } }));
    await wait(16);
    expect(screen.queryByRole('button', { name: /Subjects couldn’t load/ })).toBeNull();
    expect(f.messages()).toHaveLength(present ? 2 : 0);
    expect(f.pane().contains(document.activeElement)).toBe(true);
  } finally { vi.useRealTimers(); f.dispose(); }
});

it('opens a subject of the second page again after a refusal, with fresh cursors', async () => {
  const f = await openedFixture(null, true);
  try {
    fireEvent.click(await screen.findByRole('button', { name: 'Show more' }));
    await findSubject('Second');
    await screen.findByText('Ping me later');
    vi.useFakeTimers();
    f.readWords.mockImplementationOnce(() => Response.json({ detail: { code: 'report_evidence_changed' } }, { status: 503 }));
    fireEvent.click(subject('Second'));
    await pass(3000);
    expect(screen.getByRole('heading', { level: 2, name: 'Second' })).toBeTruthy();
    expect(f.readSubjects.mock.calls.map(([url]) => new URL(url, document.baseURI).searchParams.get('row_cursor')))
      .toEqual([null, 'initial', null, 'fresh']);
  } finally { vi.useRealTimers(); f.dispose(); }
});

it('opens a subject of the first page after another publication of the same mentions', async () => {
  const f = await openedFixture(null, true);
  try {
    const { publication } = f.replacement();
    await findSubject('Ping');
    f.readSubjects.mockImplementationOnce(() => Response.json(JSON.parse(JSON.stringify({ ...f.saved, reading: null, row_page: { ...f.saved.row_page, items: [f.second] } })
      .replaceAll(f.publication.publication_id, publication.publication_id))));
    fireEvent.click(screen.getByRole('button', { name: 'Show more' }));
    await findSubject('Second');
    await f.open();
    await waitFor(() => expect(f.messages()).toHaveLength(2));
    expect(f.readWords.mock.calls.map(([init]) => JSON.parse(String(init.body)).reference.report_publication))
      .toEqual([f.publication.publication_id, f.publication.publication_id, f.publication.publication_id]);
  } finally { f.dispose(); }
});

it.each([true, false])('keeps a keyboard destination when the list is replaced with the open subject present %s', async present => {
  const f = await openedFixture();
  try {
    await f.open();
    const { publication, next } = f.replacement();
    f.readSubjects.mockImplementation(() => Response.json(present ? next : { ...next, row_page: { ...next.row_page, items: [] } }));
    act(() => f.analyticsStore.setState({ publication }));
    await waitFor(() => expect(f.readSubjects).toHaveBeenCalledTimes(2));
    if (present) {
      await waitFor(() => expect(f.pane().getAttribute('aria-busy')).toBe('false'));
      expect(document.activeElement).toBe(f.back());
      expect(f.messages()).toHaveLength(2);
    } else {
      expect(await screen.findByText('Nothing raised yet')).toBeTruthy();
      expect(f.back()).toBeNull();
      expect(document.activeElement).toBe(f.pane());
    }
  } finally { f.dispose(); }
});

it('adds a newer message to an open subject and keeps the focus on the one the creator is at', async () => {
  const f = await openedFixture();
  try {
    await f.open();
    await waitFor(() => expect(f.messages()).toHaveLength(2));
    const [last, first] = f.messages();
    within(first).getByRole('button', { name: /, show in chat$/ }).focus();
    const focused = document.activeElement;
    const { publication, next } = f.replacement();
    const [row] = next.row_page.items;
    const sent_at = '2026-07-19T09:00:00Z';
    const newer = { ...row.mentions[0], sent_at, reference: { ...row.mentions[0].reference, sent_at, message_ref: 'm1:' + '8'.repeat(64) } };
    f.readSubjects.mockImplementation(() => Response.json({ ...next, effective_window: { ...next.effective_window, end: sent_at },
      row_page: { ...next.row_page, items: [{ ...row, last_seen: sent_at, messages: 3, occurrences: 3, mentions: [newer, ...row.mentions] }] } }));
    act(() => f.analyticsStore.setState({ publication }));
    await waitFor(() => expect(f.messages()).toHaveLength(3));
    expect(f.messages().slice(1)).toEqual([last, first]);
    expect(document.activeElement).toBe(focused);
    // The words of a known message are not read again.
    expect(f.readWords).toHaveBeenCalledTimes(4);
  } finally { f.dispose(); }
});

it.each(['back', 'account', 'report', 'reconnect', 'fan'])('discards the late words of an open subject after %s', async change => {
  const f = await openedFixture();
  try {
    await screen.findByText('Ping me later');
    const late = Promise.withResolvers<Response>();
    const requests: RequestInit[] = [];
    f.readWords.mockImplementationOnce(init => { requests.push(init); return late.promise; });
    await f.open();
    expect(requests).toHaveLength(1);
    if (change === 'back') fireEvent.click(f.back()!);
    else if (change === 'account') act(() => f.store.bindAccount('another'));
    else if (change === 'fan') act(() => { f.store.applySnapshot(snapshot([conversation('bob', 'Bob', AS_OF, null)])); });
    else if (change === 'report') {
      const { publication, next } = f.replacement();
      f.readSubjects.mockImplementation(() => Response.json({ ...next, row_page: { ...next.row_page, items: [] } }));
      act(() => f.analyticsStore.setState({ publication }));
      await screen.findByText('Nothing raised yet');
    } else {
      act(() => {
        f.store.setConnection('disconnected');
        f.analyticsStore.setState({ publication: null, publicationStatus: 'pending' });
      });
      act(() => {
        f.store.setConnection('connected');
        f.analyticsStore.setState({ publication: { ...f.publication }, publicationStatus: 'available' });
      });
    }
    expect(requests[0].signal!.aborted).toBe(true);
    await act(async () => late.resolve(f.evidence(requests[0], 'Ping too late')));
    expect(document.body.textContent).not.toContain('too late');
  } finally { f.dispose(); }
});

it('clears an open subject when the report expires, and reads it again', async () => {
  vi.useFakeTimers();
  const f = await openedFixture(new Date(Date.now() + 60_000).toISOString());
  try {
    await pass(1000);
    fireEvent.click(subject('Ping'));
    await pass(0);
    expect(f.messages()).toHaveLength(2);
    const held = Promise.withResolvers<Response>();
    f.readSubjects.mockImplementation(() => held.promise);
    await pass(60_000);
    expect(document.body.textContent).not.toMatch(/Ping|The later message/);
    expect(f.readSubjects).toHaveBeenCalledTimes(2);
  } finally { vi.useRealTimers(); f.dispose(); }
});

it('keeps the rows and starts again from the first page when a continuation is refused', async () => {
  const f = await reviewedSubjectsFixture();
  const [row] = f.saved.row_page.items;
  const cursors: (string | null)[] = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') return f.evidence(init);
    const cursor = new URL(url, document.baseURI).searchParams.get('row_cursor');
    cursors.push(cursor);
    if (cursors.length === 2) return Response.json({ detail: { code: 'refused' } }, { status: 422 });
    return Response.json(cursor ? { ...f.saved, reading: null, row_page: { next_cursor: null, has_more: false,
      items: [{ ...row, subject_id: 2, label: 'More', mentions: [{ ...row.mentions[0], literal_key: 'More' }] }] } } : f.saved);
  });
  f.analyticsStore.setState({ publication: f.publication });
  try {
    f.render();
    await screen.findByText('Ping me later');
    vi.useFakeTimers();
    fireEvent.click(screen.getByRole('button', { name: 'Show more' }));
    await pass(1900);
    expect(subject('Ping')).toBeTruthy();
    expect(screen.getByText('Ping me later')).toBeTruthy();
    expect(cursors).toEqual([null, 'next']);
    await pass(200);
    vi.useRealTimers();
    expect(await findSubject('More')).toBeTruthy();
    expect(cursors).toEqual([null, 'next', null, 'next']);
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  } finally { vi.useRealTimers(); f.dispose(); }
});

it.each([
  ['expiry', 503],
  ['withdrawn access', 403],
  ['invalidated publication', 0],
])('clears saved subjects and previews after %s', async (_case, status) => {
  const fixture = await reviewedSubjectsFixture();
  let refused = false;
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') return fixture.evidence(init);
    if (refused) return Response.json({ ...fixture.saved, row_page: { ...fixture.saved.row_page, next_cursor: null, has_more: false } });
    refused = url.includes('row_cursor=');
    if (refused) return Response.json({ detail: { code: status === 503 ? 'report_expired' : 'refused' } }, { status });
    return Response.json(fixture.saved);
  });
  vi.stubGlobal('fetch', fetcher);
  fixture.analyticsStore.setState({ publication: fixture.publication });
  try {
    fixture.render();
    const subjects = await screen.findByRole('region', { name: 'What you’ve talked about' });
    expect(await within(subjects).findByText('Ping me later')).toBeTruthy();
    vi.useFakeTimers();
    if (status) fireEvent.click(within(subjects).getByRole('button', { name: 'Show more' }));
    else act(() => fixture.analyticsStore.setState({ publication: null }));
    await pass(0);
    expect(subjects.textContent).not.toMatch(/Ping|The later message/);
    if (status !== 503) expect(fixture.refresh).toHaveBeenCalled();
    expect(within(subjects).getAllByRole('button')).toEqual([hideCard()]);
    if (status === 403) act(() => {
      bridgeTransportStore.bindAccount(ACCOUNT_ID);
      bridgeTransportStore.acceptSession({ creator_account_id: ACCOUNT_ID, connection_id: 'next',
        bridge_session_id: 'session', negotiated_protocol_version: '2', server_version: 'example' });
    });
    await pass(3000);
    expect(Boolean(screen.queryByRole('button', named('Ping')))).toBe(Boolean(status));
  } finally { vi.useRealTimers(); fixture.dispose(); bridgeTransportStore.reset(); }
});

it('reserves the subjects column and scrolling height across loading, empty and results', async () => {
  const fixture = await reviewedSubjectsFixture();
  const empty = { ...fixture.saved, row_page: { next_cursor: null, has_more: false, items: [] } };
  const updated = { ...fixture.publication, publication_revision: fixture.publication.publication_revision + 1,
    publication_id: '11111111111141118111111111111111' };
  let releaseEmpty: (response: Response) => void = () => undefined;
  const first = new Promise<Response>(resolve => { releaseEmpty = resolve; });
  vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === 'POST') return fixture.evidence(init);
    return fixture.analyticsStore.getState().publication === updated ? Response.json({ ...fixture.saved, publication: updated,
      row_page: { ...fixture.saved.row_page, items: fixture.saved.row_page.items.map(row => ({ ...row,
        mentions: row.mentions.map(mention => ({ ...mention,
          reference: { ...mention.reference, report_publication: updated.publication_id },
          next: { state: 'unreadable', reference: null },
        })),
      })) } }) : first;
  }));
  try {
    const { container } = fixture.render();
    const scroll = () => container.querySelector('[data-reserved-region="conversation-subjects-content"]');
    const gridClass = inboxGrid().className;
    const expectFixedArea = () => {
      expect(columns()).toEqual(['list', 'chat', 'card']);
      expect(cardStyle().gridColumn).toBe('card');
      expect(inboxGrid().className).toBe(gridClass);
      expect(getComputedStyle(scroll()!).height).not.toBe('18rem');
      expect(getComputedStyle(scroll()!).overflowY).toBe('auto');
    };
    expectFixedArea();
    act(() => fixture.analyticsStore.setState({ publication: fixture.publication }));
    expect(scroll()!.querySelectorAll('[data-placeholder="bar"], [data-placeholder="message"]:not([data-placeholder="bar"] ~ *)')).toHaveLength(4);
    expectFixedArea();
    releaseEmpty(Response.json(empty));
    expect(await screen.findByText('Nothing raised yet')).toBeTruthy();
    expectFixedArea();
    act(() => fixture.analyticsStore.setState({ publication: updated }));
    expect(await findSubject('Ping, Raised 2 times, Alice, ')).toBeTruthy();
    expect(screen.getByText('Ping me later')).toBeTruthy();
    expectFixedArea();
  } finally { fixture.dispose(); }
});

it.each([
  ['participant_unavailable', 'The fan in this conversation couldn’t be identified.'],
  ['no_saved_sources', 'No messages are saved for this conversation.'],
  ['assessment_incomplete', 'Some of this fan’s messages haven’t been checked.'],
  ['task_not_declared', 'Subjects aren’t available for this account.'],
  ['not_prepared', 'Subjects aren’t ready yet.'],
  ['capacity', 'There wasn’t enough space to save the subjects.'],
])('shows coverage for %s instead of an empty result', async (unavailable_reason, copy) => {
  const fixture = await reviewedSubjectsFixture();
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({
    ...fixture.saved, availability: 'unavailable', unavailable_reason, normalization_sha256: null,
    effective_window: { scope: 'effective', start: null, end: null },
    row_page: { next_cursor: null, has_more: false, items: [] },
  })));
  fixture.analyticsStore.setState({ publication: fixture.publication });
  try {
    fixture.render();
    await waitFor(() => expect(screen.getByRole('region', { name: 'What you’ve talked about' }).textContent).toBe('What you’ve talked about' + copy));
    expect(screen.queryByText('Nothing raised yet')).toBeNull();
  } finally { fixture.dispose(); }
});



it('clears displayed subjects and previews when the saved report expires without paging', async () => {
  const fixture = await reviewedSubjectsFixture();
  const expires_at = new Date(Date.now() + 1_500).toISOString();
  const read = vi.fn(async () => Response.json({ ...fixture.saved, expires_at }));
  vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) =>
    init?.method === 'POST' ? fixture.evidence(init) : read()));
  fixture.analyticsStore.setState({ publication: fixture.publication });
  try {
    fixture.render();
    expect(await screen.findByText('Ping me later')).toBeTruthy();
    await waitFor(() => {
      expect(document.body.textContent).not.toMatch(/Ping|The later message/);
      expect(read).toHaveBeenCalledTimes(2);
    }, { timeout: 4_000 });
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  } finally { fixture.dispose(); }
});



it.each([
  ['operator', true],
  ['creator-ceo', false],
] as const)('keeps the regular inbox for %s without a report status', async (role, recurringWorkspace) => {
  const { useUserStore } = await import('../src/store/userStore');
  const fixture = await reviewedSubjectsFixture();
  const fetcher = vi.fn(async () => Response.json(fixture.saved));
  vi.stubGlobal('fetch', fetcher);
  useUserStore.getState().actions.setUserRole(role);
  fixture.analyticsStore.setState({ publication: fixture.publication });
  try {
    const { container } = fixture.render(recurringWorkspace);
    await screen.findByRole('region', { name: 'Alice' });
    expect(columns()).toEqual(['list', 'chat']);
    expect(container.querySelector('[data-reserved-region="inbox-insights"]')).toBeNull();
    expect(screen.queryByRole('heading', { name: 'What you’ve talked about' })).toBeNull();
    expect(fetcher).not.toHaveBeenCalled();
  } finally { fixture.dispose(); }
});

it.each([
  [null, 'Subjects aren’t ready yet.'],
  ['none', 'Subjects aren’t available for this account.'],
  ['invalid', 'Subjects couldn’t load.'],
] as const)('shows unavailable readiness in the reserved report workspace for %s', async (recovery, title) => {
  const fixture = await reviewedSubjectsFixture();
  fixture.analyticsStore.setState({
    publication: null, publicationStatus: 'unavailable',
    publicationFailure: recovery && { recovery, since: Date.now(), next: null, answer: null },
  });
  try {
    fixture.render(true);
    const pane = await screen.findByRole('region', { name: 'What you’ve talked about' });
    expect(Boolean(pane.querySelector('[data-read=resting] [data-placeholder]'))).toBe(recovery === 'invalid');
    expect(Boolean(pane.querySelector('[data-phase=closed]'))).toBe(recovery === 'invalid');
    expect(within(pane).getByText(title)).toBeTruthy();
    expect([columns(), cardStyle().gridColumn]).toEqual([['list', 'chat', 'card'], 'card']);
  } finally { fixture.dispose(); }
});

it('waits for subjects when analysis knows no sources but the chat shows messages', async () => {
  const fixture = await reviewedSubjectsFixture();
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({
    ...fixture.saved, availability: 'unavailable', unavailable_reason: 'no_saved_sources', normalization_sha256: null,
    effective_window: { scope: 'effective', start: null, end: null },
    row_page: { next_cursor: null, has_more: false, items: [] },
  })));
  fixture.analyticsStore.setState({ publication: fixture.publication });
  try {
    renderInbox(fixture.store, apiFor({ alice: page('alice', [message('m', 'Visible', AS_OF)]) }), true);
    expect(await screen.findByText('Visible')).toBeTruthy();
    expect(await screen.findByText('Subjects aren’t ready yet.')).toBeTruthy();
    expect(screen.queryByText('No messages are saved for this conversation.')).toBeNull();
  } finally { fixture.dispose(); }
});

it('preserves the spaces in saved spellings', async () => {
  const { useUserStore } = await import('../src/store/userStore');
  const fixture = await reviewedSubjectsFixture();
  useUserStore.getState().actions.setUserRole('creator-ceo');
  const [row] = fixture.saved.row_page.items;
  const [mention] = row.mentions;
  const label = 'Ping  pong';
  vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) =>
    init?.method === 'POST' ? fixture.evidence(init, label + ' match?') : Response.json({ ...fixture.saved,
      row_page: { ...fixture.saved.row_page, items: [{ ...row, label,
        mentions: [{ ...mention, literal_key: label, reference: { ...mention.reference, span: { start: 0, end: label.length } } }],
      }] },
    })));
  fixture.analyticsStore.setState({ publication: fixture.publication });
  try {
    fixture.render(true);
    const name = await screen.findByText('Ping pong');
    expect(name.firstChild!.textContent).toBe(label);
    expect(getComputedStyle(name).whiteSpace).toBe('pre-wrap');
    fireEvent.click(name);
    const heading = screen.getByRole('heading', { name: 'Ping pong' });
    expect(heading.textContent).toBe(label);
    expect(getComputedStyle(heading).whiteSpace).toBe('pre-wrap');
  } finally { fixture.dispose(); }
});

const workspaceHintKey = (account: string) => 'conversation-subjects-workspace-v1:' + account;

function pendingWorkspaceAccess() {
  let resolveAccess: (value: Response) => void = () => undefined;
  const access = new Promise<Response>(resolve => { resolveAccess = resolve; });
  const fetcher = vi.fn(async () => access);
  vi.stubGlobal('fetch', fetcher);
  return {
    fetcher,
    answer: (available: boolean) => resolveAccess(available ? Response.json({
      schema_version: 'paid-insights-pilot.v1', profile_sha256: 'a'.repeat(64),
      can_acquire_preview: false, can_preview: false, can_purchase: false, can_process: false,
    }) : new Response(null, { status: 404 })),
  };
}

describe('inbox workspace hint', () => {
  const hint = workspaceHintKey(ACCOUNT_ID);
  const otherHint = workspaceHintKey('other-creator');
  const column = () => screen.queryByRole('region', { name: 'What you’ve talked about' });
  const inboxList = () => within(screen.getByRole('list', { name: 'Conversation list' }))
    .getByRole('button', { name: /Conversation with Alice/u });

  afterEach(() => {
    localStorage.removeItem(hint);
    localStorage.removeItem(otherHint);
  });

  it('uses the remembered width without reading any saved quotes before access resolves', async () => {
    const fixture = await reviewedSubjectsFixture();
    localStorage.setItem(hint, 'true');
    fixture.analyticsStore.setState({ publication: fixture.publication, publicationStatus: 'available' });
    const { fetcher, answer } = pendingWorkspaceAccess();
    try {
      fixture.renderCheckingAccess();
      const pane = column();
      expect(pane).toBeTruthy();
      await act(async () => { await Promise.resolve(); });
      expect(fetcher).toHaveBeenCalledOnce();
      expect([showCard(), hideCard()]).toEqual([null, null]);
      await act(async () => answer(false));
      expect(column()?.parentElement).toBeTruthy();
      expect(fetcher).toHaveBeenCalledOnce();
    } finally { fixture.dispose(); }
  });

  it('immediately renders the inbox and the remembered subjects column before capability answers', async () => {
    const fixture = await reviewedSubjectsFixture();
    localStorage.setItem(hint, 'true');
    const { fetcher, answer } = pendingWorkspaceAccess();
    try {
      fixture.renderCheckingAccess();
      const listItem = inboxList();
      const pane = column();
      expect(pane).not.toBeNull();
      expect(pane!.querySelectorAll('[data-placeholder="bar"], [data-placeholder="message"]:not([data-placeholder="bar"] ~ *)')).toHaveLength(4);
      expect([columns(), cardStyle().gridColumn]).toEqual([['list', 'chat', 'card'], 'card']);
      expect(fetcher).toHaveBeenCalledExactlyOnceWith(expect.stringContaining('/paid-insights'), expect.anything());
      expect([showCard(), hideCard()]).toEqual([null, null]);
      await act(async () => answer(true));
      expect(column()).toBe(pane);
      expect(hideCard()).not.toBeNull();
      expect(inboxList()).toBe(listItem);
    } finally { fixture.dispose(); }
  });

  it('keeps geometry on a late yes until the reader opens the column', async () => {
    const fixture = await reviewedSubjectsFixture();
    localStorage.setItem(otherHint, 'true');
    const { answer } = pendingWorkspaceAccess();
    try {
      fixture.renderCheckingAccess();
      const listItem = inboxList();
      expect(column()).toBeNull();
      expect(showCard()).toBeNull();
      await act(async () => answer(true));
      expect(column()).toBeNull();
      fireEvent.click(showCard()!);
      expect(column()).not.toBeNull();
      expect(inboxList()).toBe(listItem);
      expect(localStorage.getItem(hint)).toBe('true');
    } finally { fixture.dispose(); }
  });

  it('opens the column on the next conversation after a late yes', async () => {
    const fixture = await reviewedSubjectsFixture();
    const { answer } = pendingWorkspaceAccess();
    try {
      fixture.store.applySnapshot(snapshot([conversation('alice', 'Alice', AS_OF, null),
        conversation('next', 'Example', AS_OF, null)], 2));
      renderInbox(fixture.store, apiFor({ alice: page('alice', []), next: page('next', []) }));
      await act(async () => answer(true));
      expect(column()).toBeNull();
      fireEvent.click(screen.getByRole('button', { name: /Conversation with Example/ }));
      expect(column()).not.toBeNull();
    } finally { fixture.dispose(); }
  });

  it('rechecks the fan report on return after an interrupted access read', async () => {
    const fixture = await reviewedSubjectsFixture();
    localStorage.setItem(hint, 'true');
    const read = vi.fn().mockResolvedValueOnce(new Response(null, { status: 503 }))
      .mockResolvedValueOnce(new Response(null, { status: 404 }));
    vi.stubGlobal('fetch', read);
    try {
      fixture.renderCheckingAccess();
      await act(async () => {});
      expect(column()?.querySelectorAll('[data-placeholder="bar"], [data-placeholder="message"]:not([data-placeholder="bar"] ~ *)')).toHaveLength(4);
      await act(async () => { fireEvent.focus(window); });
      await waitFor(() => expect(column()?.textContent).toContain('Subjects aren’t available for this account'));
      expect(read).toHaveBeenCalledTimes(2);
    } finally { fixture.dispose(); }
  });

  it('keeps the previous width on a late no and hides report contents', async () => {
    const fixture = await reviewedSubjectsFixture();
    localStorage.setItem(hint, 'true');
    const { answer } = pendingWorkspaceAccess();
    try {
      fixture.renderCheckingAccess();
      const listItem = inboxList();
      expect(column()).not.toBeNull();
      const rail = column()!.parentElement!;
      await act(async () => answer(false));
      expect(rail.isConnected).toBe(true);
      expect(within(rail).getByRole('heading', { name: 'What you’ve talked about' })).toBeTruthy();
      expect(column()?.textContent).toContain('Subjects aren’t available for this account.');
      expect([showCard(), hideCard()]).toEqual([null, null]);
      expect(inboxList()).toBe(listItem);
      expect(localStorage.getItem(hint)).toBe('false');
    } finally { fixture.dispose(); }
  });

  it('neither reads the workspace hint nor checks capability without analytics permission', async () => {
    const { useUserStore } = await import('../src/store/userStore');
    const fixture = await reviewedSubjectsFixture();
    useUserStore.getState().actions.setUserRole('operator');
    localStorage.setItem(hint, 'true');
    const readHint = vi.spyOn(Storage.prototype, 'getItem');
    const writeHint = vi.spyOn(Storage.prototype, 'setItem');
    const { fetcher } = pendingWorkspaceAccess();
    try {
      fixture.renderCheckingAccess();
      expect(inboxList()).toBeTruthy();
      expect(column()).toBeNull();
      expect(fetcher).not.toHaveBeenCalled();
      expect(readHint).not.toHaveBeenCalledWith(hint);
      expect(writeHint).not.toHaveBeenCalledWith(hint, expect.anything());
    } finally {
      readHint.mockRestore();
      writeHint.mockRestore();
      fixture.dispose();
    }
  });
});

it('keeps the list and an open subject while their words time out, and adds them by itself', async () => {
  const f = await openedFixture();
  f.readWords.mockImplementation(() => Response.json({ detail: { code: 'analytics_question_limit_exceeded' } }, { status: 503 }));
  try {
    await findSubject('Ping');
    vi.useFakeTimers();
    await pass(1000);
    expect(subject('Ping').textContent).not.toContain('me later');
    f.readWords.mockImplementationOnce(f.evidence);
    fireEvent.click(subject('Ping'));
    await pass(1000);
    expect(f.messages()).toHaveLength(1);
    expect(f.refresh).not.toHaveBeenCalled();
    expect(document.body.textContent).not.toMatch(/couldn’t|Try again|too long/);
    f.readWords.mockImplementation(f.evidence);
    await pass(10_000);
    expect(f.messages()).toHaveLength(2);
    expect(screen.getByText('The later message.')).toBeTruthy();
    expect(f.readSubjects).toHaveBeenCalledOnce();
  } finally { vi.useRealTimers(); f.dispose(); }
});

it('does not ask for a manual update while waiting for the fan report', async () => {
  const fixture = await reviewedSubjectsFixture();
  fixture.analyticsStore.setState({ publication: null, publicationStatus: 'pending' });
  try {
    fixture.render();
    const pane = await screen.findByRole('region', { name: 'What you’ve talked about' });
    expect(within(pane).getAllByRole('button')).toEqual([hideCard()]);
    expect(within(pane).getByRole('status').className).not.toContain('noWrap');
  } finally { fixture.dispose(); }
});

it('has one button for the card where it acts, and hands the focus over', async () => {
  const f = await openedFixture();
  const words = () => screen.getAllByText('What you’ve talked about');
  const close = () => {
    fireEvent.click(hideCard()!);
    expect(screen.queryByRole('region', { name: 'What you’ve talked about' })).toBeNull();
    expect(document.activeElement).toBe(showCard());
    expect(words()).toEqual([showCard()]);
  };
  const show = () => {
    fireEvent.click(showCard()!);
    expect(document.activeElement).toBe(hideCard());
    expect(showCard()).toBeNull();
  };
  try {
    await findSubject('Ping');
    expect(document.activeElement).toBe(document.body);
    close();
    show();
    expect(words()).toEqual([screen.getByRole('heading', { name: 'What you’ve talked about' })]);
    const button = hideCard();
    await f.open();
    expect(hideCard()).toBe(button);
    expect(screen.queryByText('What you’ve talked about')).toBeNull();
    close();
    show();
    await waitFor(() => expect(f.messages()).toHaveLength(2));
    expect(document.activeElement).toBe(hideCard());
  } finally { f.dispose(); }
});

it('opens the card below the messages on narrow screens, and hands the focus over', async () => {
  const fixture = await reviewedSubjectsFixture();
  narrowInbox();
  const { answer } = pendingWorkspaceAccess();
  try {
    fixture.renderCheckingAccess();
    fireEvent.click(within(screen.getByRole('list', { name: 'Conversation list' })).getByRole('button'));
    expect(showCard()).toBeNull();
    await act(async () => answer(true));
    expect([card(), rows()]).toEqual([null, 1]);
    fireEvent.click(showCard()!);
    expect([card() && rows(), cardStyle().gridRow, showCard()]).toEqual([2, '2', null]);
    expect(document.querySelector('[data-message-scroll]')!.closest('[hidden]')).toBeNull();
    expect(document.activeElement).toBe(hideCard());
    fireEvent.click(hideCard()!);
    expect([card(), rows()]).toEqual([null, 1]);
    expect(document.activeElement).toBe(showCard());
  } finally { fixture.dispose(); }
});

it.each([false, true])('shows an opened message in its conversation and leads back to the newest one, narrow %s', async narrow => {
  if (narrow) narrowInbox();
  const f = await openedFixture();
  try {
    const items = [message('synthetic', 'Ping', EARLIER), message('newest', 'Later', AS_OF)];
    // The page's own first read is over.
    await waitFor(() => expect(f.store.getState().messagePages.alice?.status).toBe('ready'));
    act(() => { f.store.applyMessagePage(page('alice', items)); });
    if (narrow) {
      fireEvent.click(within(screen.getByRole('list', { name: 'Conversation list' })).getByRole('button'));
      fireEvent.click(showCard()!);
    }
    await f.open();
    await waitFor(() => expect(f.messages()).toHaveLength(2));
    vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockReturnValue(900);
    fireEvent.click(within(f.messages()[1]).getByRole('button', { name: /^10 Jul, .*, show in chat$/ }));
    const row = document.querySelector<HTMLElement>('[data-message-id="synthetic"]')!;
    const marks = () => [...document.querySelectorAll('[data-message-scroll] mark')].map(item => item.textContent);
    expect(marks()).toEqual(['Ping']);
    if (narrow) {
      // The chat has the room to itself again.
      expect([card(), rows()]).toEqual([null, 1]);
      expect(document.activeElement).toBe(row);
    } else expect(f.messages()).toHaveLength(2);
    fireEvent.click(screen.getByRole('button', { name: 'Latest messages' }));
    expect(marks()).toEqual([]);
    if (narrow) {
      // The subject is still open in the card.
      fireEvent.click(showCard()!);
      expect(await screen.findByRole('button', { name: 'All subjects' })).toBeTruthy();
    }
  } finally { vi.restoreAllMocks(); f.dispose(); }
});

it.each([[503, true], [404, false]])('after a generic %i for the words of the first row, it stays: %s', async (status, stays) => {
  const fixture = await reviewedSubjectsFixture();
  const refuse = Promise.withResolvers<Response>();
  vi.stubGlobal('fetch', async (_url: string, init?: RequestInit) => init?.method === 'POST' ? refuse.promise : Response.json(fixture.saved));
  fixture.analyticsStore.setState({ publication: fixture.publication });
  try {
    fixture.render();
    await act(async () => refuse.resolve(Response.json({}, { status })));
    await waitFor(() => expect(fixture.refresh).toHaveBeenCalledTimes(stays ? 0 : 1));
    if (stays) expect(subject('Ping').textContent).not.toContain('me later');
    else expect(screen.queryByRole('button', named('Ping'))).toBeNull();
  } finally { fixture.dispose(); }
});

it.each([false, true])('keeps loaded fan pages and scroll when the publication changes, hidden %s', async hidden => {
  const f = await reviewedSubjectsFixture();
  const next = { ...f.publication, publication_revision: f.publication.publication_revision + 1,
    publication_id: '11111111111141118111111111111111' };
  const continuations: string[] = [];
  let stop: (() => void) | undefined;
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') return f.evidence(init);
    const publication = f.analyticsStore.getState().publication!;
    const second = url.includes('row_cursor=');
    const spelling = publication === next ? 'MORE' : 'More';
    if (second) continuations.push(publication.publication_id);
    const row = f.saved.row_page.items[0], mention = row.mentions[0];
    return Response.json({ ...f.saved, publication, reading: second ? null : f.saved.reading, row_page: { next_cursor: second ? null : 'next', has_more: !second,
      items: [{ ...row, subject_id: second ? 2 : 1, label: second ? spelling : row.label,
        mentions: [{ ...mention, literal_key: second ? spelling : row.label, reference: { ...mention.reference, report_publication: publication.publication_id },
          next: { state: 'not_within', reference: null } }] }] } });
  });
  f.analyticsStore.setState({ publication: f.publication });
  try {
    const { container } = f.render();
    fireEvent.click(await screen.findByRole('button', { name: 'Show more' }));
    await findSubject('More');
    const pane = container.querySelector('[data-reserved-region="conversation-subjects-content"]')!;
    pane.scrollTop = 67;
    if (hidden) {
      act(() => { stop = startWith(); });
      act(() => recheck('inbox', 'starting'));
      const grid = pane.closest('[aria-busy="true"]')!;
      expect(getComputedStyle(grid).display).not.toBe('none');
      expect(getComputedStyle(grid).visibility).toBe('hidden');
    }
    const rect = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      const top = !this.hasAttribute('data-subject') ? 50 : this.textContent?.includes('More') ? 45 : this.textContent?.includes('MORE') ? 90 : -100;
      return { top, bottom: top + 60 } as DOMRect;
    });
    act(() => f.analyticsStore.setState({ publication: next }));
    await waitFor(() => expect(continuations).toEqual([f.publication.publication_id, next.publication_id]));
    expect(pane.isConnected).toBe(true);
    await screen.findByText('MORE');
    if (stop) act(stop);
    await findSubject('MORE');
    rect.mockRestore();
    expect(pane.scrollTop).toBe(112);
  } finally { vi.restoreAllMocks(); f.dispose(); stop?.(); }
});

/** Answers the media queries for a window of `width` px, also after the returned function changes it. */
function windowOf(width: number) {
  const changes = new Set<() => void>();
  const matches = (media: string) => {
    const [, limit, unit] = /max-width:\s*([\d.]+)(px|em)/.exec(media) ?? [];
    return limit !== undefined && width <= Number(limit) * (unit === 'em' ? 16 : 1);
  };
  vi.stubGlobal('matchMedia', (media: string) => ({ get matches() { return matches(media); }, media, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: (_type: string, change: () => void) => changes.add(change), removeEventListener: (_type: string, change: () => void) => changes.delete(change) }));
  return (next: number) => act(() => { width = next; changes.forEach(change => change()); });
}
function narrowInbox() { windowOf(390); }

it('shows the card below the messages, beside the list, where three columns have no room', async () => {
  const f = await openedFixture();
  const resize = windowOf(1167);
  try {
    cleanup();
    f.render();
    const stream = document.querySelector('[data-message-scroll]')!;
    expect(screen.getByRole('list', { name: 'Conversation list' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Back to conversations' })).toBeNull();
    expect([card(), rowsIn(inboxGrid())]).toEqual([null, 1]);
    fireEvent.click(showCard()!);
    expect([columns(), cardStyle().gridColumn, cardStyle().gridRow, rowsIn(inboxGrid())]).toEqual([['list', 'chat'], 'chat', '2', 2]);
    expect(card()).toBeTruthy();
    expect(stream.closest('[hidden]')).toBeNull();
    expect(screen.getByRole('list', { name: 'Conversation list' })).toBeTruthy();
    fireEvent.click(hideCard()!);
    expect(card()).toBeNull();
    resize(1168);
    expect([columns(), cardStyle().gridColumn, rowsIn(inboxGrid())]).toEqual([['list', 'chat', 'card'], 'card', 1]);
    expect(stream.closest('[hidden]')).toBeNull();
    expect(document.querySelector('[data-message-scroll]')).toBe(stream);
  } finally { f.dispose(); }
});

it('keeps the opened conversation, and the same chat, while the window gets narrow and wide', async () => {
  const f = await reviewedSubjectsFixture();
  const resize = windowOf(1440);
  const list = () => screen.queryByRole('list', { name: 'Conversation list' });
  const back = () => screen.queryByRole('button', { name: 'Back to conversations' });
  try {
    f.render();
    fireEvent.click(within(list()!).getByRole('button'));
    const stream = document.querySelector('[data-message-scroll]')!;
    for (const width of [900, 899, 390, 899, 900, 1440]) {
      resize(width);
      expect(document.querySelector('[data-message-scroll]')).toBe(stream);
      expect([Boolean(list()), Boolean(back())]).toEqual([width >= 900, width < 900]);
    }
    resize(390);
    fireEvent.click(back()!);
    expect([Boolean(list()), Boolean(back())]).toEqual([true, false]);
  } finally { f.dispose(); }
});

it.each([[1440, 1167], [1440, 390], [1167, 1440], [1000, 899], [899, 1000], [390, 1440]])('keeps the card, its open subject and the focus from %i to %i px', async (from, to) => {
  const f = await openedFixture();
  const resize = windowOf(from);
  try {
    cleanup();
    f.render();
    fireEvent.click(listedConversation());
    if (from < 1168) fireEvent.click(showCard()!);
    await f.open();
    expect(await screen.findByText('The later message.')).toBeTruthy();
    const [way, opened, reads] = [f.back(), card(), [f.readSubjects.mock.calls.length, f.readWords.mock.calls.length]];
    resize(to);
    if (from >= 1168) {
      // The messages start with the whole height, and the focus stands on the button that opens the card.
      expect(card()).toBeNull();
      expect(document.activeElement).toBe(showCard());
      fireEvent.click(showCard()!);
    }
    expect([card() === opened, f.back() === way, screen.getByRole('heading', { level: 2, name: 'Ping' }).isConnected]).toEqual([true, true, true]);
    if (from < 1168) expect(document.activeElement).toBe(way);
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)); });
    expect([f.readSubjects.mock.calls.length, f.readWords.mock.calls.length]).toEqual(reads);
    if (from < 1168 && to >= 1168) {
      resize(from);
      expect(card()).toBeNull();
      expect(document.activeElement).toBe(showCard());
    }
  } finally { f.dispose(); }
});

it('starts a new reading of the card after the way back to the list, and reads nothing for a card that was not shown', async () => {
  const f = await openedFixture();
  narrowInbox();
  try {
    cleanup();
    f.readSubjects.mockClear();
    f.render();
    fireEvent.click(listedConversation());
    expect(f.readSubjects).not.toHaveBeenCalled();
    fireEvent.click(showCard()!);
    await f.open();
    fireEvent.click(screen.getByRole('button', { name: 'Back to conversations' }));
    expect(document.activeElement).toBe(listedConversation());
    fireEvent.click(listedConversation());
    expect(card()).toBeNull();
    fireEvent.click(showCard()!);
    expect(await findSubject('Ping')).toBeTruthy();
    expect(f.back()).toBeNull();
  } finally { f.dispose(); }
});

it.each([
  ['the way back', 390, 1000, 'Back to conversations', () => listedConversation()],
  ['the conversation', 1000, 390, null, () => screen.getByRole('button', { name: 'Back to conversations' })],
  ['the button that opens the card', 1167, 1440, 'What you’ve talked about', () => hideCard()],
  ['the button that closes the card', 1440, 1167, 'Hide what you’ve talked about', () => showCard()],
  ['the button of a closed card', 1440, 1167, 'What you’ve talked about', () => showCard()],
] as const)('hands on the focus of %s when a width takes it away', async (control, from, to, name, next) => {
  const f = await openedFixture();
  const resize = windowOf(from);
  try {
    cleanup();
    f.render();
    fireEvent.click(listedConversation());
    if (control === 'the button of a closed card') fireEvent.click(hideCard()!);
    (name === null ? listedConversation() : screen.getByRole('button', { name })).focus();
    resize(to);
    expect(next()).toBeTruthy();
    expect(document.activeElement).toBe(next());
  } finally { f.dispose(); }
});

it('leaves the focus alone when a width takes nothing away', async () => {
  const f = await reviewedSubjectsFixture();
  const resize = windowOf(1440);
  try {
    f.render();
    fireEvent.click(listedConversation());
    for (const width of [1167, 899, 390, 1000, 1440]) {
      resize(width);
      expect(document.activeElement).toBe(document.body);
    }
  } finally { f.dispose(); }
});

it('hides fan rows without moving focus from the back button while reopening', async () => {
  const f = await reviewedSubjectsFixture();
  narrowInbox();
  vi.stubGlobal('fetch', vi.fn(async () => Response.json(f.saved)));
  const stop = startWith();
  try {
    f.analyticsStore.setState({ publication: f.publication });
    f.render();
    fireEvent.click(within(screen.getByRole('list', { name: 'Conversation list' })).getByRole('button'));
    fireEvent.click(showCard()!);
    const pane = (await findSubject('Ping')).closest('[data-reserved-region="conversation-subjects-content"]')!;
    const back = screen.getByRole('button', { name: 'Back to conversations' });
    back.focus();
    expect(getComputedStyle(pane).visibility).toBe('visible');
    act(() => recheck('inbox', 'starting'));
    expect(document.activeElement).toBe(back);
    expect(getComputedStyle(back).visibility).toBe('visible');
    expect(getComputedStyle(pane).visibility).toBe('hidden');
    expect(pane.isConnected).toBe(true);
  } finally { stop(); f.dispose(); }
});

it('gives the messages and the card below them half the height each', async () => {
  const f = await reviewedSubjectsFixture();
  narrowInbox();
  try {
    f.render();
    fireEvent.click(within(screen.getByRole('list', { name: 'Conversation list' })).getByRole('button'));
    const chat = document.querySelector('[data-reserved-region="message-stream"]')!;
    // The header of the chat leads back, and the page keeps its name for the ear.
    expect(chat.contains(screen.getByRole('button', { name: 'Back to conversations' }))).toBe(true);
    expect(screen.getByRole('heading', { level: 1, name: 'Inbox' })).toBeTruthy();
    fireEvent.click(showCard()!);
    expect(getComputedStyle(chat.parentElement!).gridTemplateRows).toBe('minmax(0, 1fr) minmax(0, 1fr)');
    expect([getComputedStyle(chat).gridRow, cardStyle().gridRow]).toEqual(['1', '2']);
    expect(getComputedStyle(card()!).flexGrow).toBe('1');
  } finally { f.dispose(); }
});

it.each([['closed', 390], ['open', 390], ['closed', 1000], ['open', 1000]] as const)('returns keyboard focus to the way back or the conversation after a late no with a card that is %s at %i px', async (state, width) => {
  const f = await reviewedSubjectsFixture();
  windowOf(width);
  const hint = workspaceHintKey(ACCOUNT_ID);
  localStorage.setItem(hint, 'true');
  const { answer } = pendingWorkspaceAccess();
  try {
    f.renderCheckingAccess();
    fireEvent.click(within(screen.getByRole('list', { name: 'Conversation list' })).getByRole('button'));
    showCard()!.focus();
    if (state === 'open') fireEvent.click(showCard()!);
    expect(document.activeElement).toBe(state === 'open' ? hideCard() : showCard());
    await act(async () => answer(false));
    expect(document.activeElement).toBe(width === 390 ? screen.getByRole('button', { name: 'Back to conversations' })
      : within(screen.getByRole('list', { name: 'Conversation list' })).getByRole('button'));
    expect([card(), showCard(), rows()]).toEqual([null, null, 1]);
  } finally { localStorage.removeItem(hint); f.dispose(); }
});

async function pendingFanReplacement(empty = false, expires = false) {
  const f = await reviewedSubjectsFixture();
  const next = { ...f.publication, publication_revision: f.publication.publication_revision + 1,
    publication_id: '11111111111141118111111111111111' };
  const page = { next_cursor: null, has_more: false, items: [] };
  const first = { ...f.saved, expires_at: expires ? new Date(Date.now() + 60_000).toISOString() : null,
    row_page: empty ? page : f.saved.row_page };
  let release!: () => void;
  let signal: AbortSignal | undefined;
  vi.stubGlobal('fetch', async (_url: string, init?: RequestInit) => {
    if (init?.method === 'POST') return f.evidence(init);
    if (f.analyticsStore.getState().publication !== next) return Response.json(first);
    signal = init?.signal ?? undefined;
    return new Promise<Response>(resolve => { release = () => resolve(Response.json({ ...f.saved, publication: next, row_page: page })); });
  });
  f.analyticsStore.setState({ publication: f.publication });
  return { ...f, signal: () => signal, finish: () => release(), replace: async () => {
    f.render();
    await screen.findByText(empty ? 'Nothing raised yet' : 'Ping me later');
    act(() => f.analyticsStore.setState({ publication: next }));
    await waitFor(() => expect(signal).toBeDefined());
  } };
}

it.each([false, true])('keeps previous fan results during replacement with empty=%s', async empty => {
  const f = await pendingFanReplacement(empty);
  try {
    await f.replace();
    const previous = screen.getByText(empty ? 'Nothing raised yet' : 'Ping me later');
    expect(getComputedStyle(previous).visibility).toBe('visible');
    expect(Boolean(screen.queryByRole('button', named('Ping')))).toBe(!empty);
    expect(screen.queryByText('Finding subjects…')).toBeNull();
    await act(async () => f.finish());
    expect(getComputedStyle(await screen.findByText('Nothing raised yet')).visibility).toBe('visible');
  } finally { f.dispose(); }
});

it.each(['before', 'after'])('lets the expiry of the shown report count only %s its replacement arrives', async when => {
  const f = await pendingFanReplacement(false, true);
  const timers = vi.spyOn(globalThis, 'setTimeout');
  const cancelled = vi.spyOn(globalThis, 'clearTimeout');
  try {
    await f.replace();
    const index = timers.mock.calls.findIndex(([, ms]) => ms && ms > 50000 && ms <= 60000);
    expect(index).toBeGreaterThanOrEqual(0);
    expect(timers.mock.calls.filter(([, ms]) => ms && ms > 50000 && ms <= 60000)).toHaveLength(1);
    const callback = timers.mock.calls[index][0] as () => void;
    const first = f.signal();
    const arrive = async () => {
      await act(async () => f.finish());
      expect(await screen.findByText('Nothing raised yet')).toBeTruthy();
    };
    if (when === 'after') await arrive();
    expect(cancelled.mock.calls.some(([timer]) => timer === timers.mock.results[index].value)).toBe(when === 'after');
    const clock = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 65_000);
    act(() => callback());
    clock.mockRestore();
    expect(screen.queryByRole('button', named('Ping'))).toBeNull();
    expect(first?.aborted).toBe(when === 'before');
    expect(f.signal() === first).toBe(when === 'after');
    if (when === 'before') await arrive();
    expect(screen.getByText('Nothing raised yet')).toBeTruthy();
  } finally { vi.restoreAllMocks(); f.dispose(); }
});

it('keeps focus on a conversation without announcing a stale unread count', async () => {
  const stop = startWith();
  try {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.applySnapshot(snapshot([conversation('sample', 'Example', AS_OF, null, 3)]));
    renderInbox(store, apiFor({ sample: page('sample', []) }), false);
    const row = await screen.findByRole('button', { name: /Conversation with Example, 3 unread/ });
    row.focus();
    act(() => recheck('inbox', 'starting'));
    expect(document.activeElement).toBe(row);
    expect(row.getAttribute('aria-label')).toBe('Opening your inbox…');
    expect(getComputedStyle(within(row).getByText('3')).visibility).toBe('hidden');
    expect(screen.getByRole('button', { name: 'Unread' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'All' })).toBeTruthy();
  } finally { cleanup(); stop(); vi.unstubAllGlobals(); }
});

it.each(['fatal', 'unavailable'])('prioritizes %s over startup and moves focus outside the grid', async mode => {
  const stop = startWith();
  try {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.applySnapshot(snapshot([conversation('sample', 'Example', AS_OF, null, 3)]));
    renderInbox(store, apiFor({ sample: page('sample', []) }), false);
    const row = await screen.findByRole('button', { name: /Conversation with Example/ });
    row.focus();
    act(() => {
      recheck('inbox', 'starting');
      if (mode === 'fatal') store.setProtocolError({ code: 'validation_failed', fatal: true, retryable: false, detail: 'Unavailable', related_message_id: null });
      else store.setSystem({ creator_account_id: ACCOUNT_ID, processing_mode: 'realtime', readiness: 'unavailable', updated_at: AS_OF, detail: null });
    });
    expect(row.isConnected).toBe(false);
    expect(screen.queryByText('Opening your inbox…')).toBeNull();
    const feedback = mode === 'fatal' ? screen.getByRole('alert') : screen.getByText('Conversations aren’t available for this account.');
    expect(document.activeElement!.contains(feedback)).toBe(true);
    if (mode === 'fatal') expect(feedback.textContent).toContain('The connection stopped.');
  } finally { cleanup(); stop(); vi.unstubAllGlobals(); }
});

it.each([
  ['damaged', 'realtime', 'projection_damaged'],
  ['refused', 'realtime', null],
  ['failing', 'resyncing', 'projection_failed'],
] as const)('says what a %s inbox means for the list', async (name, processing_mode, detail) => {
  const store = createBridgeTransportStore();
  store.bindAccount(ACCOUNT_ID);
  store.setConnection('connected');
  store.applySnapshot(snapshot([conversation('sample', 'Example', AS_OF, null, 3)]));
  const api = apiFor({ sample: page('sample', [message('one', 'Kept message', AS_OF)]) });
  renderInbox(store, api, false);
  render(<PageHeader />);
  await screen.findByText('Kept message');
  const row = screen.getByRole('button', { name: /Conversation with Example/ });
  row.focus();
  const system = { creator_account_id: ACCOUNT_ID, processing_mode, updated_at: AS_OF, detail };
  act(() => store.setSystem({ ...system, readiness: 'unavailable' }));
  expect(pageStatus()).toEqual(emptyHeader);
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  expect(screen.queryAllByText(/Quit the app/)).toHaveLength(name === 'damaged' ? 1 : 0);
  if (!detail) {
    expect(screen.queryByRole('button', { name: /Conversation with Example/ })).toBeNull();
    expect(document.activeElement!.contains(screen.getByText('Conversations aren’t available for this account.'))).toBe(true);
    return;
  }
  expect(screen.getByRole('button', { name: 'Conversations couldn’t update. Show details' })).toBeTruthy();
  expect(document.activeElement).toBe(row);
  expect(screen.getByText('Kept message')).toBeTruthy();
  act(() => store.setSystem({ ...system, processing_mode: 'realtime', readiness: 'ready', detail: null }));
  expect(screen.queryByRole('alert')).toBeNull();
  expect(document.activeElement).toBe(row);
  expect(api.getPage).toHaveBeenCalledOnce();
});

it('keeps the open chat under a failed start and returns to its place and focus', async () => {
  const stop = startWith();
  try {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.applySnapshot(snapshot([conversation('sample', 'Example', AS_OF, null, 3)]));
    renderInbox(store, apiFor({ sample: page('sample', [message('one', 'Kept message', AS_OF)]) }), false);
    const row = await screen.findByRole('button', { name: /Conversation with Example/ });
    await screen.findByText('Kept message');
    const reading = document.querySelector<HTMLElement>('[data-reading-viewport]')!;
    reading.scrollTop = 42;
    row.focus();
    act(() => recheck('inbox', 'unavailable'));
    expect(document.activeElement!.contains(screen.getByRole('button', { name: /Conversations couldn’t load/ }))).toBe(true);
    expect(screen.queryByRole('button', { name: /Conversation with Example/ })).toBeNull();
    act(() => stop.push());
    expect(screen.queryByRole('alert')).toBeNull();
    expect(document.activeElement).toBe(row);
    expect(document.querySelector('[data-reading-viewport]')).toBe(reading);
    expect(reading.scrollTop).toBe(42);
  } finally { cleanup(); stop(); vi.unstubAllGlobals(); }
});

it('keeps the viewport and an open subject across a same-session renewal and reconnect', async () => {
  const f = await reviewedSubjectsFixture();
  const read = vi.fn(async (url: string, init?: RequestInit) => init?.method === 'POST'
    ? f.evidence(init) : Response.json(f.saved));
  vi.stubGlobal('fetch', read);
  const stop = startReadiness(vi.fn(), 'scope');
  const publish = (findings: 'ready' | 'starting') => acceptReadiness({ binding: 'scope', inbox: 'ready', findings, analytics: 'starting' });
  publish('ready');
  f.analyticsStore.setState({ publication: f.publication, publicationStatus: 'available' });
  try {
    f.render();
    await screen.findByText('Ping me later');
    fireEvent.click(subject('Ping'));
    await screen.findByRole('heading', { name: 'Ping' });
    const pane = document.querySelector<HTMLElement>('[data-reserved-region="conversation-subjects-content"]')!;
    pane.scrollTop = 42;
    act(() => { publish('starting'); });
    const check = () => {
      expect(pane.isConnected).toBe(true);
      expect(pane.scrollTop).toBe(42);
      expect(document.body.textContent).not.toMatch(/Ping|The later message|Finding what|Getting your report/);
      expect(document.activeElement).toBe(screen.getByRole('group', { name: 'Updating' }));
    };
    check();
    const session = f.store.getState().session!;
    act(() => f.store.markDisconnected(true));
    check();
    act(() => {
      f.store.acceptSession({ ...session, connection_id: 'back' });
      f.store.applySnapshot(snapshot([conversation('alice', 'Alice', AS_OF, null)]));
      publish('ready');
    });
    expect(await screen.findByRole('heading', { name: 'Ping' })).toBeTruthy();
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'All subjects' }));
    expect(pane.scrollTop).toBe(42);
  } finally { f.dispose(); stop(); }
});

it.each(['the list', 'an open subject'])('says in %s what is coming while the mentions are renewed', async place => {
  const f = await reviewedSubjectsFixture();
  const read = vi.fn(async (url: string, init?: RequestInit) => init?.method === 'POST'
    ? f.evidence(init) : Response.json(f.saved));
  vi.stubGlobal('fetch', read);
  const stop = startReadiness(vi.fn(), 'scope');
  const publish = (findings: 'ready' | 'starting') => acceptReadiness({ binding: 'scope', inbox: 'ready', findings, analytics: 'starting' });
  publish('ready');
  f.analyticsStore.setState({ publication: f.publication, publicationStatus: 'available' });
  const heard = announcements();
  try {
    f.render();
    await screen.findByText('Ping me later');
    subject('Ping').focus();
    if (place === 'an open subject') {
      fireEvent.click(subject('Ping'));
      await waitFor(() => expect(document.querySelectorAll('[data-mention]')).toHaveLength(2));
    }
    const focused = document.activeElement!.textContent;
    heard.said.length = 0;
    vi.useFakeTimers();
    act(() => { publish('starting'); });
    const slot = document.querySelector('[data-reserved-region="conversation-subjects-content"] > [data-result-slot]')!;
    expect(slot.firstElementChild!.getAttribute('aria-hidden')).toBe('true');
    expect(slot.querySelectorAll('[data-placeholder="bar"], [data-placeholder="message"]:not([data-placeholder="bar"] ~ *)')).toHaveLength(4);
    expect(slot.textContent).toBe('');
    expect(document.activeElement).toBe(screen.getByRole('group', { name: 'Updating' }));
    expect(document.activeElement).toBe(slot);
    await longGap('Finding subjects…', heard.said);
    act(() => { publish('ready'); });
    await pass(1000);
    vi.useRealTimers();
    expect(document.body.textContent).toContain('Ping');
    expect(document.activeElement?.textContent).toBe(focused);
    expect(screen.queryByRole('group', { name: 'Updating' })).toBeNull();
    expect(document.body.textContent).not.toContain('Finding subjects…');
    expect(heard.said).toHaveLength(1);
  } finally { vi.useRealTimers(); heard.stop(); f.dispose(); stop(); }
});

/** An open subject of a fan with two conversations. The Summary is ready until then and never after. */
async function removalFixture() {
  const f = await reviewedSubjectsFixture();
  f.saved.conversations = ['alice', 'alice-second'];
  f.store.applySnapshot({ ...snapshot([conversation('alice', 'Alice', AS_OF, null), conversation('carol', 'Carol', AS_OF, null)]), removals: 0 });
  const read = vi.fn((): Response | Promise<Response> => Response.json(f.saved));
  vi.stubGlobal('fetch', async (_url: string, init?: RequestInit) => init?.method === 'POST' ? f.evidence(init) : read());
  const stop = startReadiness(vi.fn(), 'scope');
  let analytics: 'ready' | 'starting' = 'ready';
  let known: Removals = { removals: 0, removed_since: 0, removed: {} };
  // The Summary starts again after a removal. Without names, the removed messages can be of every conversation.
  const report = (findings: 'ready' | 'starting', removed?: Record<string, number>) => act(() => {
    if (removed) known = { removals: Math.max(...Object.values(removed)), removed_since: 0, removed };
    else if (findings === 'starting') known = { removals: known.removals! + 1, removed_since: known.removals! + 1 };
    acceptReadiness({ binding: 'scope', inbox: 'ready', findings, analytics, ...known });
    f.analyticsStore.setState(findings === 'ready' ? { publication: f.publication, publicationStatus: 'available' }
      : { publication: null, publicationStatus: 'renewing' });
  });
  report('ready');
  renderInbox(f.store, apiFor({ alice: page('alice', []), carol: page('carol', []) }), true);
  await screen.findByText('Ping me later');
  fireEvent.click(subject('Ping'));
  await waitFor(() => expect(document.querySelectorAll('[data-mention]')).toHaveLength(2));
  await act(async () => new Promise(resolve => setTimeout(resolve, 500)));
  analytics = 'starting';
  const heard = announcements();
  return { ...f, read, report, said: heard.said,
    refuse: () => read.mockImplementation(() => Response.json({ detail: { code: 'report_waiting_for_capture', availability: 'building' } }, { status: 503 })),
    answer: () => read.mockImplementation(() => Response.json(f.saved)),
    gone: () => expect(document.body.textContent).not.toMatch(/Ping|The later message/),
    back: async () => {
      expect(await screen.findByRole('heading', { name: 'Ping' })).toBeTruthy();
      expect(await screen.findByText('The later message.')).toBeTruthy();
    },
    dispose: () => { vi.useRealTimers(); heard.stop(); f.dispose(); stop(); } };
}

it('leaves an open subject alone and opens the list of another fan while messages of a third are removed', async () => {
  const f = await removalFixture();
  try {
    const shown = document.body.innerHTML;
    vi.useFakeTimers();
    for (const removed of [{ bob: 1 }, { bob: 2, 'bob-second': 3 }]) {
      f.report('starting', removed);
      expect(document.body.innerHTML).toBe(shown);
      for (let second = 0; second < 30; second++) await pass(1000);
      expect(document.body.innerHTML).toBe(shown);
      f.report('ready');
      await pass(1000);
      expect(document.body.innerHTML).toBe(shown);
    }
    expect(f.read).toHaveBeenCalledOnce();
    expect(f.said).toEqual([]);
    vi.useRealTimers();
    fireEvent.click(screen.getByRole('button', { name: 'All subjects' }));
    f.report('starting', { bob: 4 });
    f.saved.conversations = ['carol'];
    fireEvent.click(screen.getByRole('button', { name: /Conversation with Carol/ }));
    await waitFor(() => expect(f.read).toHaveBeenCalledTimes(2));
    expect(await findSubject('Ping')).toBeTruthy();
  } finally { f.dispose(); }
});

it.each([
  ['in its conversation', { alice: 1 }],
  ['in another conversation with this fan', { bob: 1, 'alice-second': 2 }],
  ['that names no conversation', undefined],
])('clears an open subject for a removal %s and opens it again before the Summary', async (_case, removed) => {
  const f = await removalFixture();
  try {
    vi.useFakeTimers();
    const close = hideCard()!;
    act(() => close.focus());
    f.refuse();
    f.report('starting', removed);
    f.gone();
    for (let second = 0; second < 20; second++) { await pass(1000); f.gone(); }
    expect(document.body.textContent).toContain('Finding subjects…');
    expect(document.body.textContent).not.toMatch(/couldn’t/);
    f.answer();
    f.report('ready');
    await pass(1000);
    vi.useRealTimers();
    await f.back();
    expect(document.activeElement).toBe(close);
  } finally { f.dispose(); }
});

it('clears the words of both sides in the list for a removal, and only what is left comes back', async () => {
  const f = await removalFixture();
  try {
    const [newest, { next }] = f.saved.row_page.items[0].mentions;
    newest.next = { state: 'found', reference: { ...next.reference!, sent_at: AS_OF } };
    f.report('starting', { alice: 1 });
    fireEvent.click(await screen.findByRole('button', { name: 'All subjects' }));
    await screen.findByText('Ping me later');
    expect(screen.getByText('The later message.')).toBeTruthy();
    expect(screen.getByText(/^You wrote next/)).toBeTruthy();
    f.refuse();
    f.report('starting', { alice: 2 });
    f.gone();
    expect(screen.queryByText(/^You wrote next/)).toBeNull();
    newest.next = { state: 'unreadable', reference: null };
    f.answer();
    f.report('ready');
    await screen.findByText('Ping me later');
    expect(screen.queryByText('The later message.')).toBeNull();
    expect(screen.queryByText(/^You wrote next/)).toBeNull();
  } finally { f.dispose(); }
});

it('clears an open subject with the list that comes before the state of a removal', async () => {
  const f = await removalFixture();
  try {
    const shown = document.body.innerHTML;
    act(() => acceptList({ removals: 1, removed_since: 0, removed: { bob: 1 } }));
    expect(document.body.innerHTML).toBe(shown);
    f.refuse();
    act(() => acceptList({ removals: 2, removed_since: 0, removed: { bob: 1, alice: 2 } }));
    f.gone();
  } finally { f.dispose(); }
});

it('clears an open subject for every later removal of this fan and for no repeated one', async () => {
  const f = await removalFixture();
  try {
    f.report('starting', { alice: 1 });
    f.gone();
    // The messages of this fan are gone, and others are still being removed.
    await f.back();
    const reads = f.read.mock.calls.length;
    f.report('starting', { alice: 1, bob: 2 });
    await f.back();
    expect(f.read).toHaveBeenCalledTimes(reads);
    f.report('starting', { alice: 3, bob: 2 });
    f.gone();
    await f.back();
    expect(f.read.mock.calls.length).toBeGreaterThan(reads);
  } finally { f.dispose(); }
});

it.each([
  ['no removal', true, (f: Awaited<ReturnType<typeof removalFixture>>) => f.report('ready')],
  ['a removal that names another fan', true, (f: Awaited<ReturnType<typeof removalFixture>>) => f.report('starting', { bob: 1 })],
  ['a removal that names this fan', false, (f: Awaited<ReturnType<typeof removalFixture>>) => f.report('ready', { alice: 1 })],
  ['a removal that names nobody', false, (f: Awaited<ReturnType<typeof removalFixture>>) => f.report('starting')],
])('after a lost connection, %s keeps an open subject: %s', async (_case, kept, frame) => {
  const f = await removalFixture();
  try {
    const shown = document.body.innerHTML;
    act(() => connectionLost());
    expect(document.body.innerHTML).toBe(shown);
    frame(f);
    if (kept) expect(document.body.innerHTML).toBe(shown);
    else {
      f.gone();
      f.report('ready');
      await f.back();
    }
    expect(f.read).toHaveBeenCalledTimes(kept ? 1 : 2);
  } finally { f.dispose(); }
});

it.each(['after', 'during'])('clears every shown page for a late removal %s the read of the last one', async order => {
  const f = await removalFixture();
  try {
    // The conversation left the fan between the pages, and only the first page still shows it.
    const [row] = JSON.parse(JSON.stringify(f.saved.row_page.items).replaceAll('"Ping"', '"Second"'));
    const held = Promise.withResolvers<Response>();
    f.read.mockImplementation(() => held.promise);
    fireEvent.click(screen.getByRole('button', { name: 'All subjects' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Show more' }));
    const last = () => act(async () => held.resolve(Response.json({ ...f.saved, reading: null, conversations: ['alice'],
      row_page: { next_cursor: null, has_more: false, items: [{ ...row, subject_id: 2 }] } })));
    if (order === 'after') {
      await last();
      expect(await findSubject('Second')).toBeTruthy();
      expect(subject('Ping')).toBeTruthy();
    }
    f.report('starting', { 'alice-second': 1 });
    if (order === 'during') await last();
    f.gone();
  } finally { f.dispose(); }
});

it('clears an open subject when the next read of the list is refused', async () => {
  const f = await removalFixture();
  try {
    f.refuse();
    act(() => f.analyticsStore.setState({ publication: { ...f.publication, publication_id: '11111111111141118111111111111111' } }));
    await waitFor(f.gone);
    f.answer();
    f.report('ready');
    await act(async () => new Promise(resolve => setTimeout(resolve, 2500)));
    await f.back();
  } finally { f.dispose(); }
});

it.each([[undefined, 'Quit the app from its icon next to the clock, then open it again.'], [true, null]] as const)(
  'asks for a restart on the fan card only when the program does not try again, retrying %s', async (retrying, words) => {
    const f = await reviewedSubjectsFixture();
    vi.stubGlobal('fetch', async () => Response.json(f.saved));
    const stop = startWith({ findings: 'unavailable', retrying });
    try {
      renderInbox(f.store, apiFor({ alice: page('alice', []) }), true);
    if (words) expect(await screen.findByText(words)).toBeTruthy();
    else expect(await screen.findByRole('button', { name: /Subjects couldn’t load/ })).toBeTruthy();
      act(() => stop.push({ retrying: undefined }));
    expect(screen.queryByRole('button', { name: /Subjects couldn’t load/ })).toBeNull();
    } finally { stop(); f.dispose(); }
  });

it('names the fan’s subjects, not a report, and keeps trying by itself when the card can’t open them', async () => {
  const f = await reviewedSubjectsFixture();
  const words = 'Subjects couldn’t load.';
  const read = vi.fn(async (): Promise<Response> => new Response(null, { status: 500 }));
  vi.stubGlobal('fetch', async (_url: string, init?: RequestInit) => init?.method === 'POST' ? f.evidence(init) : read());
  f.analyticsStore.setState({ publication: f.publication, publicationStatus: 'available' });
  vi.useFakeTimers();
  try {
    f.render();
    const wait = async (seconds: number) => { while (seconds--) await pass(1000); };
    await wait(11);
    expect(read).toHaveBeenCalledTimes(3);
    expect(screen.getByText(words).getAttribute('role')).toBe('status');
    await wait(2);
    expect(screen.getByRole('button', { name: 'Subjects couldn’t load. Show details' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(screen.queryByText(/saved report/)).toBeNull();
    await wait(2);
    expect(read).toHaveBeenCalledTimes(4);
    expect(screen.getByRole('button', { name: 'Subjects couldn’t load. Show details' })).toBeTruthy();
    read.mockImplementation(async () => Response.json(f.saved));
    await wait(18);
    expect(subject('Ping')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Subjects couldn’t load/ })).toBeNull();
  } finally { vi.useRealTimers(); f.dispose(); }
});

it('keeps an open subject through a publication of the same messages without reading their words again', async () => {
  const f = await openedFixture();
  try {
    await f.open();
    await waitFor(() => expect(f.messages()).toHaveLength(2));
    const shown = document.body.innerHTML;
    const { publication, next } = f.replacement();
    f.readSubjects.mockImplementation(() => Response.json(next));
    act(() => f.analyticsStore.setState({ publication }));
    const busy = () => f.pane().getAttribute('aria-busy');
    expect(document.body.innerHTML).toBe(shown.replace(/(aria-busy=")false("[^>]*conversation-subjects-content)/, '$1true$2'));
    await waitFor(() => expect(busy()).toBe('false'));
    expect(document.body.innerHTML).toBe(shown);
    expect(f.readSubjects).toHaveBeenCalledTimes(2);
    expect(f.readWords).toHaveBeenCalledTimes(3);
  } finally { f.dispose(); }
});

it.each([true, false])('reopens the same chat after dropping the message target while waiting for a repeat = %s', async waiting => {
  const store = createBridgeTransportStore();
  store.bindAccount(ACCOUNT_ID);
  store.setConnection('connected');
  store.applySnapshot(snapshot([conversation('alice', 'Alice', AS_OF, null)]));
  const api = apiFor({ alice: page('alice', []) });
  if (waiting) api.getPage.mockRejectedValueOnce(new TypeError());
  else api.getPage.mockReturnValueOnce(new Promise(() => {}));
  render(<ThemeProvider theme={theme}>
    <MemoryRouter initialEntries={['/inbox?conversation=alice&message=m']}>
      <OperatorInboxView messageApi={api} store={store} recurringWorkspace={false} />
    </MemoryRouter>
  </ThemeProvider>);
  await act(async () => {});
  expect(api.getPage).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole('button', { name: /Conversation with Alice/ }));
  await act(async () => {});
  expect(api.getPage).toHaveBeenCalledTimes(2);
  expect(store.getState().messagePages.alice.status).toBe('ready');
});

it('dates a nonfatal connection error once and keeps the selected conversation', async () => {
  const store = createBridgeTransportStore();
  store.bindAccount(ACCOUNT_ID);
  store.setConnection('connected');
  store.applySnapshot(snapshot([conversation('sample', 'Example', AS_OF, null, 3)]));
  renderInbox(store, apiFor({ sample: page('sample', [message('one', 'Kept message', AS_OF)]) }), false);
  await screen.findByText('Kept message');
  const issue = { code: 'internal_error', fatal: false, retryable: true, detail: 'Private', related_message_id: null } as const;
  act(() => store.setProtocolError(issue));
  const when = store.getState().protocolError!.since;
  expect(when).toEqual(expect.any(Number));
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 10)); store.setProtocolError(issue); });
  expect(store.getState().protocolError!.since).toBe(when);
  expect(screen.getByText('Kept message')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Conversations couldn’t update. Show details' }));
  const dialog = screen.getByRole('dialog');
  expect(dialog.textContent).toMatch(/internal_error · \d+:\d+/);
  expect(dialog.textContent).not.toContain('Private');
  expect(within(dialog).getByRole('button', { name: 'Copy details' })).toBeTruthy();
});
