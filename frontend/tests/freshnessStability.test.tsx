import { startWith } from './programFixture';
import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render } from '@testing-library/react';
import { useSyncExternalStore } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { usePageStatus } from '../src/hooks/usePageStatus';
import { AppAppBar } from '../src/layouts/AppAppBar';
import { bridgeTransportStore as store } from '../src/store/transportStore';
import snapshot from '../../shared/fixtures/protocol/v2/state.snapshot.json';
import agent from '../../shared/fixtures/protocol/v2/agent.state.json';
import { FreshnessStatus } from '../src/components/ui/FreshnessStatus';
import { LoadingFrame } from '../src/components/ui/ReservedRegion';
import type { CatchupFreshness } from '../src/protocol';
import { theme } from '../src/theme';
import { connectionGrace, createConnectionGrace } from '../src/utils/connectionGrace';
import { formatSlotDateTime, presentFreshness } from '../src/utils/freshnessPresentation';
import { catchingUp } from '../src/utils/statusCopy';

const now = new Date('2026-10-02T12:00:00Z');
const fresh = (status: CatchupFreshness['status'], reason: CatchupFreshness['reason'] = null): CatchupFreshness => ({
  status, reason, gap_epoch: 1, uncertain_since: '2026-09-28T11:05:00Z', check_id: null,
  last_closed_at: null, observing_since: null, evaluated_at: now.toISOString(),
});
const present = (freshness: CatchupFreshness | null) => presentFreshness({ freshness, bridge: 'connected', snapshotUsable: true, now, timeZone: 'Europe/Helsinki' });
afterEach(() => { cleanup(); connectionGrace.dispose(); vi.useRealTimers(); });

describe('freshness evidence', () => {
  it('distinguishes disabled history from a terms review or work in progress', () => {
    const off = fresh('paused', 'history_off');
    expect(present(off).label).toBe('Message history is off');
    expect(present(off).action).toBeUndefined();
    expect(present(fresh('paused', 'consent_needed')).action?.destination).toBe('setup');
    expect(catchingUp({ messagesVerified: false, catchupFreshness: off })).toBe(false);
    expect(catchingUp({ messagesVerified: false, catchupFreshness: fresh('checking', 'catch_up') })).toBe(true);
  });
  it('shows at most three detail facts', () => {
    const value = { ...fresh('behind', 'awaiting_check'), last_closed_at: now.toISOString(), observing_since: now.toISOString() };
    const view = render(<ThemeProvider theme={theme}><FreshnessStatus freshness={value} bridge="connected" messages="Behind" snapshotUsable now={now} timeZone="UTC" /></ThemeProvider>);
    fireEvent.click(view.getByRole('button'));
    expect(view.getByRole('dialog').querySelectorAll('dt')).toHaveLength(3);
  });
  it('says what the app does about a lost connection, and marks it only when it lasts', () => {
    const lost = (interrupted: boolean) => presentFreshness({ freshness: fresh('current'), bridge: 'reconnecting', interrupted, snapshotUsable: true, now, timeZone: 'UTC' });
    expect([lost(false).label, lost(true).label]).toEqual(['', '']);
    // The app is connected, so it can't bring back what is missing.
    expect(presentFreshness({ freshness: fresh('current'), bridge: 'connected', interrupted: true, snapshotUsable: true, now, timeZone: 'UTC' })).toMatchObject({ label: 'Extension not connected', tone: 'attention' });
  });
  it.each([
    ['restart', 'Conversations couldn’t load', 'Quit the app from its icon next to the clock, then open it again.'],
    ['none', 'Conversations unavailable', 'Conversations aren’t available for this account.'],
  ] as const)('says that the app can’t prepare the inbox instead of that it catches up (%s)', (preparation, label, sentence) => {
    const input = { freshness: fresh('current'), bridge: 'connected', preparation, snapshotUsable: false, now, timeZone: 'UTC' } as const;
    expect(presentFreshness(input)).toEqual({ label, title: preparation === 'none' ? sentence : label + '.', sentence: preparation === 'none' ? '' : sentence, icon: preparation === 'none' ? 'none' : 'dot', tone: preparation === 'none' ? 'unknown' : 'attention' });
    expect(presentFreshness({ ...input, bridge: 'reconnecting' }).label).toBe('');
    expect(presentFreshness({ ...input, interrupted: true }).label).toBe('Extension not connected');
  });
  it('never reuses a previous closure during a check', () => {
    expect(present(fresh('checking', 'canary')).label).toBe('Checking messages');
    expect(present({ ...fresh('checking', 'canary'), last_closed_at: now.toISOString() }).label).toBe('Checking messages');
    expect(present(fresh('checking', 'catch_up')).label).toBe('Checking messages');
    expect(present(fresh('current')).label).toBe('Catching up');
    expect(present(null).label).toBe('Catching up');
  });
  it('never invents a boundary or echoes an unknown reason', () => {
    expect(present({ ...fresh('behind', 'awaiting_check'), uncertain_since: null }).label).toBe('Catching up');
    expect(present({ ...fresh('paused'), reason: 'x'.repeat(4096) } as CatchupFreshness).label).toBe('Paused · needs attention');
  });
  it('downgrades a current claim when the bridge or snapshot is unusable', () => {
    for (const bridge of ['idle', 'connecting', 'handshaking', 'disconnected', 'reconnecting', 'error'] as const) {
      expect(presentFreshness({ freshness: fresh('current'), bridge, snapshotUsable: true, now, timeZone: 'UTC' }).label).not.toBe('Up to date');
    }
    expect(presentFreshness({ freshness: fresh('current'), bridge: 'connected', snapshotUsable: false, now, timeZone: 'UTC' }).label).not.toBe('Up to date');
  });
  it('formats the viewer zone and the local year without a fixed offset', () => {
    expect(formatSlotDateTime('2026-09-28T11:05:00Z', now, 'Europe/Helsinki')).toBe('28.09 14.05');
    expect(formatSlotDateTime('2026-01-01T00:30:00Z', now, 'America/New_York')).toBe('31.12.2025 19.30');
    expect(formatSlotDateTime('2026-01-01T00:30:00Z', now, 'Europe/Helsinki')).toBe('01.01 02.30');
  });
  it('keeps checking visible for 800 ms but never delays a loss of observation', () => {
    vi.useFakeTimers();
    const component = (value: CatchupFreshness) => <ThemeProvider theme={theme}><FreshnessStatus freshness={value} bridge="connected" snapshotUsable now={now} timeZone="UTC" /></ThemeProvider>;
    const view = render(component(fresh('checking', 'catch_up')));
    view.rerender(component({ ...fresh('current'), observing_since: now.toISOString(), last_closed_at: now.toISOString(), uncertain_since: null }));
    expect(view.getByRole('button').textContent).toContain('Checking messages');
    act(() => vi.advanceTimersByTime(800));
    expect(view.getByRole('button').textContent).toContain('Up to date');
    view.rerender(component(fresh('checking', 'canary')));
    view.rerender(component(fresh('paused', 'extension_offline')));
    expect(view.getByRole('button').textContent).toContain('Extension not connected');
  });
});

