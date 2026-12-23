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
  AnalyticsMetric,
  ConversationCoverage,
  ConversationSummary,
  MessagePageResponse,
  MessageView,
  StateSnapshotPayload,
} from '../src/protocol';
import type { MessageApi } from '../src/services/messageApi';
import { acceptReadiness, checkConnectionReadiness, recheck, startReadiness } from '../src/services/startupReadiness';
import { createBridgeTransportStore } from '../src/store/transportStore';
import { theme } from '../src/theme';
import OperatorInboxView from '../src/views/OperatorInboxView';
import { announcements, longGap, pass } from './renewal';

const ACCOUNT_ID = 'creator-account';
const AS_OF = '2026-07-18T13:00:00Z';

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

describe('OperatorInboxView summary and REST-page integration', () => {
  it('shows only the connection issue when the initial inbox read fails', () => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.setConnection('error');
    renderInbox(store, apiFor({}));
    expect(screen.getByRole('alert').textContent).toContain('Conversations didn’t load.');
    expect(screen.queryByRole('status', { name: 'Loading conversations' })).toBeNull();
    expect(screen.queryByText('Loading messages…')).toBeNull();
    expect(screen.queryByText('No conversations to show')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /Inbox details/i }));
    expect(screen.getByRole('dialog').textContent).toContain('connection');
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
    expect(screen.getByRole('alert').textContent).toMatch(/didn’t load|connection stopped/);
    expect(screen.queryByText(/Refreshing conversations|Finish setup to see|No conversations to show|Loading conversations/)).toBeNull();
    expect(screen.queryByRole('list', { name: 'Conversation list' })).toBeNull();
  });

  it('renders loading state before the bounded state snapshot exists', () => {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);

    renderInbox(store, apiFor({}));

    expect(screen.getByRole('status', { name: 'Loading conversations' }).children).toHaveLength(4);
    expect(screen.queryByRole('textbox', { name: 'Search conversations' })).toBeNull();
    expect(screen.queryByRole('group', { name: 'Filter conversations' })).toBeNull();
    expect(screen.getByText('Loading messages…')).toBeTruthy();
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
    expect(screen.queryByText('Connection interrupted')).toBeNull();
    expect(screen.getByText('Still visible')).toBeTruthy();
    await waitFor(() => expect(store.getState().liveFreshness.status).toBe('delayed'));
  });
});

describe('OperatorInboxView projection reason presentation', () => {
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

    const alert = screen.getByRole('alert');
    expect(alert.textContent).toContain('Conversations didn’t load.');
    expect(alert.textContent).toContain('Quit the app from its tray icon');
    expect(alert.textContent).not.toContain(reason);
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
    expect(screen.getByRole('alert').textContent).toContain('The app tries to reconnect automatically.');
    expect(messageApi.getPage).not.toHaveBeenCalled();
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
    const alert = screen.getByRole('alert');
    expect(alert.textContent).toContain('Updates unavailable');
    expect(alert.textContent).toContain('Showing your last conversations.');
    expect(alert.textContent).not.toMatch(/reconnecting|paused|until|will/iu);
    expect(screen.getByText('Retained message')).toBeTruthy();
    expect(messageApi.getPage).toHaveBeenCalledTimes(1);
  });

  it.each(['pending', 'degraded'] as const)(
    'does not claim retained conversations for an empty %s projection',
    (status) => {
      const store = createBridgeTransportStore();
      store.bindAccount(ACCOUNT_ID);
      const ready = snapshot([]);
      store.applySnapshot({
        ...ready,
        coverage: { ...ready.coverage, status: 'complete', phase: 'complete' },
        projection: { ...ready.projection, status, projected_revision: 6, reason: 'projection_lag' },
      });
      renderInbox(store, apiFor({}));

      expect(screen.getByText('Catching up').closest('[role="status"]')?.textContent).toBe(
        'Catching up',
      );
      expect(screen.getByText('No conversations to show')).toBeTruthy();
    },
  );

  it.each(['pending', 'degraded'] as const)(
    'describes the actual retained conversation for a %s projection without claiming an update is running',
    async (status) => {
      const store = createBridgeTransportStore();
      store.bindAccount(ACCOUNT_ID);
      const preview = message('pending-preview', 'Pending preview', AS_OF);
      const ready = snapshot([conversation('pending', 'Pending Fan', AS_OF, preview)]);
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

      act(() => store.applySnapshot({
        ...ready,
        projection: { ...ready.projection, status, canonical_revision: 8, reason: 'projection_lag' },
      }));
      const alert = screen.getByText('Catching up').closest('[role="status"]')!;
      expect(alert.textContent).toContain('Catching up');
      expect(alert.textContent).toContain('Showing your last conversations.');
      expect(alert.textContent).not.toMatch(/being added|updating|will/iu);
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
    expect(screen.getByRole('alert').textContent).toBe('Updates unavailable');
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
    row_page: { next_cursor: more ? 'next' : null, has_more: more, items: [{
      subject_id, label, occurrences: 1, messages: 1, last_seen: AS_OF,
      mentions: [{ literal_key: label, sent_at: AS_OF, next: more ? { state: 'found', reference: following } : { state: 'none_yet', reference: null },
        reference: { account_ref, conversation_ref: 'c1:' + 'a'.repeat(64), message_ref: 'm1:' + (more ? 'b' : 'e').repeat(64),
          source_revision: publication.source_revision, source_version_digest: 'sha256:' + 'c'.repeat(64),
          sent_at: AS_OF, span: { start: 0, end: label.length }, report_publication: publication.publication_id } }],
    }] },
  });
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') {
      const reference = JSON.parse(String(init.body));
      return Response.json({ reference, text: reference.span ? 'Custom video' : 'The next saved message.',
        direction: reference.span ? 'inbound' : 'outbound', checked_at: AS_OF,
        location: { conversation_id: 'alice', message_id: 'synthetic' }, browser_span: reference.span });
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
    const subjects = await screen.findByRole('region', { name: 'What this fan raised' });
    expect(await within(subjects).findByRole('heading', { name: 'Custom video' })).toBeTruthy();
    const { formatDateLabel } = await import('../src/analytics/formatAnalytics');
    const day = formatDateLabel(AS_OF);
    expect(within(subjects).getByText(/^1 time · last /u).textContent).toBe('1 time · last ' + day);
    const quote = within(subjects).getByRole('button', { name: /^Custom video ·/u });
    expect(quote.textContent).toBe('Custom video · ' + day);
    expect(quote.getAttribute('aria-label')).toBe('Custom video · ' + day + ' · Quote 1');
    expect(within(subjects).getByRole('button', { name: /^Next from you after Custom video/ })).toBeTruthy();
    expect(await within(subjects).findByText('The next saved message.')).toBeTruthy();
    fireEvent.click(within(subjects).getByRole('button', { name: /^Next from you after Custom video/ }));
    const nextDialog = await screen.findByRole('dialog', { name: 'Saved message' });
    expect(await within(nextDialog).findByText('The next saved message.')).toBeTruthy();
    fireEvent.click(within(nextDialog).getByRole('button', { name: 'Close' }));
    fireEvent.click(await within(subjects).findByRole('button', { name: /^Custom video ·/u }));
    const dialog = await screen.findByRole('dialog', { name: 'Saved message' });
    expect((await within(dialog).findByText('Custom video')).tagName).toBe('MARK');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close' }));
    expect(within(subjects).getByText(/^Covers messages since /u)).toBeTruthy();
    fireEvent.click(await within(subjects).findByRole('button', { name: 'Show more' }));
    expect(await within(subjects).findByRole('heading', { name: 'Another subject' })).toBeTruthy();
    expect(within(subjects).getByRole('heading', { name: 'Custom video' })).toBeTruthy();
    expect(within(subjects).queryByRole('button', { name: 'Show more' })).toBeNull();
    expect(within(subjects).getByText('Nothing from you after this in this report')).toBeTruthy();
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
  const following = { ...mention, message_ref: 'm1:' + 'd'.repeat(64), span: null,
    sent_at: '2026-09-20T10:00:00Z' };
  const saved = {
    schema_version: 'analytics-conversation-subjects.v1', conversations: ['alice'], publication, expires_at: null,
    normalization_sha256: 'sha256:' + 'a'.repeat(64), availability: 'available', unavailable_reason: null,
    effective_window: { scope: 'effective', start: AS_OF, end: AS_OF },
    row_page: { next_cursor: 'next', has_more: true, items: [{
      subject_id: 1, label: 'Ping', occurrences: 1, messages: 1, last_seen: AS_OF,
      mentions: [{ literal_key: 'Ping', sent_at: AS_OF, reference: mention,
        next: { state: 'found', reference: following } }],
    }] },
  };
  const store = createBridgeTransportStore();
  store.bindAccount(ACCOUNT_ID);
  store.acceptSession({ creator_account_id: ACCOUNT_ID, connection_id: 'sample',
    bridge_session_id: 'session', negotiated_protocol_version: '2', server_version: 'example' });
  store.applySnapshot(snapshot([conversation('alice', 'Alice', AS_OF, null)]));
  const refresh = vi.spyOn(analyticsStoreActions, 'refreshFindings').mockResolvedValue(undefined);
  const csrf = document.createElement('meta');
  csrf.name = 'csrf-token';
  csrf.content = 'test';
  document.head.append(csrf);
  const evidence = (init?: RequestInit) => {
    const reference = JSON.parse(String(init?.body));
    return Response.json({ reference, text: reference.span ? 'Ping' : 'The later message.',
      direction: reference.span ? 'inbound' : 'outbound', checked_at: following.sent_at,
      location: { conversation_id: 'alice', message_id: 'synthetic' }, browser_span: reference.span });
  };
  return { store, analyticsStore, publication, saved, refresh, evidence,
    render: (recurringWorkspace = true) => renderInbox(store, apiFor({ alice: page('alice', []) }), recurringWorkspace),
    renderCheckingAccess: () => renderInbox(store, apiFor({ alice: page('alice', []) })),
    dispose: () => {
      cleanup();
      csrf.remove();
      analyticsStore.setState({ publication: null, publicationStatus: 'pending' });
      useUserStore.setState({ role: null, roleResolved: false });
      refresh.mockRestore();
      vi.unstubAllGlobals();
    },
  };
}

