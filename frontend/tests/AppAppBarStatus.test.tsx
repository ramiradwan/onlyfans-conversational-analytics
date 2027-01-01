import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { Component, type ReactNode } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { Covered } from '../src/components/ui/Covered';
import { ReadSign } from '../src/components/ui/Missing';
import { quiet, usePageStatus, type PageStatus } from '../src/hooks/usePageStatus';
import { AppAppBar, getStatusPresentation } from '../src/layouts/AppAppBar';
import type { BridgeTransportState } from '../src/store/transportStore';
import { bridgeTransportStore, createBridgeTransportStore } from '../src/store/transportStore';
import { theme } from '../src/theme';
import { startWith } from './programFixture';

const AS_OF = '2026-07-19T12:00:00Z';

afterEach(() => {
  cleanup();
  bridgeTransportStore.reset();
});

function state(overrides: Partial<BridgeTransportState> = {}): BridgeTransportState {
  const initial = createBridgeTransportStore().getState();
  return {
    ...initial,
    connection: 'connected',
    creatorAccountId: 'creator-1',
    readModelState: 'realtime',
    viewRevision: 8,
    agent: {
      creator_account_id: 'creator-1',
      status: 'connected',
      agent_installation_id: '20000000-0000-4000-8000-000000000001',
      connection_id: '10000000-0000-4000-8000-000000000001',
      required_config_revision: 'config-8',
      applied_config_revision: 'config-8',
      required_history_settings_revision: 12,
      applied_history_settings_revision: 12,
      last_heartbeat_at: AS_OF,
      degraded_reason: null,
      browser: null,
    },
    system: {
      creator_account_id: 'creator-1',
      processing_mode: 'realtime',
      readiness: 'ready',
      updated_at: AS_OF,
      detail: null,
    },
    coverage: {
      status: 'complete',
      phase: 'complete',
      generation_id: '90000000-0000-4000-8000-000000000001',
      as_of: AS_OF,
      discovered_conversations: 4,
      complete_conversations: 4,
      complete_as_of: AS_OF,
      reason: null,
    },
    projection: {
      status: 'current',
      canonical_revision: 8,
      projected_revision: 8,
      projected_at: AS_OF,
      reason: null,
    },
    liveFreshness: {
      status: 'current',
      last_observed_at: AS_OF,
      last_committed_at: AS_OF,
      expires_at: new Date(Date.now() + 60000).toISOString(),
      pending_count: 0,
      reason: null,
    },
    snapshotProgress: {
      phase: 'complete',
      discoveredConversations: 4,
      completeConversations: 4,
      partialConversations: 0,
      percentage: 100,
    },
    ...overrides,
  };
}

function partialState(phase: 'backfilling' | 'paused'): BridgeTransportState {
  return state({
    coverage: {
      ...state().coverage,
      status: 'partial',
      phase,
      complete_conversations: 2,
      complete_as_of: null,
      reason: phase === 'paused' ? 'paused_by_creator' : 'conversation_evidence_missing',
    },
    snapshotProgress: {
      phase,
      discoveredConversations: 4,
      completeConversations: 2,
      partialConversations: 2,
      percentage: 50,
    },
  });
}

