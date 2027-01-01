import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useLayoutEffect } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ChatListPane } from '../src/components/inbox/ChatListPane';
import { MessageStreamPane } from '../src/components/inbox/MessageStreamPane';
import type {
  AnalyticsMetric,
  InboxResult,
  MessagePageResponse,
  StateSnapshotPayload,
} from '../src/protocol';
import { createMessageApi, MessageApiError, type MessageApi } from '../src/services/messageApi';
import { startReadiness } from '../src/services/startupReadiness';
import { websocketService } from '../src/services/websocketService';
import { bridgeTransportStore, createBridgeTransportStore, type ConversationMessageState } from '../src/store/transportStore';
import { theme } from '../src/theme';
import { emptyHeader, PageHeader, pageStatus } from './pageHeader';
import { pass } from './renewal';
import OperatorInboxView from '../src/views/OperatorInboxView';

const projection = {
  status: 'current' as const,
  canonical_revision: 3,
  projected_revision: 3,
  projected_at: '2026-07-19T12:00:00Z',
  reason: null,
};

const conversationCoverage = {
  status: 'partial' as const,
  boundary: null,
  earliest_available_at: null,
  latest_acquired_at: '2026-07-19T12:00:00Z',
  data_as_of: '2026-07-19T12:00:00Z',
  reason_code: null,
};

function page(items: MessagePageResponse['items'], olderCursor: string | null): MessagePageResponse {
  return {
    creator_account_id: 'creator-1',
    conversation_id: 'conversation-1',
    projection_generation: 'generation-1',
    read_revision: 3,
    generated_at: '2026-07-19T12:00:00Z',
    items,
    older_cursor: olderCursor,
    has_older_stored_items: olderCursor !== null,
    conversation_coverage: conversationCoverage,
    projection,
  };
}

function metric(value: number): AnalyticsMetric {
  return {
    value,
    basis: 'synced_subset',
    observed_range: {
      start: '2026-07-18T12:00:00Z',
      end: '2026-07-19T12:00:00Z',
    },
    complete_range: null,
    sample_size: 2,
    as_of: '2026-07-19T12:00:00Z',
    projection_revision: 3,
  };
}

function snapshot(): StateSnapshotPayload {
  return {
    creator_account_id: 'creator-1',
    view_revision: 3,
    generated_at: '2026-07-19T12:00:00Z',
    conversations: [
      {
        conversation_id: 'conversation-1',
        platform_user_id: 'fan-1',
        display_name: 'Fan One',
        unread_count: 0,
        last_message_at: '2026-07-19T12:00:00Z',
        latest_message: {
          message_id: 'new-2',
          text: 'Newest',
          sent_at: '2026-07-19T12:00:00Z',
          direction: 'inbound',
          sentiment: 'unknown',
        },
        coverage: conversationCoverage,
      },
    ],
    analytics: {
      total_conversations: metric(1),
      total_messages: metric(2),
      inbound_messages: metric(2),
      outbound_messages: metric(0),
    },
    coverage: {
      status: 'partial',
      phase: 'backfilling',
      generation_id: '10000000-0000-4000-8000-000000000001',
      as_of: '2026-07-19T12:00:00Z',
      discovered_conversations: 1,
      complete_conversations: 0,
      complete_as_of: null,
      reason: null,
    },
    projection,
    live_freshness: {
      status: 'current',
      last_observed_at: '2026-07-19T12:00:00Z',
      last_committed_at: '2026-07-19T12:00:00Z',
      expires_at: '2026-07-19T12:02:00Z',
      pending_count: 0,
      reason: null,
    },
  };
}

// jsdom has no scrollIntoView.
const scrollIntoView = HTMLElement.prototype.scrollIntoView = vi.fn();

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
  scrollIntoView.mockClear();
});