async function surroundingFixture(anchor: 'phrase' | 'next', expires_at: string | null = null, sharedReply = false, paged = false) {
  const f = await reviewedSubjectsFixture();
  const row = f.saved.row_page.items[0];
  const mention = row.mentions[0];
  const otherChat = 'c1:' + 'e'.repeat(64);
  const phrase = { ...mention.reference, conversation_ref: otherChat, span: { start: 2, end: 6 } };
  const next = { ...mention.next.reference, conversation_ref: otherChat };
  const original = { ...mention, reference: phrase, next: { ...mention.next, reference: next } };
  const mentions = [mention, original];
  if (sharedReply) mentions.push({ ...original, reference: { ...phrase, message_ref: 'm1:' + '7'.repeat(64) } });
  const subject = { ...row, messages: mentions.length, occurrences: mentions.length, mentions };
  const saved = { ...f.saved, expires_at, row_page: { ...f.saved.row_page, items: [subject] } };
  const reference = anchor === 'phrase' ? phrase : next;
  const items = [
    { reference: anchor === 'phrase' ? phrase : { ...phrase, span: null },
      text: '🌙 Ping!', direction: 'inbound', browser_span: anchor === 'phrase' ? { start: 3, end: 7 } : null },
    { reference: next, text: 'First part', direction: 'outbound', browser_span: null },
    { reference: { ...next, message_ref: 'm1:' + 'f'.repeat(64), sent_at: '2026-09-20T10:01:00Z' },
      text: 'Second part', direction: 'outbound', browser_span: null },
  ];
  const context = { schema_version: 'analytics-evidence-context.v2', reference, checked_at: AS_OF, items,
    anchor_index: anchor === 'phrase' ? 0 : 1, has_earlier_stored_items: false, has_later_stored_items: false };
  const pending: { signal: AbortSignal; body: unknown; resolve: (response: Response) => void }[] = [];
  let quoteUnavailable = false;
  const readSubjects = vi.fn((url: string): Response | Promise<Response> => {
    if (!paged) return Response.json(saved);
    if (!url.includes('row_cursor=')) return Response.json({ ...f.saved, row_page: { ...f.saved.row_page,
      next_cursor: readSubjects.mock.calls.length === 1 ? 'initial' : 'fresh' } });
    return Response.json({ ...saved, row_page: { items: [{ ...subject, subject_id: 2, mentions: [original],
      messages: 1, occurrences: 1 }], next_cursor: null, has_more: false } });
  });
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (init?.method !== 'POST') return readSubjects(url);
    if (url.endsWith('/evidence/context')) {
      return new Promise<Response>(resolve => pending.push({
        signal: init.signal!, body: JSON.parse(String(init.body)), resolve,
      }));
    }
    const ref = JSON.parse(String(init.body));
    if (ref.conversation_ref !== otherChat) return f.evidence(init);
    if (quoteUnavailable && ref.message_ref === reference.message_ref) return Response.json({}, { status: 404 });
    return Response.json({ ...items[ref.span ? 0 : 1], reference: ref,
      browser_span: ref.span ? { start: 3, end: 7 } : null, checked_at: AS_OF,
      location: { conversation_id: 'other', message_id: 'saved' } });
  });
  f.analyticsStore.setState({ publication: f.publication });
  f.render();
  const open = async () => {
    const trigger = await screen.findByRole('button', { name: anchor === 'phrase' ? /^Ping .*Quote 2$/ : /^Next from you .*Quote 2$/ });
    trigger.focus();
    fireEvent.click(trigger);
    await screen.findByRole('blockquote');
    return trigger;
  };
  const expand = () => fireEvent.click(screen.getByRole('button', { name: 'Show surrounding messages' }));
  const finish = async (result = Response.json(context)) => {
    await act(async () => pending.at(-1)!.resolve(result));
  };
  const refuseQuote = () => {
    quoteUnavailable = true;
    return finish(Response.json({ detail: { code: 'analytics_evidence_unavailable' } }, { status: 404 }));
  };
  return { ...f, open, expand, pending, finish, refuseQuote, reference, context, readSubjects, savedSubjects: saved };
}

it.each(['phrase', 'next'] as const)('opens surrounding messages once from the original chat for %s', async anchor => {
  const f = await surroundingFixture(anchor);
  try {
    const trigger = await f.open();
    const quote = screen.getByRole('blockquote');
    expect(quote.textContent).toBe(anchor === 'phrase' ? '🌙 Ping!' : 'First part');
    expect(f.pending).toHaveLength(0);
    const viewport = trigger.closest('[data-reading-viewport]')!;
    viewport.scrollTop = 42;
    const button = screen.getByRole('button', { name: 'Show surrounding messages' });
    button.focus();
    f.expand();
    f.expand();
    expect(f.pending).toHaveLength(1);
    expect(f.pending[0].body).toEqual({ reference: f.reference, request_version: 'analytics-findings-request.v1',
      expected_publication_id: f.publication.publication_id, before: 5, after: 5 });
    expect(screen.getByRole('status').textContent).toBe('Opening surrounding messages…');
    expect(document.activeElement).toBe(button);
    expect(screen.getByRole('blockquote')).toBe(quote);
    await f.finish();
    const list = await screen.findByLabelText('Surrounding saved messages');
    expect(within(list).getByText('Second part')).toBeTruthy();
    expect(list.querySelector('[aria-current]')?.textContent).toContain(quote.textContent);
    expect(list.querySelector('mark')?.textContent).toBe(anchor === 'phrase' ? 'Ping' : undefined);
    expect(list.textContent).not.toMatch(/target|unanswered|in reply to/i);
    expect(document.activeElement).toBe(list.closest('[tabindex]'));
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    await waitFor(() => expect(document.activeElement).toBe(trigger));
    expect(viewport.scrollTop).toBe(42);
  } finally { f.dispose(); }
});