describe('loading label timing', () => {
  it('reserves skeletons immediately and shows a label only at 400 ms', () => {
    vi.useFakeTimers();
    const view = render(<ThemeProvider theme={theme}><LoadingFrame label="Loading dashboard…" /></ThemeProvider>);
    expect(view.container.querySelector('[data-visual="settings-loading"]')?.getAttribute('aria-busy')).toBe('true');
    expect(view.queryByText('Loading dashboard…')).toBeNull();
    act(() => vi.advanceTimersByTime(399));
    expect(view.queryByText('Loading dashboard…')).toBeNull();
    act(() => vi.advanceTimersByTime(1));
    expect(view.getByText('Loading dashboard…')).toBeTruthy();
  });
});

describe('shared interruption grace', () => {
  it('shows one interruption across route remount and repeated lost connections', () => {
    vi.useFakeTimers();
    const draw = () => render(<ThemeProvider theme={theme}><AppAppBar onDrawerToggle={() => {}} /></ThemeProvider>);
    // The header has one place for a wide window and one for a narrow one.
    const status = (view: ReturnType<typeof draw>) => view.getAllByRole('button', { name: /^Status: / })[0]!;
    const recover = () => {
      store.setConnection('connected');
      store.applySnapshot(snapshot.payload as Parameters<typeof store.applySnapshot>[0]);
      store.setAgent(agent.payload as Parameters<typeof store.setAgent>[0]);
    };
    store.bindAccount(snapshot.payload.creator_account_id);
    recover();
    try {
      const first = draw();
      act(() => { store.markDisconnected(true); vi.advanceTimersByTime(2000); });
      expect(status(first).dataset.tone).not.toBe('attention');
      first.unmount();
      const second = draw();
      act(() => { store.setConnection('handshaking'); vi.advanceTimersByTime(999); });
      expect(second.queryByRole('button', { name: /^Status: / })).toBeNull();
      act(() => vi.advanceTimersByTime(1));
    expect(status(second).dataset.tone).toBe('unknown');
    expect(status(second).textContent).toMatch(/^(Updated |Some things couldn’t load)/);
      act(() => store.setConnection('connected'));
      expect(status(second).textContent).not.toBe('');
      expect(store.getState().readModelState).toBe('degraded');
      act(recover);
      expect(status(second).dataset.tone).not.toBe('attention');
    } finally { act(() => store.reset()); }
  });

  it.each(['agent', 'check'])('puts a lost extension before the status of the open page when only the %s says so', (told) => {
    vi.useFakeTimers();
    const Page = () => { usePageStatus({ label: 'Disk full · free some space', sentence: 'Messages can’t be counted.', waiting: false }); return null; };
    store.bindAccount(snapshot.payload.creator_account_id);
    store.setConnection('connected');
    store.applySnapshot(snapshot.payload as Parameters<typeof store.applySnapshot>[0]);
    const tell = (away: boolean) => act(() => {
      if (told === 'agent') store.setAgent({ ...agent.payload, status: away ? 'disconnected' : 'connected' } as Parameters<typeof store.setAgent>[0]);
      else store.applySnapshot({ ...snapshot.payload, view_revision: store.getState().viewRevision! + 1,
        catchup_freshness: away ? fresh('paused', 'extension_offline') : fresh('current') } as Parameters<typeof store.applySnapshot>[0]);
    });
    if (told === 'check') store.setAgent(agent.payload as Parameters<typeof store.setAgent>[0]);
    try {
      tell(false);
      const view = render(<ThemeProvider theme={theme}><AppAppBar onDrawerToggle={() => {}} /><Page /></ThemeProvider>);
      const status = () => view.getAllByRole('button', { name: /^Status: / })[0]!;
      const said = () => { act(() => vi.advanceTimersByTime(800)); return status().textContent; };
      expect(said()).toBe('Disk full · free some space');
      tell(true);
      expect(said()).toBe('Disk full · free some space');
      act(() => vi.advanceTimersByTime(3000));
      expect([store.getState().connection, said()]).toEqual(['connected', 'Extension not connected']);
      tell(false);
      expect(said()).toBe('Disk full · free some space');
    } finally { act(() => store.reset()); }
  });

  it('starts at the first loss, lasts 3 s, and recovers immediately', () => {
    vi.useFakeTimers();
    const grace = createConnectionGrace();
    grace.observe(true, true);
    grace.observe(false, true);
    expect(grace.getSnapshot()).toBe('grace');
    act(() => vi.advanceTimersByTime(2999));
    expect(grace.getSnapshot()).toBe('grace');
    act(() => vi.advanceTimersByTime(1));
    expect(grace.getSnapshot()).toBe('interrupted');
    grace.observe(true, true);
    expect(grace.getSnapshot()).toBe('connected');
    grace.dispose();
  });
  it('shares one deadline across views, focus events and remounts', () => {
    vi.useFakeTimers();
    const grace = createConnectionGrace();
    function View() { return <span>{useSyncExternalStore(grace.subscribe, grace.getSnapshot)}</span>; }
    grace.observe(true, true);
    grace.observe(false, true);
    const first = render(<View />);
    act(() => vi.advanceTimersByTime(2000));
    first.unmount();
    const second = render(<><View /><View /></>);
    act(() => { window.dispatchEvent(new Event('focus')); grace.observe(false, true); vi.advanceTimersByTime(1000); });
    expect(second.getAllByText('interrupted')).toHaveLength(2);
    grace.dispose();
  });
});