describe('Inbox REST paging', () => {
  it('advances freshness without copying the list or retrying an errored page', async () => {
    const store = createBridgeTransportStore();
    store.bindAccount('creator-1');
    store.applySnapshot(snapshot());
    const getPage = vi.fn(async () => { throw new MessageApiError('Invalid.', 200); });
    render(<ThemeProvider theme={theme}><OperatorInboxView messageApi={{ getPage }} store={store} /></ThemeProvider>);
    await waitFor(() => expect(getPage).toHaveBeenCalledOnce());
    const first = store.getState();
    await act(async () => {
      expect(store.applyDelta({ creator_account_id: 'creator-1', committed_at: snapshot().generated_at,
        view_revision: 4, changes: [{ type: 'live_freshness.replace', live_freshness: snapshot().live_freshness }],
      })).toBe('applied');
    });
    expect(getPage).toHaveBeenCalledTimes(1);
    expect(store.getState().viewRevision).toBe(4);
    expect(store.getState().conversations).toBe(first.conversations);
    expect(store.getState().messagePages).toBe(first.messagePages);
  });

  it('recovers the selected page after a stalled body and two stale cursors', async () => {
    vi.useFakeTimers();
    const store = createBridgeTransportStore();
    store.bindAccount('creator-1');
    store.applySnapshot(snapshot());
    const request = vi.fn<typeof fetch>();
    request.mockImplementationOnce(async (_, init) => new Response(new ReadableStream({
      start(controller) { init?.signal?.addEventListener('abort', () => controller.error(init.signal?.reason)); },
    }))).mockResolvedValueOnce(new Response(null, { status: 409 })).mockResolvedValueOnce(new Response(null, { status: 409 }))
      .mockResolvedValueOnce(Response.json(page([], null)));
    try {
      render(<ThemeProvider theme={theme}><OperatorInboxView messageApi={createMessageApi({ fetch: request })} store={store} /></ThemeProvider>);
      await act(() => vi.advanceTimersByTimeAsync(11999));
      expect(request).toHaveBeenCalledTimes(1);
      await act(() => vi.advanceTimersByTimeAsync(1));
      expect(request.mock.calls[0][1]?.signal?.aborted).toBe(true);
      expect(screen.getByRole('button', { name: /Messages couldn’t load/ })).toBeTruthy();
      // The next read is refused because the chat moved on, and so is the one that follows at once.
      await act(() => vi.advanceTimersByTimeAsync(2000));
      expect(request).toHaveBeenCalledTimes(3);
      expect(screen.getByRole('button', { name: /Messages couldn’t load/ })).toBeTruthy();
      await act(() => vi.advanceTimersByTimeAsync(4000));
      expect(request).toHaveBeenCalledTimes(4);
      expect(screen.getByText('No messages saved yet')).toBeTruthy();
      await act(() => vi.advanceTimersByTimeAsync(30000));
      expect(request).toHaveBeenCalledTimes(4);
    } finally { vi.useRealTimers(); }
  });

  it('ignores a late predecessor and opens it afresh on returning', async () => {
    const store = createBridgeTransportStore();
    store.bindAccount('creator-1');
    const data = snapshot();
    data.conversations.push({ ...data.conversations[0], conversation_id: 'other', display_name: 'Fan Two' });
    store.applySnapshot(data);
    let release!: (value: MessagePageResponse) => void;
    const getPage = vi.fn<MessageApi['getPage']>().mockImplementationOnce(() => new Promise(resolve => { release = resolve; }))
      .mockImplementation(async ({ conversationId }) => ({ ...page([], null), conversation_id: conversationId }));
    render(<ThemeProvider theme={theme}><OperatorInboxView messageApi={{ getPage }} store={store} /></ThemeProvider>);
    fireEvent.click(screen.getByRole('button', { name: /Conversation with Fan Two/ }));
    await screen.findByText('No messages saved yet');
    await act(async () => release(page([], 'obsolete')));
    expect(store.getState().messagePages['conversation-1']).toMatchObject({ items: [], olderCursor: null });
    fireEvent.click(screen.getByRole('button', { name: /Conversation with Fan One/ }));
    await waitFor(() => expect(getPage).toHaveBeenCalledTimes(3));
    expect(store.getState().messagePages['conversation-1'].olderCursor).toBeNull();
  });

  it('searches past the first window without leaking a replaced result', async () => {
    const binding = 'boot.scope';
    const store = bridgeTransportStore;
    const search = vi.spyOn(websocketService, 'search').mockImplementation(() => {});
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' },
      { headers: { 'X-Bridge-Binding': binding } })));
    const stop = startReadiness(vi.fn(), binding);
    try {
      store.bindAccount('creator-1');
      store.acceptSession({ creator_account_id: 'creator-1', binding, connection_id: 'connection',
        bridge_session_id: 'session', negotiated_protocol_version: '2', server_version: 'test' });
      store.applySnapshot(snapshot());
      const rows = snapshot().conversations;
      render(<ThemeProvider theme={theme}><ChatListPane conversations={rows} onSelectConversation={vi.fn()}
        selectedConversationId={null} isLoading={false} /></ThemeProvider>);
      const input = screen.getByRole('textbox', { name: 'Search conversations' });
      fireEvent.change(input, { target: { value: '★' } });
      await waitFor(() => expect(search.mock.calls.at(-1)?.[0]).toBe('★'));
      const late = search.mock.calls.at(-1)![3]!;
      const reply: InboxResult = { creator_account_id: 'creator-1', total: 1, more: false,
        items: [{ ...rows[0], conversation_id: 'outside', display_name: 'Outside' }] };
      act(() => late(reply));
      expect(await screen.findByText('Outside')).toBeTruthy();
      fireEvent.change(input, { target: { value: 'b' } });
      act(() => late(reply));
      expect(screen.queryByText('Outside')).toBeNull();
      act(() => search.mock.calls.at(-1)![3]!(reply));
      expect(await screen.findByText('Outside')).toBeTruthy();
      act(() => store.reset());
      expect(screen.queryByText('Outside')).toBeNull();
    } finally { cleanup(); stop(); store.reset(); vi.unstubAllGlobals(); }
  });

  it('does not abort its initial request when publishing the loading state', async () => {
    let resolvePage: ((value: MessagePageResponse) => void) | null = null;
    let requestSignal: AbortSignal | undefined;
    const getPage = vi.fn(({ signal }: { signal?: AbortSignal }) => {
      requestSignal = signal;
      return new Promise<MessagePageResponse>((resolve) => {
        resolvePage = resolve;
      });
    });
    const store = createBridgeTransportStore();
    store.bindAccount('creator-1');
    store.applySnapshot(snapshot());

    render(
      <ThemeProvider theme={theme} defaultMode="light">
        <OperatorInboxView messageApi={{ getPage }} store={store} />
      </ThemeProvider>,
    );

    await waitFor(() => expect(getPage).toHaveBeenCalledTimes(1));
    expect(requestSignal?.aborted).toBe(false);
    await act(async () => {
      resolvePage?.(page([], null));
      await Promise.resolve();
    });
    expect(requestSignal?.aborted).toBe(false);
    expect(screen.getByText('No messages saved yet')).toBeTruthy();
  });

  it('retries one errored page after the readiness key changes without looping', async () => {
    const getPage = vi.fn(async () => {
      throw new MessageApiError('Invalid.', 400);
    });
    const store = createBridgeTransportStore();
    store.bindAccount('creator-1');
    store.applySnapshot(snapshot());

    render(
      <ThemeProvider theme={theme} defaultMode="light">
        <OperatorInboxView messageApi={{ getPage }} store={store} />
      </ThemeProvider>,
    );

    expect(await screen.findByRole('button', { name: /Messages couldn’t load/ })).toBeTruthy();
    await waitFor(() => expect(getPage).toHaveBeenCalledTimes(1));

    act(() => {
      store.setAgent({
        creator_account_id: 'creator-1',
        status: 'connected',
        agent_installation_id: '10000000-0000-4000-8000-000000000001',
        connection_id: '20000000-0000-4000-8000-000000000002',
        required_config_revision: 'config-8',
        applied_config_revision: 'config-8',
        required_history_settings_revision: 0,
        applied_history_settings_revision: 0,
        last_heartbeat_at: '2026-07-19T12:00:01Z',
        degraded_reason: null,
        browser: null,
      });
    });

    await waitFor(() => expect(getPage).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole('button', { name: /Messages couldn’t load/ })).toBeTruthy();
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 25));
    });
    expect(getPage).toHaveBeenCalledTimes(2);

    act(() => {
      store.setAgent({
        ...store.getState().agent!,
        last_heartbeat_at: '2026-07-19T12:00:02Z',
      });
    });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 25));
    });
    expect(getPage).toHaveBeenCalledTimes(2);
  });

  it('loads the latest bounded window then prepends an older page without losing current rows', async () => {
    let olderResolved = false;
    const rect = (top: number, height: number): DOMRect => ({
      bottom: top + height,
      height,
      left: 0,
      right: 320,
      top,
      width: 320,
      x: 0,
      y: top,
      toJSON: () => ({}),
    });
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function () {
      if (this.dataset.messageScroll === 'true') return rect(100, 400);
      if (this.dataset.messageId === 'new-1') return rect(olderResolved ? 180 : 120, 40);
      if (this.dataset.messageId === 'old-1') return rect(120, 40);
      return rect(0, 0);
    });

    const latest = page(
      [
        {
          message_id: 'new-1',
          text: 'Recent one',
          sent_at: '2026-07-19T11:59:00Z',
          direction: 'inbound',
          sentiment: 'unknown',
        },
        {
          message_id: 'new-2',
          text: 'Newest',
          sent_at: '2026-07-19T12:00:00Z',
          direction: 'inbound',
          sentiment: 'unknown',
        },
      ],
      'cursor-older',
    );
    const older = page(
      [
        {
          message_id: 'old-1',
          text: 'Earlier message',
          sent_at: '2026-07-18T12:00:00Z',
          direction: 'outbound',
          sentiment: 'unknown',
        },
      ],
      null,
    );
    const getPage = vi.fn(async ({ before }: { before?: string | null }) => {
      if (before !== 'cursor-older') return latest;
      olderResolved = true;
      return older;
    });
    const api: MessageApi = { getPage };
    const store = createBridgeTransportStore();
    store.bindAccount('creator-1');
    store.applySnapshot(snapshot());

    render(
      <ThemeProvider theme={theme} defaultMode="light">
        <OperatorInboxView messageApi={api} store={store} />
      </ThemeProvider>,
    );

    const stream = await screen.findByRole('region', { name: 'Fan One' });
    expect(await within(stream).findByText('Newest')).toBeTruthy();
    const scrollContainer = stream.querySelector<HTMLElement>('[data-message-scroll="true"]');
    expect(scrollContainer).not.toBeNull();
    expect(scrollContainer?.hasAttribute('aria-live')).toBe(false);
    expect(stream.querySelector('[role="status"][aria-live="polite"]')).not.toBeNull();
    const loadEarlier = screen.getByRole('button', { name: 'Load earlier messages' });
    loadEarlier.focus();
    expect(document.activeElement).toBe(loadEarlier);
    fireEvent.click(loadEarlier);
    expect(await screen.findByText('Earlier message')).toBeTruthy();
    expect(within(stream).getByText('Newest')).toBeTruthy();
    await waitFor(() => expect(getPage).toHaveBeenCalledTimes(2));
    expect(getPage.mock.calls[1][0].before).toBe('cursor-older');
    expect(scrollContainer?.scrollTop).toBe(60);
    const boundary = within(stream).getByText('No earlier messages on this computer');
    expect(screen.queryByRole('button', { name: 'Load earlier messages' })).toBeNull();
    expect(document.activeElement).toBe(boundary);
  });
});

it('keeps access to earlier search matches after last-page deletion', async()=>{
  const binding='boot.scope';
  const store=bridgeTransportStore;
  const search=vi.spyOn(websocketService,'search').mockImplementation(()=>{});
  vi.stubGlobal('fetch', vi.fn(async()=>Response.json({inbox:'ready',findings:'ready',analytics:'ready'},{headers:{'X-Bridge-Binding':binding}})));
  const stop=startReadiness(vi.fn(),binding);
  try{
    store.bindAccount('creator-1');
    store.acceptSession({ creator_account_id:'creator-1',binding,connection_id:'connection',bridge_session_id:'session',negotiated_protocol_version:'2',server_version:'test' });
    const data=snapshot();
    data.conversations=Array.from({length:51},(_,i)=>({...data.conversations[0],conversation_id:'c'+i,display_name:'Fan '+i}));
    const rows=data.conversations;
    store.applySnapshot({...data,conversations:rows.slice(0,50)});
    const ui=(items: typeof rows)=><ThemeProvider theme={theme}><ChatListPane conversations={items} onSelectConversation={vi.fn()} selectedConversationId={null} isLoading={false} /></ThemeProvider>;
    const view=render(ui(rows));
    fireEvent.change(screen.getByRole('textbox',{name:'Search conversations'}),{target:{value:'Fan'}});
    const reply=(items: typeof rows,total:number,more:boolean)=>act(()=>search.mock.calls.at(-1)![3]!({creator_account_id:'creator-1',total,more,items}));
    reply(rows.slice(0,50),51,true);
    fireEvent.click(screen.getByRole('button',{name:'Next results'}));
    reply(rows.slice(50),51,false);
    expect(screen.getByRole('button',{name:'Previous results'})).toBeTruthy();
    act(()=>{store.applySnapshot({...data,view_revision:4,conversations:rows.slice(0,50)});});
    view.rerender(ui(rows.slice(0,50)));
    reply([],50,false);
    expect(screen.queryByText('No matching conversations')).toBeNull();
    expect(search.mock.calls.at(-1)?.[2]).toBeNull();
    reply(rows.slice(0, 50), 50, false);
    expect(screen.getByText('Fan 0')).toBeTruthy();
    fireEvent.change(screen.getByRole('textbox', { name: 'Search conversations' }), { target: { value: 'a' } });
    fireEvent.click(screen.getByRole('button', { name: /Unread/ }));
    expect(search.mock.calls.at(-1)?.slice(0, 3)).toEqual(['a', true, null]);
    expect(screen.getByText(/of 50$/)).toBeTruthy();
    reply([{ ...rows[0], unread_count: 1 }], 1, false);
    expect(screen.getByText('Fan 0')).toBeTruthy();
    expect(screen.getByText('1 of 50')).toBeTruthy();
  }finally{cleanup();stop();store.reset();vi.unstubAllGlobals();}
});