it('keeps the verified quote, date and action in place when only surrounding messages are refused', async () => {
  const f = await surroundingFixture('phrase');
  try {
    await f.open();
    const quote = screen.getByRole('blockquote');
    const date = within(screen.getByRole('dialog')).getByText(/^Received · /);
    const action = screen.getByRole('button', { name: 'Show surrounding messages' });
    action.focus();
    f.expand();
    await f.finish(Response.json({ detail: { code: 'analytics_evidence_unavailable' } }, { status: 404 }));
    expect(screen.queryByRole('blockquote') === quote).toBe(true);
    expect(date.isConnected).toBe(true);
    expect(document.activeElement === action).toBe(true);
    const alert = screen.getByRole('alert');
    expect(action.parentElement?.contains(alert)).toBe(true);
    expect(alert.textContent).toBe('Surrounding messages aren’t available.');
    expect(f.refresh).not.toHaveBeenCalled();
    expect(action.getAttribute('aria-disabled')).toBe('true');
    f.expand();
    expect(f.pending).toHaveLength(1);
  } finally { f.dispose(); }
});

it('clears the quote when a refused context read also fails the quote check', async () => {
  const f = await surroundingFixture('phrase');
  try {
    await f.open();
    f.expand();
    await f.refuseQuote();
    expect(screen.queryByRole('blockquote')).toBeNull();
    expect(screen.getByRole('alert').textContent).toBe('This message is no longer available.');
    await waitFor(() => expect(f.readSubjects).toHaveBeenCalledTimes(2));
  } finally { f.dispose(); }
});

it.each(['phrase', 'next'] as const)('allows retry and clears a refused surrounding request for %s', async anchor => {
  const f = await surroundingFixture(anchor);
  try {
    await f.open();
    f.expand();
    await f.finish(Response.json({}, { status: 503 }));
    expect(screen.getByRole('alert').textContent).toMatch(/try again/i);
    expect(screen.getByRole('blockquote')).toBeTruthy();
    expect(f.readSubjects).toHaveBeenCalledOnce();
    f.readSubjects.mockImplementationOnce(() => new Promise(() => {}));
    f.expand();
    expect(f.pending).toHaveLength(2);
    await f.finish(Response.json({}, { status: 404 }));
    expect(f.readSubjects).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole('blockquote')).toBeNull();
    expect(screen.queryByText('First part')).toBeNull();
    expect(screen.queryByRole('heading', { name: 'Ping', hidden: true })).toBeNull();
    expect(screen.getByRole('alert').textContent).toBe('This message is no longer available.');
  } finally { f.dispose(); }
});

it.each(['report_evidence_changed', 'report_selection_changed', 'report_expired', 'report_publication_changed'])(
  'clears surrounding messages and reads the mentions again on %s', async code => {
    const f = await surroundingFixture('phrase');
    try {
      const trigger = await f.open();
      f.readSubjects.mockImplementationOnce(() => new Promise(() => {}));
      f.expand();
      await f.finish(Response.json({ detail: { code } }, { status: 503 }));
      expect(trigger.isConnected).toBe(false);
      expect(screen.queryByRole('blockquote')).toBeNull();
      expect(screen.getByRole('alert').textContent).toBe('This message is no longer available.');
      expect(f.readSubjects).toHaveBeenCalledTimes(2);
      expect(f.refresh).not.toHaveBeenCalled();
      expect(f.pending).toHaveLength(1);
    } finally { f.dispose(); }
  });

it.each(['phrase', 'next', 'shared reply', 'removed'] as const)('restores subjects and focus after a surrounding refusal for %s', async choice => {
  const f = await surroundingFixture(choice === 'next' || choice === 'shared reply' ? 'next' : 'phrase', null, choice === 'shared reply');
  try {
    const trigger = await f.open();
    const label = trigger.getAttribute('aria-label')!;
    const pane = trigger.closest('[data-reading-viewport]')!;
    if (choice === 'removed') f.readSubjects.mockImplementationOnce(() => Response.json({
      ...f.saved, row_page: { next_cursor: null, has_more: false, items: [] },
    }));
    screen.getByRole('button', { name: 'Show surrounding messages' }).focus();
    f.expand();
    await f.finish(Response.json({}, { status: 404 }));
    expect(document.activeElement === screen.getByRole('button', { name: 'Close' })).toBe(true);
    await waitFor(() => expect(f.readSubjects).toHaveBeenCalledTimes(2));
    expect(trigger.isConnected).toBe(false);
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    const target = choice === 'removed' ? pane : await screen.findByRole('button', { name: label });
    await waitFor(() => expect(document.activeElement === target).toBe(true));
    expect(f.readSubjects).toHaveBeenCalledTimes(2);
    expect(f.pending).toHaveLength(1);
  } finally { f.dispose(); }
});

it('returns to the second subject page after a refusal using fresh cursors', async () => {
  const f = await surroundingFixture('next', null, false, true);
  try {
    fireEvent.click(await screen.findByRole('button', { name: 'Show more' }));
    const buttons = await screen.findAllByRole('button', { name: /^Next from you after Ping/ });
    await waitFor(() => expect(screen.getAllByRole('button', { name: /^Next from you after Ping/ })).toHaveLength(2));
    const pane = buttons[0].closest('[data-reading-viewport]')!;
    const replies = () => within(pane as HTMLElement).getAllByRole('button', { name: /^Next from you after Ping/ });
    replies()[1].focus();
    fireEvent.click(replies()[1]);
    await screen.findByRole('blockquote');
    screen.getByRole('button', { name: 'Show surrounding messages' }).focus();
    f.expand();
    await f.finish(Response.json({}, { status: 404 }));
    await waitFor(() => expect(pane.getAttribute('aria-busy')).toBe('false'));
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(f.readSubjects.mock.calls.map(([url]) => new URL(url, document.baseURI).searchParams.get('row_cursor')))
      .toEqual([null, 'initial', null, 'fresh']);
    expect(document.activeElement === replies()[1]).toBe(true);
  } finally { f.dispose(); }
});

it('opens surrounding messages of the first page after another publication of the same report', async () => {
  const f = await surroundingFixture('phrase');
  try {
    const next = JSON.parse(JSON.stringify(f.savedSubjects).replaceAll('"Ping"', '"Second"')
      .replaceAll(f.publication.publication_id, '11111111111141118111111111111111'));
    next.row_page = { items: [{ ...next.row_page.items[0], subject_id: 2 }], next_cursor: null, has_more: false };
    f.readSubjects.mockImplementation(() => Response.json(next));
    fireEvent.click(await screen.findByRole('button', { name: 'Show more' }));
    const second = await screen.findByRole('heading', { name: 'Second' });
    fireEvent.click(within(second.parentElement!.previousElementSibling as HTMLElement).getByRole('button', { name: /^Ping .*Quote 2$/ }));
    await screen.findByRole('blockquote');
    f.expand();
    expect(f.pending).toHaveLength(1);
    expect(f.pending[0].body).toMatchObject({ reference: f.reference, expected_publication_id: f.publication.publication_id });
    await f.finish();
    expect(within(await screen.findByLabelText('Surrounding saved messages')).getByText('Second part')).toBeTruthy();
  } finally { f.dispose(); }
});