describe('the status of the open page', () => {
  const counting: PageStatus = { label: 'Getting your analytics ready…', sentence: 'A value appears when all its messages are counted.', waiting: true };
  function Page({ status, broken }: { status: PageStatus | null; broken?: boolean }) {
    usePageStatus(status);
    if (broken) throw new Error('fixture');
    return null;
  }
  class Boundary extends Component<{ children: ReactNode }> {
    state = { failed: false };
    static getDerivedStateFromError() { return { failed: true }; }
    render() { return this.state.failed ? null : this.props.children; }
  }
  const view = (page: ReactNode) => <ThemeProvider theme={theme}><AppAppBar onDrawerToggle={() => {}} /><Boundary>{page}</Boundary></ThemeProvider>;
  const labels = () => screen.queryAllByRole('button', { name: /^Status: /, hidden: true }).filter((pill) => getComputedStyle(pill).visibility !== 'hidden').map((pill) => pill.getAttribute('aria-label')!.slice(8, -14));

  it('comes after an error of the whole app and a lost connection, and before the status of the messages', () => {
    act(() => bridgeTransportStore.setConnection('connected'));
    const { rerender } = render(view(<Page status={null} />));
    const messages = labels();
    expect(messages).toEqual([]);
    rerender(view(<Page status={counting} />));
    expect(labels()).toEqual(Array(2).fill(counting.label));
    fireEvent.click(screen.getAllByRole('button', { name: /^Status: / })[0]!);
    const details = screen.getByRole('dialog', { name: 'Status details' });
    expect(within(details).getByText('Getting your analytics ready')).toBeTruthy();
    expect(within(details).getByText(counting.sentence)).toBeTruthy();
    expect(within(details).queryByText('Messages')).toBeNull();

    act(() => bridgeTransportStore.setConnection('reconnecting'));
    expect(labels()).toEqual(Array(2).fill(counting.label));
    // The first start of the app has no words of its own.
    act(() => bridgeTransportStore.setConnection('handshaking'));
    expect(labels()).toEqual(Array(2).fill(counting.label));
    act(() => bridgeTransportStore.setProtocolError({ code: 'unsupported_version', related_message_id: null, retryable: false, fatal: true, detail: '' }));
    expect(labels()).toEqual(Array(2).fill('Action needed'));
  });

  it('leaves with its page, also when the page fails', () => {
    act(() => bridgeTransportStore.setConnection('connected'));
    const { rerender } = render(view(null));
    const messages = labels();
    rerender(view(<Page status={counting} />));
    expect(labels()).toEqual(Array(2).fill(counting.label));
    rerender(view(null));
    expect(labels()).toEqual(messages);
    rerender(view(<Page status={counting} />));
    const report = vi.spyOn(console, 'error').mockImplementation(() => {});
    rerender(view(<Page status={counting} broken />));
    expect(labels()).toEqual(messages);
    report.mockRestore();
  });

  it.each(['page', 'part'] as const)('keeps the status of the other when the %s of a page and its part ends first', (first) => {
    act(() => bridgeTransportStore.setConnection('connected'));
    const own = { page: counting, part: { ...counting, label: 'Checking topics' } };
    const both = (page: PageStatus | null, part: PageStatus | null) => view(<><Page status={page} /><Page status={part} /></>);
    const { rerender } = render(both(null, null));
    const messages = labels();
    rerender(both(own.page, own.part));
    rerender(first === 'page' ? both(null, own.part) : both(own.page, null));
    expect(labels()).toEqual(Array(2).fill(own[first === 'page' ? 'part' : 'page'].label));
    rerender(both(null, null));
    expect(labels()).toEqual(messages);
  });

  it('keeps the header independent of a failed read in a visible or covered chat', () => {
    act(() => bridgeTransportStore.setConnection('connected'));
    const page = (cover: ReactNode) => view(<Covered cover={cover}>
      <ReadSign failure={{ missing: 'messages', recovery: 'repeats', answer: '500' }} />
    </Covered>);
    const { rerender } = render(view(null));
    const previous = labels();
    rerender(page(null));
    expect(labels()).toEqual(previous);
    expect(screen.getByRole('button', { name: /Messages couldn’t load/ })).toBeTruthy();
    rerender(page(<Page status={counting} />));
    expect(labels()).toEqual(Array(2).fill(counting.label));
    rerender(page(null));
    expect(labels()).toEqual(previous);
  });
});