const liveWindow = { start: '00', rank: 'a1' as string | null, total: 130, unread: 81, previous: null as string | null,
  next: 'b1' as string | null, selected: null, generation: 'generation-1', revision: 3 };

it('keeps an outside selection and its page when the inbox window moves', async () => {
  const store = createBridgeTransportStore();
  store.bindAccount('creator-1');
  const data = snapshot();
  const selected = data.conversations[0];
  const visible = { ...selected, display_name: 'Visible', conversation_id: 'other' };
  const window = { ...liveWindow, selected };
  expect(store.applySnapshot({ ...data, conversations: [visible], window })).toBe(true);
  const epoch = store.beginMessagePage('conversation-1');
  expect(store.applyMessagePage(page([], null), 'replace', epoch)).toBe('applied');
  const held = store.getState().messagePages['conversation-1'];
  const change = vi.spyOn(websocketService, 'setInboxWindow').mockImplementation(() => undefined);
  render(<ThemeProvider theme={theme}><ChatListPane conversations={[visible]} window={window}
    selectedConversationId="conversation-1" isLoading={false} onSelectConversation={vi.fn()} /></ThemeProvider>);
  expect(screen.getByText('130')).toBeTruthy();
  expect(screen.getByRole('button', { name: /Unread.*81/ })).toBeTruthy();
  const pane = screen.getByRole('list', { name: 'Conversation list' }).parentElement!;
  fireEvent.scroll(pane, { target: { scrollTop: 140 } });
  expect(change).toHaveBeenLastCalledWith({ start: 'a1' });
  fireEvent.click(screen.getByRole('button', { name: 'Next conversations' }));
  fireEvent.scroll(pane, { target: { scrollTop: 0 } });
  expect(change).toHaveBeenLastCalledWith({ start: 'b1' });
  store.applySnapshot({ ...data, conversations: [visible], view_revision: 4, window });
  expect(store.getState().messagePages['conversation-1']).toBe(held);
  expect(store.getState().dataRevision).toBe(3);
  store.applySnapshot({ ...data, conversations: [visible], window: { ...window, selected: null }, view_revision: 5 });
  expect(store.getState().messagePages['conversation-1']).toBeUndefined();
});

function paging() {
  const change = vi.spyOn(websocketService, 'setInboxWindow').mockImplementation(() => undefined);
  const row = snapshot().conversations[0];
  const ui = (inbox: typeof liveWindow, rows = 1) => <ThemeProvider theme={theme}><ChatListPane
    conversations={Array.from({ length: rows }, (_, index) => ({ ...row, conversation_id: 'c' + index }))} window={inbox}
    selectedConversationId={null} isLoading={false} onSelectConversation={vi.fn()} /></ThemeProvider>;
  const view = render(ui(liveWindow));
  const pane = () => screen.getByRole('list', { name: 'Conversation list' }).parentElement!;
  const scrollTo = (top: number) => fireEvent.scroll(pane(), { target: { scrollTop: top } });
  return { change, ui, view, pane, scrollTo };
}

it('shows the newest chats at the top again after another chat got a message', () => {
  const { change, ui, view, scrollTo } = paging();
  scrollTo(140);
  expect(change.mock.calls).toEqual([[{ start: 'a1' }]]);
  view.rerender(ui({ ...liveWindow, start: 'a1', previous: '00' }));
  scrollTo(280);
  expect(change).toHaveBeenCalledTimes(1);
  scrollTo(0);
  expect(change.mock.calls).toEqual([[{ start: 'a1' }], [{ start: '00' }]]);
  view.rerender(ui(liveWindow));
  scrollTo(140);
  expect(change).toHaveBeenLastCalledWith({ start: 'a1' });
  expect(change).toHaveBeenCalledTimes(3);
});

it('releases a scrolled page when the list goes away and when a search ends at the top', () => {
  const { change, ui, view, scrollTo } = paging();
  scrollTo(140);
  view.unmount();
  expect(change.mock.calls).toEqual([[{ start: 'a1' }], [{ start: '00' }]]);
  cleanup();

  const binding = 'boot.scope';
  vi.spyOn(websocketService, 'search').mockImplementation(() => {});
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' }, { headers: { 'X-Bridge-Binding': binding } })));
  const stop = startReadiness(vi.fn(), binding);
  try {
    bridgeTransportStore.bindAccount('creator-1');
    bridgeTransportStore.acceptSession({ creator_account_id: 'creator-1', binding, connection_id: 'connection',
      bridge_session_id: 'session', negotiated_protocol_version: '2', server_version: 'test' });
    render(ui(liveWindow));
    const pane = screen.getByRole('list', { name: 'Conversation list' }).parentElement!;
    fireEvent.scroll(pane, { target: { scrollTop: 140 } });
    expect(change).toHaveBeenLastCalledWith({ start: 'a1' });
    const box = screen.getByRole('textbox', { name: 'Search conversations' });
    fireEvent.change(box, { target: { value: 'Fan' } });
    fireEvent.scroll(pane, { target: { scrollTop: 0 } });
    expect(change).toHaveBeenCalledTimes(3);
    fireEvent.change(box, { target: { value: '' } });
    expect(change).toHaveBeenCalledTimes(4);
    expect(change).toHaveBeenLastCalledWith({ start: '00' });
  } finally { cleanup(); stop(); bridgeTransportStore.reset(); vi.unstubAllGlobals(); }
});

it('stays on a page after Next and waits for the answer to that request', () => {
  const { change, ui, view, pane, scrollTo } = paging();
  scrollTo(140);
  fireEvent.click(screen.getByRole('button', { name: 'Next conversations' }));
  expect(change).toHaveBeenLastCalledWith({ start: 'b1' });
  // The answer to the scroll arrives before the answer to Next.
  view.rerender(ui({ ...liveWindow, start: 'a1' }));
  scrollTo(140);
  expect(pane().scrollTop).toBe(140);
  // The chat at the requested place is gone, so the first row has another rank.
  const second = { ...liveWindow, start: 'b1', rank: 'b2', previous: '00', next: null };
  view.rerender(ui(second));
  expect(pane().scrollTop).toBe(0);
  scrollTo(140);
  scrollTo(0);
  expect(change).toHaveBeenCalledTimes(2);
  fireEvent.click(screen.getByRole('button', { name: 'Previous conversations' }));
  expect(change).toHaveBeenLastCalledWith({ start: '00' });
  view.rerender(ui(second));
  expect(change).toHaveBeenCalledTimes(3);
  view.rerender(ui(liveWindow));
  scrollTo(140);
  expect(change).toHaveBeenLastCalledWith({ start: 'a1' });
});

it('leaves a page whose rows are all gone', () => {
  const { change, ui, view } = paging();
  view.rerender(ui({ ...liveWindow, start: 'b1', rank: null, previous: 'a5', next: null }, 0));
  expect(change.mock.calls).toEqual([[{ start: 'a5' }]]);
});

it('retires the window before a replacement session has a snapshot', () => {
  const store = createBridgeTransportStore();
  const bind = () => store.acceptSession({ creator_account_id: 'creator-1', connection_id: crypto.randomUUID(),
    bridge_session_id: crypto.randomUUID(), binding: 'owner', negotiated_protocol_version: '2', server_version: 'test' });
  store.bindAccount('creator-1');
  bind();
  const data = snapshot();
  store.applySnapshot({ ...data, window: { start: '00', generation: 'generation-1', revision: 3, total: 1, unread: 0,
    selected: data.conversations[0], previous: null, next: null } });
  store.markDisconnected();
  bind();
  expect(store.getState()).toMatchObject({ conversations: [], analytics: null, viewRevision: null });
  expect(store.getState().window).toBeUndefined();
  expect(store.getState().dataRevision).toBeUndefined();
});

it('rejects a same-generation reply after a message cache clear', () => {
  const store = createBridgeTransportStore();
  store.bindAccount('creator-1');
  store.applySnapshot(snapshot());
  const epoch = store.beginMessagePage('conversation-1');
  store.clearMessageCache();
  expect(store.applyMessagePage(page([], null), 'replace', epoch)).toBe('stale');
  expect(store.getState().messagePages).toEqual({});
});

it('loads the newest page after earlier messages were loaded and an update arrives', async () => {
  const store = createBridgeTransportStore();
  store.bindAccount('creator-1');
  const data = snapshot();
  const window = { total: 2, unread: 0, selected: data.conversations[0], previous: null, next: null, generation: 'generation-1', revision: 3 };
  store.applySnapshot({ ...data, window });
  const messages = (start: number) => Array.from({ length: 50 }, (_, n) => ({
    message_id: String(start + n).padStart(3, '0'), text: null, sent_at: data.generated_at,
    direction: 'inbound' as const, sentiment: 'unknown' as const,
  }));
  store.applyMessagePage(page(messages(51), 'position'));
  store.applyMessagePage(page(messages(1), 'earlier'), 'prepend');
  const getPage = vi.fn<MessageApi['getPage']>(async () => ({ ...page(messages(51), 'new-cursor'), projection_generation: 'generation-2' }));
  render(<ThemeProvider theme={theme}><OperatorInboxView store={store} messageApi={{ getPage }} /></ThemeProvider>);
  await act(async () => { store.applySnapshot({ ...data, window: { ...window, generation: 'generation-2' }, view_revision: 4 }); });
  await waitFor(() => expect(getPage).toHaveBeenCalledOnce());
  expect(Object.keys(getPage.mock.calls[0][0]).sort()).toEqual(['before', 'conversationId', 'limit', 'signal']);
  await waitFor(() => expect(store.getState().messagePages['conversation-1'].items.at(-1)?.message_id).toBe('100'));
});