it.each(['before Escape', 'after Escape', 'after moving away'])('recovers the reading position on refresh %s', async timing => {
  const f = await surroundingFixture('phrase');
  try {
    const label = /^Ping .*Quote 2$/;
    const button = await screen.findByRole('button', { name: label });
    const pane = button.closest<HTMLElement>('[data-reading-viewport]')!;
    pane.scrollTop = 1135;
    await f.open();
    let resume!: () => void;
    f.readSubjects.mockImplementationOnce(() => new Promise(resolve => { resume = () => resolve(Response.json(f.savedSubjects)); }));
    screen.getByRole('button', { name: 'Show surrounding messages' }).focus();
    f.expand();
    await f.finish(Response.json({}, { status: 404 }));
    expect(button.isConnected).toBe(false);
    pane.scrollTop = 0;
    if (timing === 'before Escape') {
      await act(async () => resume());
      await waitFor(() => expect(pane.getAttribute('aria-busy')).toBe('false'));
    }
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    const outside = screen.getByRole('button', { name: 'What this fan raised' });
    if (timing !== 'before Escape') {
      expect(document.activeElement === pane).toBe(true);
      if (timing === 'after moving away') outside.focus();
      await act(async () => resume());
    }
    const returned = await screen.findByRole('button', { name: label });
    expect(document.activeElement === (timing === 'after moving away' ? outside : returned)).toBe(true);
    expect(pane.scrollTop).toBe(1135);
  } finally { f.dispose(); }
});

it.each([true, false])('keeps a keyboard destination on replacement during expansion with subject present %s', async present => {
  const f = await surroundingFixture('next');
  try {
    const button = await f.open();
    const pane = button.closest<HTMLElement>('[data-reading-viewport]')!;
    screen.getByRole('button', { name: 'Show surrounding messages' }).focus();
    f.expand();
    const publication = { ...f.publication, publication_revision: f.publication.publication_revision + 1,
      publication_id: '11111111111141118111111111111111' };
    const rows = f.savedSubjects.row_page.items.map(row => ({ ...row, mentions: row.mentions.map(m => ({ ...m,
      reference: { ...m.reference, report_publication: publication.publication_id },
      next: { ...m.next, reference: { ...m.next.reference, report_publication: publication.publication_id } },
    })) }));
    f.readSubjects.mockImplementationOnce(() => Response.json({ ...f.saved, publication,
      row_page: { items: present ? rows : [], next_cursor: null, has_more: false } }));
    act(() => f.analyticsStore.setState({ publication }));
    if (present) {
      await waitFor(() => expect(f.pending).toHaveLength(2));
      expect(screen.getByRole('blockquote')).toBeTruthy();
      expect(f.pending[1].body).toMatchObject({ reference: { ...f.reference, report_publication: publication.publication_id,
        source_revision: publication.source_revision } });
      fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    }
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(f.pending[0].signal.aborted).toBe(true);
    await f.finish();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(present ? document.activeElement?.closest('[data-subject]') === pane.querySelector('[data-subject]')
      : document.activeElement === pane).toBe(true);
  } finally { f.dispose(); }
});

it.each([
  ['phrase', 'retained'], ['next', 'retained'], ['phrase', 'removed'], ['next', 'different reply'],
] as const)('returns from %s after a newer mention arrives with the original %s', async (anchor, outcome) => {
  const f = await surroundingFixture(anchor);
  try {
    const pane = (await f.open()).closest('[data-reading-viewport]')!;
    const text = screen.getByRole('blockquote').textContent;
    screen.getByRole('button', { name: 'Show surrounding messages' }).focus();
    f.expand();
    const publication = { ...f.publication, publication_revision: f.publication.publication_revision + 1,
      source_revision: f.publication.source_revision + 1, publication_id: '11111111111141118111111111111111' };
    const pin = { report_publication: publication.publication_id, source_revision: publication.source_revision };
    const row = f.savedSubjects.row_page.items[0];
    const [other, original] = row.mentions.map(m => ({ ...m, reference: { ...m.reference, ...pin },
      next: { ...m.next, reference: { ...m.next.reference, ...pin } } }));
    const sent_at = '2026-09-20T11:00:00Z';
    const newer = { ...original, sent_at, reference: { ...original.reference, sent_at, message_ref: 'm1:' + '8'.repeat(64) },
      next: { state: 'none_yet', reference: null } };
    if (outcome === 'different reply') original.next.reference.message_ref = 'm1:' + '9'.repeat(64);
    const mentions = outcome === 'removed' ? [newer, other] : [newer, other, original];
    f.readSubjects.mockImplementationOnce(() => Response.json({ ...f.saved, publication,
      effective_window: { ...f.saved.effective_window, end: sent_at },
      row_page: { items: [{ ...row, last_seen: sent_at, messages: mentions.length, occurrences: mentions.length, mentions }],
        next_cursor: null, has_more: false } }));
    act(() => f.analyticsStore.setState({ publication }));
    if (outcome === 'retained') {
      await waitFor(() => expect(f.pending).toHaveLength(2));
      expect(screen.getByRole('blockquote')).toBeTruthy();
      expect(f.pending[1].body).toMatchObject({ reference: { ...f.reference, report_publication: publication.publication_id,
        source_revision: publication.source_revision } });
      fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    }
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(f.pending[0].signal.aborted).toBe(true);
    await f.finish();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByText('Nothing from you after this in this report')).toBeTruthy();
    if (outcome !== 'retained') {
      expect(document.activeElement === pane).toBe(true);
      return;
    }
    const name = anchor === 'phrase' ? /^Ping .*Quote 3$/ : /^Next from you .*Quote 3$/;
    expect(document.activeElement?.getAttribute('aria-label')).toMatch(name);
    fireEvent.click(document.activeElement!);
    expect((await screen.findByRole('blockquote')).textContent).toBe(text);
    f.expand();
    expect(f.pending[2].body).toMatchObject({ reference: { ...f.reference, ...pin } });
  } finally { f.dispose(); }
});

it('keeps focus on Close when surrounding messages arrive', async () => {
  const f = await surroundingFixture('next');
  try {
    await f.open();
    screen.getByRole('button', { name: 'Show surrounding messages' }).focus();
    f.expand();
    const close = screen.getByRole('button', { name: 'Close' });
    close.focus();
    await f.finish();
    expect(await screen.findByLabelText('Surrounding saved messages')).toBeTruthy();
    expect(document.activeElement).toBe(close);
  } finally { f.dispose(); }
});