it('keeps the popover action pending and shows unavailable when the inbox cannot open', async () => {
  vi.useFakeTimers();
  const meta = document.createElement('meta');
  meta.name = 'csrf-token';
  meta.content = 'synthetic';
  document.head.append(meta);
  const request = vi.fn(async (_path: string) => Response.json({ detail: 'starting' }, { status: 503 }));
  vi.stubGlobal('fetch', request);
  const stop = startWith();
  try {
    const value = fresh('current');
    const view = render(<ThemeProvider theme={theme}>
      <FreshnessStatus freshness={value} bridge="connected" snapshotUsable override={{ ...present(value),
        action: { destination: 'creator', label: 'Open fixture' } }} />
    </ThemeProvider>);
    fireEvent.click(view.getByRole('button', { name: /Show details/ }));
    const button = view.getByRole('button', { name: 'Open fixture' });
    fireEvent.click(button);
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(button).toHaveProperty('disabled', true);
    act(() => { stop.push({ inbox: 'unavailable' }); });
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(view.getByText(/Your inbox couldn’t load/)).toBeTruthy();
    expect(view.queryByRole('alert')).toBeNull();
    expect(request.mock.calls.filter(([url]) => url.endsWith('/open'))).toHaveLength(1);
  } finally { stop(); meta.remove(); vi.unstubAllGlobals(); }
});