it.each([false, true])('restores the visible message and pixel offset across activation, rebind %s', async rebind => {
  const store = createBridgeTransportStore();
  const data = snapshot();
  const bind = () => store.acceptSession({ creator_account_id: 'creator-1', connection_id: crypto.randomUUID(),
    bridge_session_id: crypto.randomUUID(), binding: 'owner', negotiated_protocol_version: '2', server_version: 'test' });
  store.bindAccount('creator-1');
  bind();
  const view = { total: 2, unread: 0, selected: data.conversations[0], previous: null, next: null, generation: 'generation-1', revision: 3 };
  store.applySnapshot({ ...data, window: view });
  const messages = (start: number) => Array.from({ length: 50 }, (_, n) => ({
    message_id: String(start + n).padStart(3, '0'), text: null, sent_at: data.generated_at,
    direction: 'inbound' as const, sentiment: 'unknown' as const,
  }));
  store.setActiveConversation('conversation-1');
  store.applyMessagePage(page(messages(101), 'top'));
  store.applyMessagePage(page(messages(51), 'middle'), 'prepend');
  store.applyMessagePage(page(messages(1), 'first'), 'prepend');
  const getPage = vi.fn<MessageApi['getPage']>(async () => ({ ...page(messages(100), 'new'), projection_generation: 'generation-2' }));
  const rect = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    return new DOMRect(0, this.dataset.messageId === '125' ? getPage.mock.calls.length ? 23 : -7 : -1, 100,
      this.dataset.messageId === '125' ? 45 : 0);
  });
  try {
    render(<ThemeProvider theme={theme}><OperatorInboxView store={store} messageApi={{ getPage }} /></ThemeProvider>);
    const stream = document.querySelector<HTMLElement>('[data-message-scroll]')!;
    Object.defineProperty(stream, 'scrollHeight', { value: 900 });
    stream.scrollTop = 100;
    fireEvent.scroll(stream);
    if (rebind) {
      await act(async () => { store.markDisconnected(); bind(); });
      expect(store.getState().messagePages).toEqual({});
    }
    await act(async () => { store.applySnapshot({ ...data, window: { ...view, generation: 'generation-2' }, view_revision: 4 }); });
    await waitFor(() => expect(getPage).toHaveBeenCalledOnce());
    expect(getPage.mock.calls[0][0]).toMatchObject({ around: '125', generation: 'generation-2' });
    expect(document.querySelector<HTMLElement>('[data-message-scroll]')!.scrollTop).toBe(130);
  } finally { rect.mockRestore(); }
});

it('keeps a pending page when the selected window echoes the same generation', async () => {
  const store = createBridgeTransportStore();
  store.bindAccount('creator-1');
  const data = snapshot();
  const window = { total: 2, unread: 0, selected: null, previous: null, next: null, generation: 'generation-1', revision: 3 };
  store.applySnapshot({ ...data, window });
  const result = Promise.withResolvers<ReturnType<typeof page>>();
  const getPage = vi.fn<MessageApi['getPage']>(() => result.promise);
  render(<ThemeProvider theme={theme}><OperatorInboxView store={store} messageApi={{ getPage }} /></ThemeProvider>);
  await waitFor(() => expect(getPage).toHaveBeenCalledOnce());
  await act(async () => { store.applySnapshot({ ...data, view_revision: 4, window: { ...window, selected: data.conversations[0] } }); });
  expect(getPage).toHaveBeenCalledOnce();
  expect(getPage.mock.calls[0][0].signal?.aborted).toBe(false);
  await act(async () => result.resolve(page([], null)));
  expect(store.getState().messagePages['conversation-1'].status).toBe('ready');
});

it.each(['same', 'session', 'binding', 'generation', 'clear'])(
  'keeps a completed page through a freshness-only reconnect and rejects changed scope %s', async change => {
    const store = createBridgeTransportStore();
    store.bindAccount('creator-1');
    const bind = (replacement: boolean) => store.acceptSession({ creator_account_id: 'creator-1',
      connection_id: crypto.randomUUID(), negotiated_protocol_version: '2', server_version: 'test',
      bridge_session_id: replacement && change === 'session' ? 'other' : 'doc',
      binding: replacement && change === 'binding' ? 'new' : 'boot.scope' });
    bind(false);
    const data = snapshot();
    const window = { total: 2, unread: 0, selected: data.conversations[0], previous: null, next: null, generation: 'generation-1', revision: 3 };
    store.applySnapshot({ ...data, window });
    const first = page([{ message_id: '001', text: null, sent_at: data.generated_at, direction: 'inbound', sentiment: 'unknown' }], null);
    expect(store.applyMessagePage(first)).toBe('applied');
    store.markDisconnected();
    const shown = store.getState();
    bind(true);
    if (['session', 'binding'].includes(change)) {
      expect(store.getState()).toMatchObject({ messagePages: {}, conversations: [], analytics: null, viewRevision: null });
    } else {
      expect(store.getState()).toMatchObject({ messagePages: shown.messagePages, conversations: shown.conversations,
        analytics: shown.analytics, window: shown.window, viewRevision: 3, bindingRevision: 2, readModelState: 'loading' });
    }
    if (change === 'clear') store.clearMessageCache();
    store.applySnapshot({ ...data, view_revision: 5, window: { ...window,
      generation: change === 'generation' ? 'generation-2' : window.generation } });
    if (change !== 'same') {
      expect(store.getState().messagePages['conversation-1']?.items.length ?? 0).toBe(0);
      return;
    }
    const getPage = vi.fn<MessageApi['getPage']>(async () => first);
    render(<ThemeProvider theme={theme}><OperatorInboxView store={store} messageApi={{ getPage }} /></ThemeProvider>);
    await act(async () => {});
    expect(getPage).not.toHaveBeenCalled();
    expect(store.getState().messagePages['conversation-1'].items).toHaveLength(1);
  });

const message = (id: string) => ({ message_id: id, text: null, sent_at: '2026-07-19T12:00:00Z',
  direction: 'inbound' as const, sentiment: 'unknown' as const });
const open = { total: 2, unread: 0, selected: snapshot().conversations[0], previous: null, next: null, generation: 'generation-1', revision: 3 };
const later = (items: MessagePageResponse['items']) => ({ ...page(items, null), projection_generation: 'generation-2' });

const place = (top: number) => vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
  return this.dataset.messageId ? new DOMRect(0, top, 100, 20) : new DOMRect(0, 0, 100, 0);
});

function openInbox(items: MessagePageResponse['items'], getPage: MessageApi['getPage'], older: string | null = null) {
  const store = createBridgeTransportStore();
  const bind = () => store.acceptSession({ creator_account_id: 'creator-1', connection_id: crypto.randomUUID(),
    bridge_session_id: 'doc', binding: 'owner', negotiated_protocol_version: '2', server_version: 'test' });
  store.bindAccount('creator-1');
  bind();
  store.applySnapshot({ ...snapshot(), window: open });
  store.setActiveConversation('conversation-1');
  store.applyMessagePage(page(items, older));
  // jsdom has no layout: every message is 20 px high at the top of the stream.
  place(0);
  render(<ThemeProvider theme={theme}><OperatorInboxView store={store} messageApi={{ getPage }} /></ThemeProvider>);
  const stream = document.querySelector<HTMLElement>('[data-message-scroll]')!;
  const shown = () => [...stream.querySelectorAll<HTMLElement>('[data-message-id]')].map(item => item.dataset.messageId);
  const update = () => act(async () => {
    store.applySnapshot({ ...snapshot(), view_revision: 4, window: { ...open, generation: 'generation-2' } });
  });
  return { store, bind, stream, shown, update };
}

it('keeps the list, the open conversation and its scroll position through a reconnect of the same page', async () => {
  const getPage = vi.fn<MessageApi['getPage']>(async () => page([], null));
  const { store, bind, stream, shown } = openInbox([message('new-1'), message('new-2')], getPage);
  Object.defineProperty(stream, 'scrollHeight', { value: 900 });
  stream.scrollTop = 100;
  fireEvent.scroll(stream);
  await act(async () => { store.markDisconnected(); bind(); });
  expect(document.querySelector('[data-message-scroll]')).toBe(stream);
  expect(shown()).toEqual(['new-1', 'new-2']);
  expect(stream.scrollTop).toBe(100);
  expect(screen.queryByRole('status', { name: 'Loading messages' })).toBeNull();
  expect(screen.getByRole('list', { name: 'Conversation list' }).textContent).toContain('Fan One');
  expect(getPage).not.toHaveBeenCalled();
});