it.each(['close', 'switch quote', 'account', 'report', 'reconnect', 'fan'])(
  'discards late surrounding messages after %s', async change => {
    const f = await surroundingFixture('phrase');
    try {
      await f.open();
      f.expand();
      if (change === 'close' || change === 'switch quote') {
        fireEvent.click(screen.getByRole('button', { name: 'Close' }));
        if (change === 'switch quote') {
          fireEvent.click(await screen.findByRole('button', { name: /^Next from you .*Quote 2$/ }));
          expect((await screen.findByRole('blockquote')).textContent).toBe('First part');
        }
      } else if (change === 'account') act(() => f.store.bindAccount('another'));
      else if (change === 'fan') act(() => {
        f.store.applySnapshot(snapshot([conversation('bob', 'Bob', AS_OF, null)]));
      });
      else if (change === 'report') {
        const publication = { ...f.publication, publication_id: '11111111111141118111111111111111' };
        f.readSubjects.mockImplementationOnce(() => Response.json({ ...f.saved, publication,
          row_page: { next_cursor: null, has_more: false, items: [] } }));
        act(() => f.analyticsStore.setState({ publication }));
        await screen.findByText(/^Nothing found in messages read since /u);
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
      expect(f.pending[0].signal.aborted).toBe(true);
      await f.finish();
      expect(screen.queryByText('Second part')).toBeNull();
      expect(f.pending).toHaveLength(1);
      if (change === 'reconnect') await f.open();
    } finally { f.dispose(); }
  });

it('clears surrounding messages when the open report expires', async () => {
  const f = await surroundingFixture('next', new Date(Date.now() + 2000).toISOString());
  try {
    await f.open();
    f.expand();
    await f.finish();
    expect(await screen.findByText('Second part')).toBeTruthy();
    await waitFor(() => {
      expect(screen.queryByText('Second part')).toBeNull();
      expect(f.readSubjects).toHaveBeenCalledTimes(2);
    }, { timeout: 4000 });
  } finally { f.dispose(); }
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
    return Response.json(cursor ? { ...f.saved, row_page: { next_cursor: null, has_more: false,
      items: [{ ...row, subject_id: 2, label: 'More', mentions: [{ ...row.mentions[0], literal_key: 'More' }] }] } } : f.saved);
  });
  f.analyticsStore.setState({ publication: f.publication });
  try {
    f.render();
    await screen.findByText('The later message.');
    vi.useFakeTimers();
    fireEvent.click(screen.getByRole('button', { name: 'Show more' }));
    await pass(1900);
    expect(screen.getByRole('heading', { name: 'Ping' })).toBeTruthy();
    expect(screen.getByText('The later message.')).toBeTruthy();
    expect(cursors).toEqual([null, 'next']);
    await pass(200);
    vi.useRealTimers();
    expect(await screen.findByRole('heading', { name: 'More' })).toBeTruthy();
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
    const subjects = await screen.findByRole('region', { name: 'What this fan raised' });
    expect(await within(subjects).findByText('The later message.')).toBeTruthy();
    if (status) fireEvent.click(within(subjects).getByRole('button', { name: 'Show more' }));
    else act(() => fixture.analyticsStore.setState({ publication: null }));
    await waitFor(() => {
      expect(screen.queryByText('The later message.')).toBeNull();
      expect(screen.queryByRole('heading', { name: 'Ping' })).toBeNull();
      if (status !== 503) expect(fixture.refresh).toHaveBeenCalled();
    });
    if (status === 403) fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    else expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    if (status) expect(await screen.findByRole('heading', { name: 'Ping' }, { timeout: 4000 })).toBeTruthy();
  } finally { fixture.dispose(); }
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
    const column = () => container.querySelector('[data-reserved-region="inbox-insights"]');
    const scroll = () => container.querySelector('[data-reserved-region="conversation-subjects-content"]');
    const grid = column()?.parentElement;
    expect(grid?.children.length).toBe(3);
    const gridClass = grid?.className;
    const expectFixedArea = () => {
      expect(column()?.parentElement?.className).toBe(gridClass);
      expect(getComputedStyle(scroll()!).height).not.toBe('18rem');
      expect(getComputedStyle(scroll()!).overflowY).toBe('auto');
    };
    expectFixedArea();
    act(() => fixture.analyticsStore.setState({ publication: fixture.publication }));
    expect(await screen.findByText('Finding mentions…')).toBeTruthy();
    expectFixedArea();
    releaseEmpty(Response.json(empty));
    expect(await screen.findByText(/^Nothing found in messages read since /u)).toBeTruthy();
    expectFixedArea();
    act(() => fixture.analyticsStore.setState({ publication: updated }));
    expect(await screen.findByText(/^1 time · last /u)).toBeTruthy();
    expect(screen.getByText('The next message from you could not be opened.')).toBeTruthy();
    expectFixedArea();
  } finally { fixture.dispose(); }
});