describe('AppBar freshness authority', () => {
  it.each([['wide', 0], ['narrow', 1]] as const)('opens the %s version mismatch details without a recovery action', (_layout, index) => {
    bridgeTransportStore.setProtocolError({
      code: 'unsupported_version', related_message_id: null, retryable: false, fatal: true, detail: 'internal detail',
    });
    render(<ThemeProvider theme={theme}><AppAppBar onDrawerToggle={() => {}} /></ThemeProvider>);

    const pills = screen.getAllByRole('button', { name: 'Status: Action needed. Show details' });
    expect(pills).toHaveLength(2);
    fireEvent.click(pills[index]!);

    const details = within(screen.getByRole('dialog', { name: 'Status details' }));
    expect(details.getByText('The app and this page use different versions.')).toBeTruthy();
    expect(details.queryByText(/reload/i)).toBeNull();
    expect(details.queryByRole('button')).toBeNull();
    expect(details.queryByRole('link')).toBeNull();
  });

  it('keeps the place of the status without a status', () => {
    bridgeTransportStore.setConnection('reconnecting');
    render(<ThemeProvider theme={theme}><AppAppBar onDrawerToggle={() => {}} /></ThemeProvider>);
    const places = [...document.querySelectorAll('[data-reserved-region="freshness-status"]')];
    expect(screen.queryByRole('button', { name: /Status/ })).toBeNull();

    act(() => bridgeTransportStore.setConnection('handshaking'));
    expect(screen.queryByRole('dialog', { name: 'Status details' })).toBeNull();
    expect(screen.queryByRole('button', { name: /Status/ })).toBeNull();
    expect([...document.querySelectorAll('[data-reserved-region="freshness-status"]')]).toEqual(places);
    expect(places.map(place => getComputedStyle(place.firstElementChild!).visibility)).toEqual(['hidden', 'hidden']);
  });

  it('reports fatal protocol errors without exposing internal details', () => {
    const result = getStatusPresentation(state({ protocolError: { code: 'identity_conflict', related_message_id: null, retryable: false, fatal: true, detail: 'internal detail' } }));
    expect(result.label).toBe('Action needed');
    expect(result.detail).not.toContain('internal detail');
  });
  it('does not manufacture freshness from metrics, history, configuration or liveness', () => {
    for (const input of [state(), partialState('paused'), partialState('backfilling'), state({ projection: { ...state().projection, status: 'unavailable' } }), state({ agent: { ...state().agent!, applied_config_revision: null } })]) {
      expect(getStatusPresentation(input).label).toBe('Catching up');
    }
  });
  it('says what follows when the app can’t prepare the inbox', () => {
    const system = { ...state().system!, readiness: 'unavailable' as const };
    for (const [change, label] of [
      [{ processing_mode: 'resyncing', detail: 'projection_failed' }, 'Catching up'],
      [{ detail: 'projection_damaged' }, 'Conversations couldn’t load'],
      [{}, 'Conversations unavailable'],
    ] as const) expect(getStatusPresentation(state({ system: { ...system, ...change } })).label).toBe(label);
    // At the start only the progress of the start says that the inbox can't be opened.
    const stop = startWith({ inbox: 'unavailable' });
    try { expect(getStatusPresentation(state({ system: null })).label).toBe('Conversations couldn’t load'); } finally { stop(); }
  });
  it('does not show a settled result while current same-account collection is restricted', () => {
    const catchupFreshness = { status: 'current' as const, gap_epoch: 1, check_id: null, evaluated_at: AS_OF, reason: null, uncertain_since: null, last_closed_at: AS_OF, observing_since: AS_OF };
    const browser = { capture: 'active' as const, site_access: 'granted' as const, history_permission: 'granted' as const,
      legal_review_required: false, history_error_code: null, schema: 'ofca-browser-surface/v2' as const };
    const cases = [
      [{ ...browser, capture: 'off' as const }, 'Collection off'],
      [{ ...browser, capture: 'paused' as const }, 'Paused by you'],
      [{ ...browser, legal_review_required: true }, 'Collection consent needed'],
      [{ ...browser, site_access: 'needs_approval' as const }, 'Needs attention'],
      [browser, 'Up to date'],
    ] as const;
    for (const [report, label] of cases) {
      const current = state({ catchupFreshness, agent: { ...state().agent!, browser: report } });
      expect(getStatusPresentation(current).label).toBe(label);
    }
    const other = state({ catchupFreshness, agent: { ...state().agent!, creator_account_id: 'other', browser: { ...browser, capture: 'off' } } });
    expect(getStatusPresentation(other).label).toBe('Catching up');
  });
  it('requires a matching projection, observation, lease and configuration', () => {
    const catchupFreshness = { status: 'current' as const, gap_epoch: 1, check_id: null, evaluated_at: AS_OF, reason: null, uncertain_since: null, last_closed_at: AS_OF, observing_since: AS_OF };
    const base = state({ catchupFreshness });
    base.agent!.browser = { capture: 'active', site_access: 'granted', history_permission: 'granted', legal_review_required: false, reported_at: AS_OF };
    expect(getStatusPresentation(base).label).toBe('Up to date');
    const daily = { ...catchupFreshness, proven_until: AS_OF, unreadable_chats: 0, check_id: base.agent!.connection_id };
    expect(getStatusPresentation({ ...base, catchupFreshness: daily }).label).toBe('Up to date');
    const partial = { ...daily, reason: 'chats_unreadable' as const, unreadable_chats: 1 };
    expect(getStatusPresentation({ ...base, catchupFreshness: partial })).toMatchObject({
      label: '1 chat incomplete', detail: 'Other chats are up to date. No action needed.',
    });
    expect(getStatusPresentation({ ...base, catchupFreshness: { ...partial, unreadable_chats: 2 } }).label).toBe('2 chats incomplete');
    for (const patch of [
      { projection: { ...base.projection, canonical_revision: 9 } },
      { liveFreshness: { ...base.liveFreshness, status: 'unknown' as const } },
      { liveFreshness: { ...base.liveFreshness, expires_at: AS_OF } },
      { agent: null }, { agent: { ...base.agent!, applied_config_revision: null } },
      { catchupFreshness: { ...catchupFreshness, uncertain_since: AS_OF } },
      { catchupFreshness: { ...catchupFreshness, check_id: daily.check_id } },
      { catchupFreshness: { ...daily, uncertain_since: AS_OF } },
      { catchupFreshness: { ...partial, uncertain_since: AS_OF } },
      { catchupFreshness: { ...partial, unreadable_chats: 0 } },
      { catchupFreshness: { ...partial, reason: null } },
      { catchupFreshness: { ...daily, status: 'behind' as const, reason: 'check_incomplete' as const } },
      { catchupFreshness: { ...catchupFreshness, observing_since: null } },
      { catchupFreshness: { ...catchupFreshness, last_closed_at: null } },
    ]) expect(getStatusPresentation({ ...base, ...patch }).label).toBe('Catching up');
    expect(getStatusPresentation(state({ catchupFreshness: { ...catchupFreshness, status: 'paused', reason: 'applying_settings' } })).label).toBe('Applying collection settings');
    expect(getStatusPresentation(state({ catchupFreshness, viewRevision: null })).label).toBe('');
    expect(getStatusPresentation(state({ catchupFreshness, connection: 'disconnected' })).label).toBe('');
  });
});