it('keeps the open conversation on screen through an update and follows the newest message', async () => {
  const next = Promise.withResolvers<MessagePageResponse>();
  const getPage = vi.fn<MessageApi['getPage']>(() => next.promise);
  const { stream, shown, update } = openInbox([message('new-1'), message('new-2')], getPage);
  fireEvent.scroll(stream);
  await update();
  await waitFor(() => expect(getPage).toHaveBeenCalledOnce());
  expect(getPage.mock.calls[0][0].around).toBeUndefined();
  expect(shown()).toEqual(['new-1', 'new-2']);
  expect(screen.queryByRole('status', { name: 'Loading messages' })).toBeNull();
  expect(screen.queryByText('Loading earlier…')).toBeNull();
  scrollIntoView.mockClear();
  await act(async () => next.resolve({ ...later([message('new-1'), message('new-2'), message('new-3')]), older_cursor: 'older', has_older_stored_items: true }));
  expect(document.querySelector('[data-message-scroll]')).toBe(stream);
  expect(shown()).toEqual(['new-1', 'new-2', 'new-3']);
  expect(scrollIntoView).toHaveBeenCalledWith({ block: 'end' });
  expect(screen.queryByRole('button', { name: 'Latest messages' })).toBeNull();
});

it.each([true, false])('keeps a scrolled-up creator at the same message and offers the latest only when it is missing, newest loaded %s', async loaded => {
  const next = Promise.withResolvers<MessagePageResponse>();
  const getPage = vi.fn<MessageApi['getPage']>(() => next.promise);
  const { stream, shown, update } = openInbox([message('new-0'), message('new-1'), message('new-2')], getPage);
  Object.defineProperty(stream, 'scrollHeight', { value: 900 });
  stream.scrollTop = 100;
  fireEvent.scroll(stream);
  await update();
  await waitFor(() => expect(getPage).toHaveBeenCalledOnce());
  expect(getPage.mock.calls[0][0]).toMatchObject({ around: 'new-0', generation: 'generation-2' });
  expect(shown()).toEqual(['new-0', 'new-1', 'new-2']);
  expect(stream.scrollTop).toBe(100);
  scrollIntoView.mockClear();
  place(30);
  await act(async () => next.resolve(later([message('new-0'), message('new-1'), ...(loaded ? [message('new-2')] : [])])));
  expect(stream.scrollTop).toBe(130);
  expect(scrollIntoView).not.toHaveBeenCalled();
  expect(screen.queryAllByRole('button', { name: 'Latest messages' })).toHaveLength(loaded ? 0 : 1);
});

it.each([false, true])('says which conversation is on the screen, narrow %s', async narrow => {
  if (narrow) vi.stubGlobal('matchMedia', (query: string) => ({ matches: /max-width/.test(query), media: query, addEventListener: vi.fn(), removeEventListener: vi.fn(), addListener: vi.fn(), removeListener: vi.fn() }));
  const change = vi.spyOn(websocketService, 'setInboxWindow').mockImplementation(() => undefined);
  const store = bridgeTransportStore;
  try {
    store.bindAccount('creator-1');
    store.applySnapshot(snapshot());
    const { unmount } = render(<ThemeProvider theme={theme}><OperatorInboxView store={store} messageApi={{ getPage: vi.fn(async () => page([], null)) }} /></ThemeProvider>);
    await act(async () => {});
    if (narrow) {
      // The list covers the conversation until one is opened.
      expect(change).toHaveBeenLastCalledWith({ selected: null, shown: null });
      fireEvent.click(within(screen.getByRole('list', { name: 'Conversation list' })).getByRole('button'));
      expect(change).toHaveBeenLastCalledWith({ selected: 'conversation-1', shown: 'conversation-1' });
      fireEvent.click(screen.getByRole('button', { name: 'Back to conversations' }));
      expect(change).toHaveBeenLastCalledWith({ selected: 'conversation-1', shown: null });
    } else expect(change).toHaveBeenLastCalledWith({ selected: null, shown: 'conversation-1' });
    unmount();
    expect(change).toHaveBeenLastCalledWith({ selected: null, shown: null, start: '00' });
  } finally { store.reset(); vi.unstubAllGlobals(); }
});

it('moves the conversation to a message outside the loaded page and keeps the shown ones until it arrives', async () => {
  const next = Promise.withResolvers<MessagePageResponse>();
  const getPage = vi.fn<MessageApi['getPage']>(() => next.promise);
  const { store, stream, shown } = openInbox([message('new-0'), message('new-1')], getPage);
  await act(async () => store.openMessage('conversation-1', 'far-1', 96));
  expect(getPage).toHaveBeenCalledOnce();
  expect(getPage.mock.calls[0][0]).toMatchObject({ around: 'far-1', generation: 'generation-1' });
  expect(shown()).toEqual(['new-0', 'new-1']);
  // Scrolling in the meantime does not change where it goes.
  Object.defineProperty(stream, 'scrollHeight', { value: 900 });
  stream.scrollTop = 100;
  fireEvent.scroll(stream);
  scrollIntoView.mockClear();
  place(30);
  await act(async () => next.resolve(page([message('far-0'), message('far-1'), message('far-2')], null)));
  expect(shown()).toEqual(['far-0', 'far-1', 'far-2']);
  expect(stream.scrollTop).toBe(100 + 30 - 96);
  expect(scrollIntoView).not.toHaveBeenCalled();
  expect(screen.getByRole('button', { name: 'Latest messages' })).toBeTruthy();
});

it('goes to the newest message when the opened one is gone', async () => {
  const next = Promise.withResolvers<MessagePageResponse>();
  const { store, stream, shown } = openInbox([message('new-1'), message('new-2')], vi.fn<MessageApi['getPage']>(() => next.promise));
  Object.defineProperty(stream, 'scrollHeight', { value: 900 });
  stream.scrollTop = 100;
  fireEvent.scroll(stream);
  await act(async () => store.openMessage('conversation-1', 'gone', 96));
  scrollIntoView.mockClear();
  await act(async () => next.resolve(page([message('new-1'), message('new-2')], null)));
  expect(shown()).toEqual(['new-1', 'new-2']);
  expect(scrollIntoView).toHaveBeenCalledExactlyOnceWith({ block: 'end' });
});

it.each([200, 500])('still goes to the opened message when its page is read again after a failure (%i)', async status => {
  vi.useFakeTimers();
  const getPage = vi.fn<MessageApi['getPage']>().mockRejectedValueOnce(new MessageApiError('Refused.', status));
  const { store, shown } = openInbox([message('new-0'), message('new-1')], getPage);
  await act(async () => store.openMessage('conversation-1', 'far-1', 96));
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  getPage.mockImplementation(async () => page([message('far-0'), message('far-1'), message('far-2')], null));
  scrollIntoView.mockClear();
  place(30);
  await pass(2000);
  expect(getPage).toHaveBeenCalledTimes(2);
  expect(getPage.mock.calls[1][0]).toMatchObject({ around: 'far-1', generation: 'generation-1' });
  expect(shown()).toEqual(['far-0', 'far-1', 'far-2']);
  expect(document.querySelector('[data-message-scroll]')!.scrollTop).toBe(30 - 96);
  expect(scrollIntoView).not.toHaveBeenCalled();
});

/** The inbox with a chat whose messages have not come yet. */
function openChat(getPage: MessageApi['getPage']) {
  const store = createBridgeTransportStore();
  store.bindAccount('creator-1');
  store.applySnapshot(snapshot());
  render(<ThemeProvider theme={theme}><PageHeader /><OperatorInboxView store={store} messageApi={{ getPage }} /></ThemeProvider>);
  return store;
}

it('reads a chat again by itself and says so only when that lasts', async () => {
  vi.useFakeTimers();
  let fails = true;
  const getPage = vi.fn<MessageApi['getPage']>(async () => {
    if (fails) throw new TypeError('Failed to fetch');
    return page([message('new-1')], null);
  });
  openChat(getPage);
  await pass(2999);
  expect(getPage).toHaveBeenCalledTimes(2);
  expect(screen.queryByRole('button', { name: /Messages couldn’t load/ })).toBeNull();
  expect(screen.queryByRole('alert')).toBeNull();
  await pass(1);
  expect(screen.getAllByRole('button', { name: /Messages couldn’t load/ })).toHaveLength(1);
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  expect(pageStatus().label).toBe('');
  await pass(12_000);
  expect(getPage).toHaveBeenCalledTimes(4);
  expect(screen.getAllByRole('button', { name: /Messages couldn’t load/ })).toHaveLength(1);
  fails = false;
  await pass(16_000);
  expect(getPage).toHaveBeenCalledTimes(5);
  expect(screen.queryByRole('alert')).toBeNull();
  expect(document.querySelectorAll('[data-message-id]')).toHaveLength(1);
  await pass(60_000);
  expect(getPage).toHaveBeenCalledTimes(5);
});

it.each([[400, 'Messages couldn’t load.'], [403, 'This conversation is no longer available.'], [404, 'This conversation is no longer available.']])('offers no other try for a chat that is refused (%i)', async (status, words) => {
  vi.useFakeTimers();
  const getPage = vi.fn<MessageApi['getPage']>(async () => { throw new MessageApiError('Refused.', status); });
  openChat(getPage);
  await pass(0);
  expect(screen.getByText(words)).toBeTruthy();
  expect(screen.queryByRole('alert')).toBeNull();
  expect(Boolean(document.querySelector('[data-phase=closed]'))).toBe(status === 400);
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  await pass(60_000);
  expect(getPage).toHaveBeenCalledOnce();
});