it.each([
  ['participant_unavailable', 'The fan for this conversation could not be identified.'],
  ['no_saved_sources', 'No saved messages are available for this conversation.'],
  ['assessment_incomplete', 'Too few messages have been read to show what this fan mentioned.'],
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
    expect(await screen.findByText(copy)).toBeTruthy();
    expect(screen.queryByText(/^Nothing found in messages read since /u)).toBeNull();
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
    expect(await screen.findByText('The later message.')).toBeTruthy();
    await waitFor(() => {
      expect(screen.queryByText('The later message.')).toBeNull();
      expect(screen.queryByRole('heading', { name: 'Ping' })).toBeNull();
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
    const stream = await screen.findByRole('region', { name: 'Alice' });
    expect(stream.parentElement?.children).toHaveLength(2);
    expect(container.querySelector('[data-reserved-region="inbox-insights"]')).toBeNull();
    expect(screen.queryByRole('heading', { name: 'What this fan raised' })).toBeNull();
    expect(fetcher).not.toHaveBeenCalled();
  } finally { fixture.dispose(); }
});

it('shows unavailable readiness in the reserved report workspace without loading copy', async () => {
  const { useUserStore } = await import('../src/store/userStore');
  const fixture = await reviewedSubjectsFixture();
  useUserStore.getState().actions.setUserRole('creator-ceo');
  fixture.analyticsStore.setState({ publication: null, publicationStatus: 'unavailable' });
  try {
    const { container } = fixture.render(true);
    expect(await screen.findByText('We can’t show phrases for this report.')).toBeTruthy();
    expect(screen.queryByText('This fills in once your report is ready.')).toBeNull();
    expect(container.querySelector('[data-reserved-region="inbox-insights"]')?.parentElement?.children).toHaveLength(3);
  } finally { fixture.dispose(); }
});

it('preserves the spaces in saved spellings', async () => {
  const { useUserStore } = await import('../src/store/userStore');
  const fixture = await reviewedSubjectsFixture();
  useUserStore.getState().actions.setUserRole('creator-ceo');
  const [subject] = fixture.saved.row_page.items;
  const [mention] = subject.mentions;
  const label = 'Ping  pong';
  vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) =>
    init?.method === 'POST' ? fixture.evidence(init) : Response.json({ ...fixture.saved,
      row_page: { ...fixture.saved.row_page, items: [{ ...subject, label,
        mentions: [{ ...mention, literal_key: label, reference: { ...mention.reference, span: { start: 0, end: label.length } } }],
      }] },
    })));
  fixture.analyticsStore.setState({ publication: fixture.publication });
  try {
    fixture.render(true);
    const heading = await screen.findByRole('heading', { name: 'Ping pong' });
    const button = screen.getByRole('button', { name: /^Ping pong ·/u });
    expect(heading.textContent).toBe(label);
    expect(getComputedStyle(heading).whiteSpace).toBe('pre-wrap');
    expect(getComputedStyle(button).whiteSpace).toBe('pre-wrap');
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
  const column = () => screen.queryByRole('region', { name: 'What this fan raised' });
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
      expect(screen.queryByRole('button', { name: 'What this fan raised' })).toBeNull();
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
      expect(within(pane!).getByText('Checking report access…')).toBeTruthy();
      expect(pane?.closest('[data-reserved-region="inbox-insights"]')?.parentElement?.children).toHaveLength(3);
      expect(fetcher).toHaveBeenCalledExactlyOnceWith(expect.stringContaining('/paid-insights'), expect.anything());
      await act(async () => answer(true));
      expect(column()).toBe(pane);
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
      expect(screen.queryByRole('button', { name: 'What this fan raised' })).toBeNull();
      await act(async () => answer(true));
      expect(column()).toBeNull();
      const show = screen.getByRole('button', { name: 'What this fan raised' });
      fireEvent.click(show);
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
      await waitFor(() => expect(column()?.textContent).toContain('Waiting for report access…'));
      await act(async () => { fireEvent.focus(window); });
      await waitFor(() => expect(column()?.textContent).toContain('Reports aren’t enabled'));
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
      expect(within(rail).getByRole('heading', { name: 'What this fan raised' })).toBeTruthy();
      expect(column()?.textContent).toContain('Reports aren’t enabled for this account on this computer.');
      expect(screen.queryByRole('button', { name: 'What this fan raised' })).toBeNull();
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

it('keeps the fan report after a preview or quote timeout and distinguishes each quote', async () => {
  const fixture = await reviewedSubjectsFixture();
  const mention = fixture.saved.row_page.items[0].mentions[0];
  const duplicate = { ...mention, reference: { ...mention.reference, message_ref: 'm1:' + 'e'.repeat(64) } };
  const row = { ...fixture.saved.row_page.items[0], messages: 2, occurrences: 2, mentions: [mention, duplicate] };
  vi.stubGlobal('fetch', async (_url: string, init?: RequestInit) => init?.method === 'POST'
    ? Response.json({ detail: { code: 'analytics_question_limit_exceeded' } }, { status: 503 })
    : Response.json({ ...fixture.saved, row_page: { ...fixture.saved.row_page, items: [row] } }));
  fixture.analyticsStore.setState({ publication: fixture.publication });
  try {
    fixture.render();
    const button = await screen.findByRole('button', { name: /Next from you.*Ping.*2$/ });
    await act(async () => { await new Promise(resolve => setImmediate(resolve)); });
    expect(screen.queryByRole('dialog')).toBeNull();
    fireEvent.click(button);
    expect(await screen.findByText('Opening this quote took too long. Try again.')).toBeTruthy();
    expect(fixture.refresh).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('This quote can’t be opened right now.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  } finally { fixture.dispose(); }
});

it('does not ask for a manual update while waiting for the fan report', async () => {
  const fixture = await reviewedSubjectsFixture();
  fixture.analyticsStore.setState({ publication: null, publicationStatus: 'pending' });
  try {
    fixture.render();
    const pane = await screen.findByRole('region', { name: 'What this fan raised' });
    expect(within(pane).queryByRole('button')).toBeNull();
    expect(within(pane).getByRole('status').className).not.toContain('noWrap');
  } finally { fixture.dispose(); }
});

it('switches between Messages and Fan on narrow screens without stacking them', async () => {
  const fixture = await reviewedSubjectsFixture();
  narrowInbox();
  const { answer } = pendingWorkspaceAccess();
  try {
    fixture.renderCheckingAccess();
    fireEvent.click(within(screen.getByRole('list', { name: 'Conversation list' })).getByRole('button'));
    expect(screen.queryByRole('group', { name: 'Conversation view' })).toBeNull();
    await act(async () => answer(true));
    const fan = screen.getByRole('button', { name: 'Fan' });
    expect(screen.getByRole('button', { name: 'Messages' }).getAttribute('aria-pressed')).toBe('true');
    expect(screen.queryByRole('heading', { name: 'What this fan raised' })).toBeNull();
    fireEvent.click(fan);
    expect(screen.getByRole('heading', { name: 'What this fan raised' })).toBeTruthy();
    expect(document.querySelector('[data-message-scroll]')?.closest('[hidden]')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Messages' }));
    expect(screen.queryByRole('heading', { name: 'What this fan raised' })).toBeNull();
  } finally { fixture.dispose(); }
});

it.each([503, 404])('keeps an open quote and all rows when a background preview gets a generic %i', async status => {
  const fixture = await reviewedSubjectsFixture();
  let refuse!: () => void;
  vi.stubGlobal('fetch', async (_url: string, init?: RequestInit) => {
    if (init?.method !== 'POST') return Response.json(fixture.saved);
    if (JSON.parse(String(init.body)).span) return fixture.evidence(init);
    return new Promise(resolve => { refuse = () => resolve(Response.json({}, { status })); });
  });
  fixture.analyticsStore.setState({ publication: fixture.publication });
  try {
    fixture.render();
    fireEvent.click(await screen.findByRole('button', { name: /^Ping ·/ }));
    await screen.findByRole('blockquote');
    await act(async () => refuse());
    expect(screen.getByRole('blockquote')).toBeTruthy();
    expect(fixture.refresh).toHaveBeenCalledTimes(status === 404 ? 1 : 0);
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    expect(await screen.findByRole('heading', { name: 'Ping' })).toBeTruthy();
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
    if (url.endsWith('/startup/readiness')) return Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' });
    const publication = f.analyticsStore.getState().publication!;
    const second = url.includes('row_cursor=');
    const spelling = publication === next ? 'MORE' : 'More';
    if (second) continuations.push(publication.publication_id);
    const row = f.saved.row_page.items[0], mention = row.mentions[0];
    return Response.json({ ...f.saved, publication, row_page: { next_cursor: second ? null : 'next', has_more: !second,
      items: [{ ...row, subject_id: second ? 2 : 1, label: second ? spelling : row.label,
        mentions: [{ ...mention, literal_key: second ? spelling : row.label, reference: { ...mention.reference, report_publication: publication.publication_id },
          next: { state: 'not_within', reference: null } }] }] } });
  });
  f.analyticsStore.setState({ publication: f.publication });
  try {
    const { container } = f.render();
    fireEvent.click(await screen.findByRole('button', { name: 'Show more' }));
    await screen.findByRole('heading', { name: 'More' });
    const pane = container.querySelector('[data-reserved-region="conversation-subjects-content"]')!;
    pane.scrollTop = 67;
    if (hidden) {
      await act(async () => { stop = startReadiness(vi.fn()); });
      act(() => recheck('inbox', 'starting'));
      const grid = pane.closest('[aria-busy="true"]')!;
      expect(getComputedStyle(grid).display).not.toBe('none');
      expect(getComputedStyle(grid).visibility).toBe('hidden');
    }
    const rect = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      const phrase = this.querySelector('h3')?.textContent;
      const top = !this.hasAttribute('data-subject') ? 50 : phrase === 'More' ? 45 : phrase === 'MORE' ? 90 : -100;
      return { top, bottom: top + 60 } as DOMRect;
    });
    act(() => f.analyticsStore.setState({ publication: next }));
    await waitFor(() => expect(continuations).toEqual([f.publication.publication_id, next.publication_id]));
    expect(pane.isConnected).toBe(true);
    await screen.findByText('MORE');
    if (stop) act(stop);
    await screen.findByRole('heading', { name: 'MORE' });
    rect.mockRestore();
    expect(pane.scrollTop).toBe(112);
    expect(screen.getAllByText('Nothing from you in the next 20 messages')).toHaveLength(2);
  } finally { vi.restoreAllMocks(); f.dispose(); stop?.(); }
});

function narrowInbox() {
  vi.stubGlobal('matchMedia', (media: string) => ({ matches: media.includes('max-width'), media,
    addEventListener: vi.fn(), removeEventListener: vi.fn(), addListener: vi.fn(), removeListener: vi.fn() }));
}

it('hides fan rows without moving focus from the back button while reopening', async () => {
  const f = await reviewedSubjectsFixture();
  narrowInbox();
  vi.stubGlobal('fetch', vi.fn(async (url: string) => url.endsWith('/startup/readiness')
    ? Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' }) : Response.json(f.saved)));
  const stop = startReadiness(vi.fn());
  try {
    await act(async () => {});
    f.analyticsStore.setState({ publication: f.publication });
    f.render();
    fireEvent.click(within(screen.getByRole('list', { name: 'Conversation list' })).getByRole('button'));
    fireEvent.click(screen.getByRole('button', { name: 'Fan' }));
    const heading = await screen.findByRole('heading', { name: 'Ping' });
    const pane = heading.closest('[data-reserved-region="conversation-subjects-content"]')!;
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

it('keeps the toggle above the scrolling fan pane', async () => {
  const f = await reviewedSubjectsFixture();
  narrowInbox();
  try {
    f.render();
    fireEvent.click(within(screen.getByRole('list', { name: 'Conversation list' })).getByRole('button'));
    fireEvent.click(screen.getByRole('button', { name: 'Fan' }));
    const header = screen.getByRole('group', { name: 'Conversation view' }).parentElement!.parentElement!;
    expect(getComputedStyle(header).flexShrink).toBe('0');
    expect(getComputedStyle(screen.getByRole('region', { name: 'What this fan raised' })).flexGrow).toBe('1');
  } finally { f.dispose(); }
});

it.each(['Messages', 'Fan', 'selected'])('returns keyboard focus to Back after a late no with %s', async focused => {
  const selected = focused === 'selected';
  const f = await reviewedSubjectsFixture();
  narrowInbox();
  const hint = workspaceHintKey(ACCOUNT_ID);
  localStorage.setItem(hint, 'true');
  const { answer } = pendingWorkspaceAccess();
  try {
    f.renderCheckingAccess();
    fireEvent.click(within(screen.getByRole('list', { name: 'Conversation list' })).getByRole('button'));
    const fan = screen.getByRole('button', { name: 'Fan' });
    (focused === 'Messages' ? screen.getByRole('button', { name: 'Messages' }) : fan).focus();
    if (selected) fireEvent.click(fan);
    expect(fan.getAttribute('aria-pressed')).toBe(String(selected));
    await act(async () => answer(false));
    expect(screen.queryByRole('button', { name: 'Messages' })).toBeNull();
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Back to conversations' }));
    expect(screen.queryByRole('button', { name: 'Fan' })).toBeNull();
    expect(document.querySelector('[data-message-scroll]')?.closest('[hidden]')).toBeNull();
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
    await screen.findByText(empty ? /Nothing found in messages read/ : /Covers messages since/);
    act(() => f.analyticsStore.setState({ publication: next }));
    await waitFor(() => expect(signal).toBeDefined());
  } };
}

it.each([false, true])('keeps previous fan results during replacement with empty=%s', async empty => {
  const f = await pendingFanReplacement(empty);
  try {
    await f.replace();
    const previous = screen.getByText(empty ? /Nothing found in messages read/ : /Covers messages since/);
    expect(getComputedStyle(previous).visibility).toBe('visible');
    expect(Boolean(screen.queryByRole('heading', { name: 'Ping' }))).toBe(!empty);
    expect(screen.queryByText('Finding mentions…')).toBeNull();
    await act(async () => f.finish());
    expect(getComputedStyle(await screen.findByText(/Nothing found in messages read/)).visibility).toBe('visible');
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
      expect(await screen.findByText(/Nothing found in messages read/)).toBeTruthy();
    };
    if (when === 'after') await arrive();
    expect(cancelled.mock.calls.some(([timer]) => timer === timers.mock.results[index].value)).toBe(when === 'after');
    const clock = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 65_000);
    act(() => callback());
    clock.mockRestore();
    expect(screen.queryByRole('heading', { name: 'Ping' })).toBeNull();
    expect(first?.aborted).toBe(when === 'before');
    expect(f.signal() === first).toBe(when === 'after');
    if (when === 'before') await arrive();
    expect(screen.getByText(/Nothing found in messages read/)).toBeTruthy();
  } finally { vi.restoreAllMocks(); f.dispose(); }
});

it('keeps focus on a conversation without announcing a stale unread count', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' })));
  const stop = startReadiness(vi.fn());
  try {
    const store = createBridgeTransportStore();
    store.bindAccount(ACCOUNT_ID);
    store.applySnapshot(snapshot([conversation('sample', 'Example', AS_OF, null, 3)]));
    renderInbox(store, apiFor({ sample: page('sample', []) }), false);
    const row = await screen.findByRole('button', { name: /Conversation with Example, 3 unread/ });
    row.focus();
    act(() => recheck('inbox', 'starting'));
    expect(document.activeElement).toBe(row);
    expect(row.getAttribute('aria-label')).toBe('Conversation with Example');
    expect(getComputedStyle(within(row).getByText('3')).visibility).toBe('hidden');
    expect(screen.getByRole('button', { name: 'Unread' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'All' })).toBeTruthy();
  } finally { cleanup(); stop(); vi.unstubAllGlobals(); }
});

it.each(['fatal', 'unavailable'])('prioritizes %s over startup and moves focus outside the grid', async mode => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' })));
  const stop = startReadiness(vi.fn());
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
      else store.setSystem({ creator_account_id: ACCOUNT_ID, processing_mode: 'resyncing', readiness: 'unavailable', updated_at: AS_OF, detail: null });
    });
    expect(row.isConnected).toBe(false);
    expect(screen.queryByText('Opening your inbox…')).toBeNull();
    const details = screen.getByRole('button', { name: 'Inbox details' });
    expect(document.activeElement).toBe(details);
    fireEvent.click(details);
    expect((await screen.findByRole('dialog')).textContent).not.toContain('Conversations didn’t load.');
  } finally { cleanup(); stop(); vi.unstubAllGlobals(); }
});