it('keeps the messages while the app asks for newer ones, and marks the failed renewal', async () => {
  vi.useFakeTimers();
  const getPage = vi.fn<MessageApi['getPage']>().mockRejectedValue(new MessageApiError('Refused.', 500));
  render(<PageHeader />);
  const { shown, update } = openInbox([message('new-1'), message('new-2')], getPage);
  await update();
  await pass(2999);
  expect(pageStatus().label).not.toBe('Some things couldn’t load');
  await pass(1);
  expect(screen.getByRole('button', { name: /Messages couldn’t update/ })).toBeTruthy();
  expect(pageStatus().label).toBe('');
  expect(shown()).toEqual(['new-1', 'new-2']);
  expect(screen.queryByRole('alert')).toBeNull();
  getPage.mockResolvedValue(later([message('new-2'), message('new-3')]));
  await pass(30_000);
  expect(shown()).toEqual(['new-2', 'new-3']);
  expect(pageStatus().label).not.toBe('Couldn’t refresh this chat');
});

it('keeps the messages when an answer can’t be read, and asks again automatically', async () => {
  vi.useFakeTimers();
  const getPage = vi.fn<MessageApi['getPage']>().mockRejectedValue(new MessageApiError('Invalid.', 200));
  render(<PageHeader />);
  const { shown, update } = openInbox([message('new-1'), message('new-2')], getPage);
  await update();
  await pass(3000);
  expect(pageStatus().label).toBe('');
  expect(screen.getByRole('button', { name: /Messages couldn’t update/ })).toBeTruthy();
  expect(shown()).toEqual(['new-1', 'new-2']);
  await pass(60_000);
  expect(getPage.mock.calls.length).toBeGreaterThan(1);
  getPage.mockResolvedValue(later([message('new-2'), message('new-3')]));
  await pass(30_000);
  expect(shown()).toEqual(['new-2', 'new-3']);
  expect(pageStatus().label).not.toBe('Couldn’t refresh this chat');
});

it.each([
  ['a service that can’t answer', new MessageApiError('Failed.', 500)],
  ['an unreadable answer', new MessageApiError('Invalid.', 200)],
])('repeats the same earlier page after %s', async (_name, error) => {
  vi.useFakeTimers();
  const getPage = vi.fn<MessageApi['getPage']>().mockRejectedValue(error);
  render(<PageHeader />);
  const { shown } = openInbox([message('new-1'), message('new-2')], getPage, 'older');
  const before = pageStatus();
  const button = screen.getByRole('button', { name: 'Load earlier messages' });
  const line = () => screen.queryAllByRole('button', { name: /Earlier messages couldn’t load/ });
  fireEvent.click(button);
  await pass(2999);
  expect([button.textContent, line()]).toEqual(['Loading earlier…', []]);
  await pass(1);
  expect(line()).toHaveLength(1);
  expect(button.isConnected).toBe(false);
  expect(shown()).toEqual(['new-1', 'new-2']);
  expect(pageStatus().label).toBe('');
  const reads = getPage.mock.calls.length;
  getPage.mockResolvedValue(page([message('old-1')], null));
  await pass(3000);
  expect(pageStatus()).toEqual(before);
  expect(getPage.mock.calls.map(([{ before }]) => before)).toEqual(Array(reads + 1).fill('older'));
  expect(shown()).toHaveLength(3);
  expect(line()).toEqual([]);
});

it.each([403, 404])('says that earlier messages aren’t available, without a button (%i)', async status => {
  vi.useFakeTimers();
  const getPage = vi.fn<MessageApi['getPage']>().mockRejectedValue(new MessageApiError('Refused.', status));
  const { shown, update } = openInbox([message('new-1')], getPage, 'older');
  const button = screen.getByRole('button', { name: 'Load earlier messages' });
  button.focus();
  fireEvent.click(button);
  await pass(0);
  expect(button.isConnected).toBe(false);
  expect(document.activeElement!.textContent).toBe('Earlier messages are no longer available.');
  expect(shown()).toEqual(['new-1']);
  expect(screen.queryByText('This conversation is no longer available.')).toBeNull();
  // The next page of newest messages says anew whether there are earlier ones.
  getPage.mockResolvedValue({ ...later([message('new-1')]), older_cursor: 'older', has_older_stored_items: true });
  await update();
  await pass(0);
  expect(screen.getByRole('button', { name: 'Load earlier messages' })).toBeTruthy();
});

it('doesn’t ask for earlier messages while the newest ones can’t be read', async () => {
  vi.useFakeTimers();
  const getPage = vi.fn<MessageApi['getPage']>().mockRejectedValue(new MessageApiError('Failed.', 500));
  const { update } = openInbox([message('new-1')], getPage, 'older');
  await update();
  await pass(12_000);
  const button = screen.getByRole<HTMLButtonElement>('button', { name: 'Load earlier messages' });
  expect(button.disabled).toBe(true);
  getPage.mockResolvedValue({ ...later([message('new-1')]), older_cursor: 'older', has_older_stored_items: true });
  await pass(30_000);
  expect(button.disabled).toBe(false);
});

it('ends the repeats of a chat with the chat', async () => {
  vi.useFakeTimers();
  const store = createBridgeTransportStore();
  store.bindAccount('creator-1');
  const data = snapshot();
  data.conversations.push({ ...data.conversations[0], conversation_id: 'other', display_name: 'Fan Two' });
  store.applySnapshot(data);
  const getPage = vi.fn<MessageApi['getPage']>(async ({ conversationId }) => {
    if (conversationId === 'conversation-1') throw new TypeError('Failed to fetch');
    return { ...page([], null), conversation_id: conversationId };
  });
  render(<ThemeProvider theme={theme}><OperatorInboxView messageApi={{ getPage }} store={store} /></ThemeProvider>);
  await pass(1000);
  fireEvent.click(screen.getByRole('button', { name: /Conversation with Fan Two/ }));
  await pass(60_000);
  expect(getPage.mock.calls.map(([{ conversationId }]) => conversationId)).toEqual(['conversation-1', 'other']);
  expect(screen.queryByRole('alert')).toBeNull();
});

it('moves to a loaded message without a read, and to the newest one when the message is gone', () => {
  const store = createBridgeTransportStore();
  store.bindAccount('creator-1');
  store.applySnapshot({ ...snapshot(), window: open });
  store.setActiveConversation('conversation-1');
  store.applyMessagePage(page([message('new-1'), message('new-2')], null));
  const current = () => store.getState().messagePages['conversation-1'];
  store.openMessage('conversation-1', 'new-1', 96);
  expect(current()).toMatchObject({ projection, status: 'ready', reading: { messageId: 'new-1', pixelOffset: 96 } });
  store.openMessage('conversation-1', 'gone', 96);
  expect(current()).toMatchObject({ projection: null, status: 'idle', items: [{}, {}], reading: { messageId: 'gone' } });
  expect(store.applyMessagePage(page([message('new-1'), message('new-2')], null), 'replace', store.beginMessagePage('conversation-1'))).toBe('applied');
  expect(current().reading).toBeUndefined();
});

it.each(['loaded', 'unloaded'])('marks the opened message, takes the lost focus and leads back to the %s newest message', newest => {
  const marked = { messageId: 'a-1', words: 'garden', span: { start: 12, end: 18 } };
  const state = { ...loaded(['a-0', 'a-1', 'a-2'], newest === 'unloaded'), reading: { messageId: 'a-1', pixelOffset: 96 } };
  state.items[1].text = 'How is your garden?';
  const reload = vi.fn(), onLatest = vi.fn();
  const view = (mark: typeof marked | null) => <ThemeProvider theme={theme}><MessageStreamPane conversation={snapshot().conversations[0]} isLoading={false} isOnline={false}
    messageState={state} marked={mark} onLoadOlder={vi.fn()} onReloadLatest={reload} onRetry={vi.fn()} onLatest={onLatest} /></ThemeProvider>;
  const height = vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockReturnValue(900);
  vi.useFakeTimers({ now: new Date('2026-07-25T12:00:00Z') });
  try {
    const { rerender } = render(view(marked));
    const row = document.querySelector<HTMLElement>('[data-message-id="a-1"]')!;
    expect(document.activeElement).toBe(row);
    expect([...document.querySelectorAll('mark')].map(item => item.textContent)).toEqual(['garden']);
    expect(getComputedStyle(within(row).getByRole('article')).boxShadow).toContain('0 0 0 2px');
    expect(screen.getByText('Showing the message from 19 Jul.')).toBeTruthy();
    scrollIntoView.mockClear();
    fireEvent.click(screen.getByRole('button', { name: 'Latest messages' }));
    expect(onLatest).toHaveBeenCalledOnce();
    expect(reload).toHaveBeenCalledTimes(newest === 'unloaded' ? 1 : 0);
    expect(scrollIntoView).toHaveBeenCalledTimes(newest === 'unloaded' ? 0 : 1);
    rerender(view(null));
    expect(document.querySelector('mark')).toBeNull();
    expect(screen.queryAllByRole('button', { name: 'Latest messages' })).toHaveLength(newest === 'unloaded' ? 1 : 0);
  } finally { vi.useRealTimers(); height.mockRestore(); }
});

it('keeps replaced messages through a long read and a failed one, and removes them when they are refused', () => {
  vi.useFakeTimers();
  try {
    const store = createBridgeTransportStore();
    store.bindAccount('creator-1');
    store.applySnapshot({ ...snapshot(), window: open });
    store.setActiveConversation('conversation-1');
    store.applyMessagePage(page([message('new-1')], null));
    store.applySnapshot({ ...snapshot(), view_revision: 4, window: { ...open, generation: 'generation-2' } });
    store.beginMessagePage('conversation-1');
    expect(store.getState().messagePages['conversation-1']).toMatchObject({ status: 'loading', projection: null, items: [{ message_id: 'new-1' }] });
    vi.advanceTimersByTime(60_000);
    expect(store.getState().messagePages['conversation-1'].items).toHaveLength(1);
    store.failMessagePage('conversation-1', { recovery: 'repeats', since: Date.now(), next: null, answer: null });
    expect(store.getState().messagePages['conversation-1']).toMatchObject({ status: 'error', items: [{ message_id: 'new-1' }] });
    store.failMessagePage('conversation-1', { recovery: 'none', since: Date.now(), next: null, answer: null });
    expect(store.getState().messagePages['conversation-1']).toMatchObject({ status: 'error', items: [] });
  } finally { vi.useRealTimers(); }
});

it('clears a chat that no longer exists at once', () => {
  const store = createBridgeTransportStore();
  store.bindAccount('creator-1');
  store.applySnapshot({ ...snapshot(), window: open });
  store.setActiveConversation('conversation-1');
  store.applyMessagePage(page([message('new-1')], null));
  store.applySnapshot({ ...snapshot(), conversations: [], view_revision: 5, window: { ...open, total: 0, selected: null, generation: 'generation-3' } });
  expect(store.getState().messagePages).toEqual({});
});

it('shows the loading rows, not an empty conversation, while a page without messages waits to load', () => {
  render(pane('conversation-1', { ...loaded([]), projection: null, status: 'idle' }));
  expect(screen.getByRole('status', { name: 'Loading messages' })).toBeTruthy();
  expect(screen.queryByText(/No messages/)).toBeNull();
});

const loaded = (ids: string[], latest = false): ConversationMessageState => ({ items: ids.map(message), olderCursor: null,
  hasOlderStoredItems: false, hasNewerUncachedItems: latest, conversationCoverage, projection, projectionGeneration: 'generation-1',
  readRevision: 3, generatedAt: null, status: 'ready', error: null });
const pane = (conversationId: string, state: ConversationMessageState | null, onReloadLatest = vi.fn(), probe = () => {}) => {
  function Probe() { useLayoutEffect(probe); return null; }
  return <ThemeProvider theme={theme}><MessageStreamPane conversation={{ ...snapshot().conversations[0], conversation_id: conversationId }}
    isLoading={false} isOnline={false} messageState={state} onLoadOlder={vi.fn()} onReloadLatest={onReloadLatest} onRetry={vi.fn()} /><Probe /></ThemeProvider>;
};

it.each(['first', 'uncached', 'cached'])('opens a chat at its newest message, %s', kind => {
  const { rerender } = render(pane('conversation-1', kind === 'first' ? null : loaded(['a-1', 'a-2'])));
  if (kind !== 'first') {
    const stream = document.querySelector<HTMLElement>('[data-message-scroll]')!;
    Object.defineProperty(stream, 'scrollHeight', { value: 900 });
    stream.scrollTop = 100;
    fireEvent.scroll(stream);
  }
  if (kind === 'uncached') rerender(pane('other', null));
  scrollIntoView.mockClear();
  rerender(pane(kind === 'first' ? 'conversation-1' : 'other', loaded(['b-1', 'b-2'])));
  expect(scrollIntoView).toHaveBeenCalledExactlyOnceWith({ block: 'end' });
  expect(scrollIntoView.mock.contexts[0]).toBe(document.querySelector('[data-message-scroll] li:last-child'));
});

it('scrolls to the newest message in the frame that shows the messages', () => {
  const seen: number[] = [];
  const probe = () => { seen.push(scrollIntoView.mock.calls.length); };
  const { rerender } = render(pane('conversation-1', loaded(['a-1']), vi.fn(), probe));
  const stream = document.querySelector<HTMLElement>('[data-message-scroll]')!;
  Object.defineProperty(stream, 'scrollHeight', { value: 900 });
  stream.scrollTop = 100;
  fireEvent.scroll(stream);
  scrollIntoView.mockClear();
  rerender(pane('other', loaded(['b-1']), vi.fn(), probe));
  expect(seen.at(-1)).toBe(1);
});

it('ends at the newest message after Latest messages', () => {
  const reload = vi.fn();
  const { rerender } = render(pane('conversation-1', loaded(['a-1', 'a-2'], true), reload));
  const stream = document.querySelector<HTMLElement>('[data-message-scroll]')!;
  Object.defineProperty(stream, 'scrollHeight', { value: 900 });
  stream.scrollTop = 100;
  fireEvent.scroll(stream);
  fireEvent.click(screen.getByRole('button', { name: 'Latest messages' }));
  expect(reload).toHaveBeenCalledOnce();
  rerender(pane('conversation-1', null, reload));
  scrollIntoView.mockClear();
  rerender(pane('conversation-1', loaded(['a-2', 'a-3']), reload));
  expect(scrollIntoView).toHaveBeenCalledExactlyOnceWith({ block: 'end' });
});

/** jsdom has no layout. In this one each of 50 messages is `row` px high in a view of 400 px, and a narrow chat has higher ones. */
function laidOutChat() {
  let row = 20, shown = true, top = 0;
  const ids = Array.from({ length: 50 }, (_, n) => `m-${10 + n}`);
  const sized = new Map<Element, () => void>();
  vi.stubGlobal('ResizeObserver', class {
    callback: () => void;
    constructor(callback: () => void) { this.callback = callback; }
    observe(node: Element) { sized.set(node, this.callback); }
    disconnect() {}
  });
  const isStream = (node: Element) => node.hasAttribute('data-message-scroll');
  const clamp = (value: number) => Math.min(Math.max(value, 0), shown ? ids.length * row - 400 : 0);
  const define = (name: 'clientWidth' | 'clientHeight' | 'scrollHeight', value: () => number) =>
    vi.spyOn(HTMLElement.prototype, name, 'get').mockImplementation(function (this: HTMLElement) { return shown && isStream(this) ? value() : 0; });
  define('clientWidth', () => 12_000 / row);
  define('clientHeight', () => 400);
  define('scrollHeight', () => ids.length * row);
  Object.defineProperty(HTMLElement.prototype, 'scrollTop', { configurable: true, get: () => top, set: (value: number) => { top = clamp(value); } });
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    const { messageId } = this.dataset;
    return messageId ? new DOMRect(0, (Number(messageId.slice(2)) - 10) * row - top, 100, row) : new DOMRect(0, 0, 100, isStream(this) ? 400 : 0);
  });
  scrollIntoView.mockImplementation(() => { top = clamp(Infinity); });
  const chat = loaded([...ids]);
  const { rerender } = render(pane('conversation-1', chat));
  const stream = document.querySelector<HTMLElement>('[data-message-scroll]')!;
  const observe = () => act(() => sized.get(stream)!());
  const scrollEnd = () => fireEvent(stream, new Event('scrollend'));
  observe();
  return {
    top: () => top,
    /** A step of a scroll that still runs. */
    scrollOn: (value: number) => fireEvent.scroll(stream, { target: { scrollTop: value } }),
    scrollTo: (value: number) => { fireEvent.scroll(stream, { target: { scrollTop: value } }); scrollEnd(); },
    scrollEnd,
    resizeOnly: (height: number, visible = true) => { row = height; shown = visible; top = clamp(top); observe(); },
    /** The page changes the width itself, and the observer has yet to run. */
    renderAt: (height: number) => { row = height; top = clamp(top); rerender(pane('conversation-1', loaded([...ids]))); },
    observe,
    receive: () => { ids.push('m-60'); rerender(pane('conversation-1', loaded([...ids]))); },
    open: (conversationId: string, reading?: ConversationMessageState['reading']) => rerender(pane(conversationId, { ...chat, reading })),
    /** The browser clamps or anchors the position and says so before the observer runs, and says it again afterwards. */
    resize: (height: number, visible = true, browser = top) => {
      row = height; shown = visible; top = clamp(browser);
      fireEvent.scroll(stream);
      observe();
      fireEvent.scroll(stream);
      scrollEnd();
    },
  };
}