it('keeps the subjects viewport and quote open across a same-session renewal and reconnect', async () => {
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
    await screen.findByText('The later message.');
    const pane = document.querySelector<HTMLElement>('[data-reserved-region="conversation-subjects-content"]')!;
    pane.scrollTop = 42;
    fireEvent.click(screen.getByRole('button', { name: /^Ping .*Quote 1/ }));
    await screen.findByRole('blockquote');
    const close = screen.getByRole('button', { name: 'Close' });
    close.focus();
    act(() => { publish('starting'); });
    const check = () => {
      expect(pane.isConnected).toBe(true);
      expect(pane.scrollTop).toBe(42);
      expect(document.body.textContent).not.toMatch(/Ping|The later message|Finding mentions|Getting your report/);
      expect(document.activeElement).toBe(close);
      expect(screen.getByRole('dialog')).toBeTruthy();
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
    expect(await screen.findByRole('blockquote')).toBeTruthy();
    expect(document.activeElement).toBe(close);
    expect(pane.scrollTop).toBe(42);
  } finally { f.dispose(); stop(); }
});

it.each(['the panel', 'an open quote'])('says in %s what is coming while the mentions are renewed', async place => {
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
    await screen.findByText('The later message.');
    const quote = screen.getByRole('button', { name: /^Ping .*Quote 1/ });
    if (place === 'an open quote') {
      fireEvent.click(quote);
      await screen.findByRole('blockquote');
    } else quote.focus();
    heard.said.length = 0;
    vi.useFakeTimers();
    act(() => { publish('starting'); });
    const slot = document.querySelector('[data-reserved-region="conversation-subjects-content"] > [data-result-slot]')!;
    expect(slot.firstElementChild!.getAttribute('aria-hidden')).toBe('true');
    expect(slot.querySelectorAll('.MuiSkeleton-root')).toHaveLength(9);
    expect(slot.textContent).toBe('');
    if (place === 'the panel') {
      expect(document.activeElement).toBe(screen.getByRole('group', { name: 'Updating' }));
      expect(document.activeElement).toBe(slot);
    }
    await longGap(place === 'the panel' ? 'Finding mentions…' : 'Opening message…', heard.said);
    act(() => { publish('ready'); });
    await pass(1000);
    vi.useRealTimers();
    const back = await screen.findByRole('button', { name: /^Ping .*Quote 1/, hidden: true });
    if (place === 'the panel') expect(document.activeElement).toBe(back);
    expect(screen.queryByRole('group', { name: 'Updating' })).toBeNull();
    expect(document.body.textContent).not.toMatch(/Finding mentions…|Opening message…/);
    expect(heard.said).toHaveLength(1);
  } finally { vi.useRealTimers(); heard.stop(); f.dispose(); stop(); }
});