describe('the place in a chat that gets another width', () => {
  afterEach(() => {
    cleanup();
    scrollIntoView.mockReset();
    Reflect.deleteProperty(HTMLElement.prototype, 'scrollTop');
    vi.unstubAllGlobals();
  });

  it('stays at the newest message', () => {
    const chat = laidOutChat();
    expect(chat.top()).toBe(600);
    chat.resize(40);
    expect(chat.top()).toBe(1600);
    chat.resize(25);
    expect(chat.top()).toBe(850);
    chat.scrollTo(840);
    chat.resize(40);
    expect(chat.top()).toBe(1590);
    chat.scrollTo(100);
    chat.open('other');
    chat.resize(20);
    expect(chat.top()).toBe(600);
  });

  it('keeps the message a conversation was opened at', () => {
    const chat = laidOutChat();
    chat.open('conversation-1', { messageId: 'm-30', pixelOffset: 96 });
    expect(chat.top()).toBe(304);
    chat.resize(40);
    expect(chat.top()).toBe(704);
  });

  it('keeps the message a scrolled-up creator was reading, in both directions', () => {
    const chat = laidOutChat();
    // The first message that begins in the view is the 11th, 15 px below its top.
    chat.scrollTo(205);
    for (const [row, top] of [[40, 425], [25, 260], [40, 425], [20, 205]]) {
      chat.resize(row, true, 330);
      expect(chat.top()).toBe(top);
    }
    chat.scrollTo(110);
    chat.resize(40);
    expect(chat.top()).toBe(230);
  });

  it('returns to a message after a width at which the chat could not scroll far enough', () => {
    const chat = laidOutChat();
    chat.resize(40);
    chat.scrollTo(5);
    chat.resize(20);
    expect(chat.top()).toBe(0);
    chat.resize(40);
    expect(chat.top()).toBe(5);
  });

  it('lets a running scroll go on at another width, and takes its end as the place', () => {
    const chat = laidOutChat();
    chat.scrollOn(500);
    chat.resizeOnly(40);
    expect(chat.top()).toBe(500);
    chat.scrollOn(405);
    chat.resizeOnly(25);
    expect(chat.top()).toBe(405);
    // The first message that begins in the view is the 18th, 20 px below its top.
    chat.scrollEnd();
    chat.resize(20);
    expect(chat.top()).toBe(320);
  });

  it('takes a step in the frame of another width as the creator’s own', () => {
    const chat = laidOutChat();
    chat.scrollTo(205);
    chat.renderAt(40);
    expect(chat.top()).toBe(425);
    chat.scrollTo(375);
    chat.observe();
    expect(chat.top()).toBe(375);
    chat.resize(20);
    expect(chat.top()).toBe(175);
  });

  it('keeps the message a creator had scrolled to when the chat is hidden during the scroll', () => {
    const chat = laidOutChat();
    chat.scrollOn(205);
    chat.resizeOnly(20, false);
    chat.resizeOnly(40);
    expect(chat.top()).toBe(425);
  });

  it.each([true, false])('shows a new message at the end after another width, and moves nothing for a reader above it, at the end %s', atEnd => {
    const chat = laidOutChat();
    if (!atEnd) chat.scrollTo(205);
    chat.resize(40);
    expect(chat.top()).toBe(atEnd ? 1600 : 425);
    scrollIntoView.mockClear();
    chat.receive();
    expect(scrollIntoView).toHaveBeenCalledTimes(atEnd ? 1 : 0);
    expect(chat.top()).toBe(atEnd ? 1640 : 425);
    chat.resize(20);
    expect(chat.top()).toBe(atEnd ? 620 : 205);
  });

  it('keeps the message while something else is shown in place of the chat', () => {
    const chat = laidOutChat();
    chat.scrollTo(205);
    chat.resize(20, false);
    expect(chat.top()).toBe(0);
    chat.resize(20);
    expect(chat.top()).toBe(205);
  });
});

it.each([true, false])('drops the reading place of a conversation that is no longer open, newest message loaded %s', newest => {
  const store = createBridgeTransportStore();
  store.bindAccount('creator-1');
  const data = snapshot();
  data.conversations.push({ ...data.conversations[0], conversation_id: 'conversation-2' });
  store.applySnapshot({ ...data, window: { ...open, selected: null } });
  store.setActiveConversation('conversation-1');
  store.rememberMessage('conversation-1', 'old-1', 12);
  store.applyMessagePage(page([message('old-1'), message(newest ? 'new-2' : 'old-2')], null));
  expect(store.getState().messagePages['conversation-1'].reading).toEqual({ messageId: 'old-1', pixelOffset: 12 });
  store.setActiveConversation(null);
  expect(store.getState().messagePages['conversation-1'].reading).toEqual({ messageId: 'old-1', pixelOffset: 12 });
  store.setActiveConversation('conversation-2');
  const left = store.getState().messagePages['conversation-1'];
  if (newest) expect(left).toMatchObject({ reading: undefined, hasNewerUncachedItems: false });
  else expect(left).toBeUndefined();
});

it('keeps search results through a drop and an update, until the view empties', async () => {
  const binding = 'boot.scope';
  const store = bridgeTransportStore;
  const search = vi.spyOn(websocketService, 'search').mockImplementation(() => {});
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' },
    { headers: { 'X-Bridge-Binding': binding } })));
  const stop = startReadiness(vi.fn(), binding);
  const session = (connection: string) => store.acceptSession({ creator_account_id: 'creator-1', binding, connection_id: connection,
    bridge_session_id: 'session', negotiated_protocol_version: '2', server_version: 'test' });
  try {
    store.bindAccount('creator-1');
    session('connection-1');
    store.applySnapshot(snapshot());
    const rows = snapshot().conversations;
    render(<ThemeProvider theme={theme}><ChatListPane conversations={rows} onSelectConversation={vi.fn()}
      selectedConversationId={null} isLoading={false} /></ThemeProvider>);
    fireEvent.change(screen.getByRole('textbox', { name: 'Search conversations' }), { target: { value: 'a' } });
    const reply = (name: string) => act(() => search.mock.calls.at(-1)![3]!({ creator_account_id: 'creator-1', total: 1, more: false,
      items: [{ ...rows[0], conversation_id: 'outside', display_name: name }] }));
    reply('Outside');
    const list = screen.getByRole('list', { name: 'Conversation list' });
    const shown = () => [screen.queryByText('Searching…'), screen.queryByText('Outside'), screen.queryByText('1 of 1'),
      screen.queryByRole('list', { name: 'Conversation list' }) === list].map(Boolean);
    expect(shown()).toEqual([false, true, true, true]);

    act(() => store.markDisconnected());
    expect(shown()).toEqual([false, true, true, true]);
    const asked = search.mock.calls.length;
    vi.useFakeTimers();
    act(() => { session('connection-2'); store.applySnapshot({ ...snapshot(), view_revision: 4 }); });
    expect(search.mock.calls.length).toBeGreaterThan(asked);
    expect(shown()).toEqual([false, true, true, true]);
    act(() => { vi.advanceTimersByTime(2000); });
    reply('Renamed');
    expect(screen.getByText('Renamed')).toBeTruthy();
    expect(screen.queryByRole('list', { name: 'Conversation list' }) === list).toBe(true);

    act(() => { store.applySnapshot({ ...snapshot(), view_revision: 5 }); });
    act(() => { vi.advanceTimersByTime(60_000); });
    expect(screen.getByText('Renamed')).toBeTruthy();

    reply('Outside');
    expect(screen.getByText('Outside')).toBeTruthy();
    act(() => { store.reset(); store.bindAccount('creator-1'); });
    act(() => { session('connection-3'); store.applySnapshot(snapshot()); });
    expect(screen.queryByText('Outside')).toBeNull();
  } finally { vi.useRealTimers(); cleanup(); stop(); store.reset(); vi.unstubAllGlobals(); }
});

it('leaves the focus ring of the search field to the box around it', () => {
  paging();
  const input = screen.getByRole('textbox', { name: 'Search conversations' });
  act(() => input.focus());
  const field = input.closest('.MuiInputBase-root')!;
  expect(field.classList.contains('Mui-focused')).toBe(true);
  // jsdom doesn't apply the outline shorthand to outline-style, so either may say none.
  const { outline, outlineStyle } = getComputedStyle(field);
  expect([outline, outlineStyle]).toContain('none');
});

it('shows an empty later page as loading, with the search field, while the list moves to an earlier page', () => {
  const { change, ui, view } = paging();
  view.rerender(ui({ ...liveWindow, start: 'b1', previous: 'a1' }, 0));
  expect(change).toHaveBeenLastCalledWith({ start: 'a1' });
  expect(screen.getByRole('status', { name: 'Loading conversations' })).toBeTruthy();
  expect(screen.getByRole('textbox', { name: 'Search conversations' })).toBeTruthy();
  expect(screen.queryByText('No conversations to show')).toBeNull();
  view.rerender(ui({ ...liveWindow, total: 0, unread: 0, next: null }, 0));
  expect(screen.getByText('No conversations to show')).toBeTruthy();
});

it('pins a scrolled page again after the view was emptied while a requested page was awaited', () => {
  const { change, ui, view, scrollTo } = paging();
  fireEvent.click(screen.getByRole('button', { name: 'Next conversations' }));
  expect(change).toHaveBeenLastCalledWith({ start: 'b1' });
  view.rerender(ui(undefined as unknown as typeof liveWindow));
  view.rerender(ui(liveWindow));
  scrollTo(140);
  expect(change).toHaveBeenLastCalledWith({ start: 'a1' });
});