/** An open panel and quote of a fan with two conversations. The Summary is ready until then and never after. */
async function removalFixture() {
  const f = await reviewedSubjectsFixture();
  f.saved.conversations = ['alice', 'alice-second'];
  f.store.applySnapshot(snapshot([conversation('alice', 'Alice', AS_OF, null), conversation('carol', 'Carol', AS_OF, null)]));
  const read = vi.fn((): Response | Promise<Response> => Response.json(f.saved));
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => url.endsWith('/startup/readiness')
    ? new Promise<Response>(() => {}) : init?.method === 'POST' ? f.evidence(init) : read());
  const stop = startReadiness(vi.fn(), 'scope');
  let analytics: 'ready' | 'starting' = 'ready';
  const report = (findings: 'ready' | 'starting', removed?: Record<string, number>, markers?: { metrics: string; findings: string }) => act(() => {
    acceptReadiness({ binding: 'scope', inbox: 'ready', findings, analytics, removed }, markers);
    f.analyticsStore.setState(findings === 'ready' ? { publication: f.publication, publicationStatus: 'available' }
      : { publication: null, publicationStatus: 'renewing' });
  });
  report('ready');
  renderInbox(f.store, apiFor({ alice: page('alice', []), carol: page('carol', []) }), true);
  await screen.findByText('The later message.');
  fireEvent.click(screen.getByRole('button', { name: /^Ping .*Quote 1/ }));
  await screen.findByRole('blockquote');
  await act(async () => new Promise(resolve => setTimeout(resolve, 500)));
  analytics = 'starting';
  const heard = announcements();
  return { ...f, read, report, said: heard.said,
    refuse: () => read.mockImplementation(() => Response.json({ detail: { code: 'report_waiting_for_capture', availability: 'building' } }, { status: 503 })),
    answer: () => read.mockImplementation(() => Response.json(f.saved)),
    gone: () => expect(document.body.textContent).not.toMatch(/Ping|The later message/),
    back: async () => {
      expect(await screen.findByRole('heading', { name: 'Ping', hidden: true })).toBeTruthy();
      expect((await screen.findByRole('blockquote')).textContent).toContain('Ping');
    },
    dispose: () => { vi.useRealTimers(); heard.stop(); f.dispose(); stop(); } };
}

it('leaves an open panel and quote alone and opens another panel while messages of another fan are removed', async () => {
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
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    f.report('starting', { bob: 4 });
    f.saved.conversations = ['carol'];
    fireEvent.click(screen.getByRole('button', { name: /Conversation with Carol/ }));
    await waitFor(() => expect(f.read).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole('heading', { name: 'Ping' })).toBeTruthy();
  } finally { f.dispose(); }
});

it.each([
  ['in its conversation', { alice: 1 }],
  ['in another conversation with this fan', { bob: 1, 'alice-second': 2 }],
  ['that names no conversation', undefined],
])('clears an open panel and quote for a removal %s and opens them again before the Summary', async (_case, removed) => {
  const f = await removalFixture();
  try {
    vi.useFakeTimers();
    f.refuse();
    f.report('starting', removed);
    f.gone();
    for (let second = 0; second < 20; second++) { await pass(1000); f.gone(); }
    expect(document.body.textContent).toContain('Opening message…');
    expect(document.body.textContent).not.toMatch(/couldn’t/);
    f.answer();
    f.report('ready');
    await pass(1000);
    vi.useRealTimers();
    await f.back();
  } finally { f.dispose(); }
});

it('clears an open panel for every later removal of this fan and for no repeated one', async () => {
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
  ['the same markers', true, (f: Awaited<ReturnType<typeof removalFixture>>) => f.report('ready', undefined, { metrics: '1', findings: '1' })],
  ['changed markers', false, (f: Awaited<ReturnType<typeof removalFixture>>) => f.report('ready', undefined, { metrics: '1', findings: '2' })],
  ['no markers', false, (f: Awaited<ReturnType<typeof removalFixture>>) => f.report('ready')],
  ['a removal that names another fan', false, (f: Awaited<ReturnType<typeof removalFixture>>) => f.report('starting', { bob: 1 })],
])('after a lost connection, %s keep an open panel: %s', async (_case, kept, frame) => {
  const f = await removalFixture();
  try {
    act(() => checkConnectionReadiness({ metrics: '1', findings: '1' }));
    const shown = document.body.innerHTML;
    frame(f);
    if (kept) expect(document.body.innerHTML).toBe(shown);
    else {
      f.gone();
      f.report('ready', undefined, { metrics: '1', findings: '2' });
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
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Show more' }));
    const last = () => act(async () => held.resolve(Response.json({ ...f.saved, conversations: ['alice'],
      row_page: { next_cursor: null, has_more: false, items: [{ ...row, subject_id: 2 }] } })));
    if (order === 'after') {
      await last();
      expect(await screen.findByRole('heading', { name: 'Second' })).toBeTruthy();
      expect(screen.getByRole('heading', { name: 'Ping' })).toBeTruthy();
    }
    f.report('starting', { 'alice-second': 1 });
    if (order === 'during') await last();
    expect(screen.queryByRole('heading', { name: 'Ping' })).toBeNull();
  } finally { f.dispose(); }
});

it('clears the open quote when the next read of the panel is refused', async () => {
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

it('names the mentions, not a report, and keeps trying by itself when the panel can’t open them', async () => {
  const f = await reviewedSubjectsFixture();
  const words = 'We couldn’t open this fan’s mentions. The app keeps trying.';
  const read = vi.fn(async (): Promise<Response> => new Response(null, { status: 500 }));
  vi.stubGlobal('fetch', async (_url: string, init?: RequestInit) => init?.method === 'POST' ? f.evidence(init) : read());
  f.analyticsStore.setState({ publication: f.publication, publicationStatus: 'available' });
  vi.useFakeTimers();
  try {
    f.render();
    const wait = async (seconds: number) => { while (seconds--) await pass(1000); };
    await wait(11);
    expect(read).toHaveBeenCalledTimes(3);
    expect(screen.queryByText(words)).toBeNull();
    await wait(2);
    expect(screen.getByText(words)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(screen.queryByText(/saved report/)).toBeNull();
    await wait(2);
    expect(read).toHaveBeenCalledTimes(4);
    expect(screen.getByText(words)).toBeTruthy();
    read.mockImplementation(async () => Response.json(f.saved));
    await wait(18);
    expect(screen.getByRole('heading', { name: 'Ping' })).toBeTruthy();
    expect(screen.queryByText(words)).toBeNull();
  } finally { vi.useRealTimers(); f.dispose(); }
});

it('keeps an Inbox quote through a publication of the same message', async () => {
  const f = await reviewedSubjectsFixture();
  const next = { ...f.publication, publication_revision: 3, publication_id: '11111111111141118111111111111111' };
  const fresh = JSON.parse(JSON.stringify(f.saved).replaceAll(f.publication.publication_id, next.publication_id));
  fresh.publication = next;
  const posts: string[] = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (init?.method !== 'POST') return Response.json(f.analyticsStore.getState().publication === next ? fresh : f.saved);
    const ref = JSON.parse(String(init.body));
    if (ref.span) posts.push(ref.report_publication);
    return f.evidence(init);
  });
  f.analyticsStore.setState({ publication: f.publication });
  try {
    f.render();
    fireEvent.click(await screen.findByRole('button', { name: /^Ping .*Quote 1/ }));
    const quote = await screen.findByRole('blockquote');
    vi.useFakeTimers();
    act(() => f.analyticsStore.setState({ publication: next }));
    expect(screen.getByRole('blockquote')).toBe(quote);
    await act(async () => vi.advanceTimersByTimeAsync(10));
    vi.useRealTimers();
    await waitFor(() => expect(posts).toEqual([f.publication.publication_id, next.publication_id]));
    expect(await screen.findByRole('blockquote')).toBeTruthy();
  } finally { vi.useRealTimers(); f.dispose(); }
});
