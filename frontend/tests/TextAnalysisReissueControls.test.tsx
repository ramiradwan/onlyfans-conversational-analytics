import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { StrictMode, useState, type ComponentProps } from 'react';

import { TextAnalysisReissueControls } from '../src/components/TextAnalysisReissueControls';
import { SectionHeader, type SectionMenuItem, type SectionStatus } from '../src/components/ui';
import { TextAnalysisReissueApiError, type ReissueStatusView, type TextAnalysisReissueApi } from '../src/services/textAnalysisReissueApi';
import { createBridgeTransportStore } from '../src/store/transportStore';
import { useUserStore } from '../src/store/userStore';
import { theme } from '../src/theme';

const FLOW = '10000000-0000-4000-8000-000000000001';
const awaiting: ReissueStatusView = { current: { flow_id: FLOW, state: 'awaiting_authorization', navigation_available: true } };
const adopted: ReissueStatusView = { current: { flow_id: FLOW, state: 'adopted', navigation_available: false } };
function connect(transport: ReturnType<typeof createBridgeTransportStore>, account = 'account-1', suffix = '1') {
  transport.bindAccount(account);
  transport.acceptSession({ connection_id: `30000000-0000-4000-8000-00000000000${suffix}`,
    bridge_session_id: `40000000-0000-4000-8000-00000000000${suffix}`, creator_account_id: account, binding: 'scope',
    negotiated_protocol_version: '2', server_version: 'example' });
}
function fixture() {
  const transport = createBridgeTransportStore(); connect(transport);
  const api = {
    status: vi.fn<TextAnalysisReissueApi['status']>().mockResolvedValue({ current: null }),
    begin: vi.fn<TextAnalysisReissueApi['begin']>().mockResolvedValue(awaiting),
    resume: vi.fn<TextAnalysisReissueApi['resume']>().mockResolvedValue(adopted),
    openBrowser: vi.fn<TextAnalysisReissueApi['openBrowser']>().mockResolvedValue(undefined),
  } satisfies TextAnalysisReissueApi;
  const statuses: Array<SectionStatus | null> = [];
  const view = (account = 'account-1') => <ThemeProvider theme={theme}><Host creatorAccountId={account} api={api} transport={transport}
    onStatus={status => statuses.push(status)} /></ThemeProvider>;
  return { api, transport, view, statuses };
}
/** Hosts the recovery menu item on a section header, as the text analysis section does. */
function Host(props: ComponentProps<typeof TextAnalysisReissueControls>) {
  const [menu, setMenu] = useState<readonly SectionMenuItem[] | null>(null);
  return <><SectionHeader title="Text analysis" menu={menu ?? undefined} /><TextAnalysisReissueControls {...props} onMenu={setMenu} /></>;
}
/** Opens the host's menu once. The returned getter follows the recovery item while the menu stays open. */
async function openRecoveryItem() {
  fireEvent.click(await screen.findByRole('button', { name: 'Text analysis options' }));
  return () => screen.getByRole('menuitem', { name: 'Recover existing licence' });
}
const enabled = (item: HTMLElement) => item.getAttribute('aria-disabled') !== 'true';
const recoveryShown = () => document.querySelector('[data-journey-state="textanalysis.licence_recovery"]') !== null;
beforeEach(() => useUserStore.getState().actions.setUserRole('creator-ceo'));
afterEach(() => { cleanup(); useUserStore.setState({ role: null, roleResolved: false }); vi.restoreAllMocks(); });

describe('Licence recovery controls', () => {
  it('ignores the aborted first status request during strict effect remount', async () => {
    const x = fixture(); let reject!: (error: Error) => void;
    x.api.status.mockImplementationOnce(() => new Promise((_, fail) => { reject = fail; }));
    render(<StrictMode>{x.view()}</StrictMode>);
    await act(async () => reject(new Error('aborted prior request')));
    const item = await openRecoveryItem();
    await waitFor(() => expect(enabled(item())).toBe(true));
    expect(screen.queryByText('Looking for your request…')).toBeNull();
    expect(x.api.begin).not.toHaveBeenCalled();
  });

  it('offers recovery only from the menu until one is under way', async () => {
    const x = fixture(); render(x.view());
    const item = await openRecoveryItem();
    await waitFor(() => expect(enabled(item())).toBe(true));
    expect(recoveryShown()).toBe(false);
    expect(screen.queryByRole('region', { name: 'Recover text analysis access' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Refresh' })).toBeNull();
    expect(x.api.begin).not.toHaveBeenCalled();
  });

  it('keeps recovery hidden and blocked when the first status read fails', async () => {
    const x = fixture(); x.api.status.mockRejectedValueOnce(new Error('unreachable'));
    render(x.view());
    await waitFor(() => expect(x.api.status).toHaveBeenCalledOnce());
    // Let the failed read settle completely before checking what it left behind.
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    const item = await openRecoveryItem();
    expect(enabled(item())).toBe(false);
    expect(recoveryShown()).toBe(false);
    expect(screen.queryByText('Looking for your request…')).toBeNull();
    expect(x.statuses.some(status => status !== null)).toBe(false);
    fireEvent.click(item());
    expect(x.api.begin).not.toHaveBeenCalled();
  });

  it('hears of a saved request, also of a change while the connection was lost', async () => {
    const x = fixture(); render(x.view());
    const say = (text_analysis: string) => act(async () => x.transport.setSystem({ creator_account_id: 'account-1', processing_mode: 'realtime',
      readiness: 'ready', updated_at: new Date().toISOString(), detail: null, storage: { history: 'one', vault: null, text_analysis } }));
    await say('one');
    x.api.status.mockClear().mockResolvedValue(awaiting);
    for (let n = 0; n < 3; n++) await say('one');
    expect(x.api.status).not.toHaveBeenCalled();
    await say('two');
    expect(screen.getByRole('button', { name: 'Continue' })).toBeTruthy();
    await act(async () => x.transport.markDisconnected());
    x.api.status.mockResolvedValue(adopted);
    await act(async () => connect(x.transport));
    expect(screen.getByText('Access is saved on this computer.')).toBeTruthy();
    expect(x.api.status).toHaveBeenCalledTimes(2);
  });

  it.each([[404, false], [409, false], [503, true], [null, true]])('after the failure %s asks again: %s', async (status, again) => {
    vi.useFakeTimers();
    try {
      const x = fixture(); x.api.status.mockRejectedValue(new TextAnalysisReissueApiError('unknown', status));
      render(x.view());
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(x.api.status.mock.calls.length > 1).toBe(again);
    } finally { vi.useRealTimers(); }
  });

  it('recovers an existing licence through explicit browser and original-request actions', async () => {
    const x = fixture(); render(x.view());
    const begin = await openRecoveryItem();
    await waitFor(() => expect(enabled(begin())).toBe(true));
    expect(x.api.status).toHaveBeenCalledOnce();
    expect(x.api.begin).not.toHaveBeenCalled(); expect(x.api.resume).not.toHaveBeenCalled();
    fireEvent.click(begin());
    const browser = await screen.findByRole('button', { name: 'Continue' });
    expect(x.api.openBrowser).not.toHaveBeenCalled();
    fireEvent.click(browser);
    await waitFor(() => expect(x.api.openBrowser).toHaveBeenCalledExactlyOnceWith(FLOW, expect.any(AbortSignal)));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Finish recovery' }).hasAttribute('disabled')).toBe(false));
    expect(x.api.resume).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Finish recovery' }));
    await screen.findByText('Access is saved on this computer.');
    expect(x.api.resume).toHaveBeenCalledExactlyOnceWith(FLOW, expect.any(AbortSignal));
    expect(document.body.textContent).not.toContain(FLOW);
    expect(document.querySelector('[data-journey-state="textanalysis.licence_recovery"]')).toBeTruthy();
  });

  it('discovers the original request after remount without starting a replacement', async () => {
    const x = fixture(); x.api.status.mockResolvedValue(awaiting);
    const first = render(x.view());
    await screen.findByRole('button', { name: 'Continue' });
    first.unmount(); render(x.view());
    await screen.findByRole('button', { name: 'Continue' });
    expect(x.api.status).toHaveBeenCalledTimes(2);
    expect(x.api.begin).not.toHaveBeenCalled(); expect(x.api.resume).not.toHaveBeenCalled();
  });

  it('requires saved status after an unknown begin outcome', async () => {
    const x = fixture(); x.api.begin.mockRejectedValueOnce(new TextAnalysisReissueApiError('unknown'));
    render(x.view());
    const begin = await openRecoveryItem();
    await waitFor(() => expect(enabled(begin())).toBe(true));
    fireEvent.click(begin());
    await screen.findByText('Looking for your request…');
    const retry = await openRecoveryItem();
    expect(enabled(retry())).toBe(false);
    // A disabled item ignores a click.
    fireEvent.click(retry());
    expect(x.api.begin).toHaveBeenCalledOnce();
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull());
    x.api.status.mockResolvedValueOnce(awaiting);
    fireEvent(window, new Event('pageshow'));
    await screen.findByRole('button', { name: 'Continue' });
    expect(x.api.begin).toHaveBeenCalledOnce(); expect(x.api.resume).not.toHaveBeenCalled();
  });

  it('requires an explicit original-outcome check before a fresh expired request', async () => {
    const x = fixture();
    const expired: ReissueStatusView = { current: { flow_id: FLOW, state: 'expired', navigation_available: false } };
    x.api.status.mockResolvedValue(expired); x.api.resume.mockResolvedValue(expired);
    render(x.view());
    await screen.findByText('Your request ran out.');
    expect(x.api.resume).not.toHaveBeenCalled();
    expect(x.api.begin).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole('button', { name: 'Start again' }));
    await screen.findByRole('button', { name: 'Continue' });
    expect(x.api.resume).toHaveBeenCalledExactlyOnceWith(FLOW, expect.any(AbortSignal));
    expect(x.api.begin).toHaveBeenCalledOnce();
  });

  it.each(['account', 'session', 'role', 'disconnect'] as const)('discards a late response after %s changes', async change => {
    const x = fixture(); let resolve!: (value: ReissueStatusView) => void;
    x.api.begin.mockImplementationOnce(() => new Promise(done => { resolve = done; }));
    const mounted = render(x.view());
    const begin = await openRecoveryItem();
    await waitFor(() => expect(enabled(begin())).toBe(true));
    fireEvent.click(begin());
    await waitFor(() => expect(x.api.begin).toHaveBeenCalledOnce());
    act(() => {
      if (change === 'account') connect(x.transport, 'account-2', '2');
      if (change === 'session') connect(x.transport, 'account-1', '2');
      if (change === 'role') useUserStore.getState().actions.setUserRole('operator');
      if (change === 'disconnect') x.transport.markDisconnected();
    });
    if (change === 'account') mounted.rerender(x.view('account-2'));
    await act(async () => resolve(awaiting));
    expect(screen.queryByRole('button', { name: 'Continue' })).toBeNull();
    expect(x.api.openBrowser).not.toHaveBeenCalled(); expect(x.api.resume).not.toHaveBeenCalled();
  });

  it('keeps a recovery under way in place through a reconnect', async () => {
    const x = fixture(); x.api.status.mockResolvedValue(awaiting);
    render(x.view());
    const button = await screen.findByRole<HTMLButtonElement>('button', { name: 'Continue' });
    const session = x.transport.getState().session!, shown = document.body.textContent;
    act(() => x.transport.markDisconnected());
    // The section stays and says nothing about the connection. The header does.
    expect([document.body.textContent, button.isConnected, button.disabled]).toEqual([shown, true, true]);
    act(() => x.transport.acceptSession({ ...session, connection_id: 'next' }));
    await waitFor(() => expect(x.api.status).toHaveBeenCalledTimes(2));
    expect([document.body.textContent, button.isConnected, button.disabled]).toEqual([shown, true, false]);
    expect(x.api.begin).not.toHaveBeenCalled();
  });

  it.each(['account', 'role'] as const)('forgets a shown recovery when the %s changes, also on the way back', async change => {
    const x = fixture(); x.api.status.mockResolvedValueOnce(awaiting).mockResolvedValue({ current: null });
    const mounted = render(x.view());
    await screen.findByRole('button', { name: 'Continue' });
    if (change === 'account') {
      act(() => connect(x.transport, 'account-2', '2'));
      mounted.rerender(x.view('account-2'));
      const item = await openRecoveryItem();
      await waitFor(() => expect(enabled(item())).toBe(true));
      fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' });
      await waitFor(() => expect(screen.queryByRole('menu')).toBeNull());
    } else act(() => useUserStore.getState().actions.setUserRole('operator'));
    expect(recoveryShown()).toBe(false);
    // Returning starts from that account's own status, which has no recovery under way.
    if (change === 'account') {
      act(() => connect(x.transport, 'account-1', '3'));
      mounted.rerender(x.view('account-1'));
    } else act(() => useUserStore.getState().actions.setUserRole('creator-ceo'));
    const item = await openRecoveryItem();
    await waitFor(() => expect(enabled(item())).toBe(true));
    expect(recoveryShown()).toBe(false);
    expect(x.api.begin).not.toHaveBeenCalled();
  });
});

it('follows a local recovery receipt on return without hosted recovery', async () => {
  const x = fixture();
  x.api.status.mockResolvedValueOnce(awaiting).mockResolvedValue(adopted);
  render(x.view());
  await screen.findByRole('button', { name: 'Continue' });
  const actions = () => document.querySelectorAll('[data-journey-state="textanalysis.licence_recovery"] button');
  expect(actions()).toHaveLength(1);
  fireEvent(window, new Event('pageshow'));
  expect(await screen.findByText('Access is saved on this computer.')).toBeTruthy();
  expect(actions()).toHaveLength(0);
  expect(x.api.resume).not.toHaveBeenCalled();
  expect(x.api.openBrowser).not.toHaveBeenCalled();
});

it('keeps the original outcome if a late recovery completes before starting again', async () => {
  const x = fixture();
  x.api.status.mockResolvedValue({ current: { flow_id: FLOW, state: 'expired', navigation_available: false } });
  render(x.view());
  fireEvent.click(await screen.findByRole('button', { name: 'Start again' }));
  await screen.findByText('Access is saved on this computer.');
  expect(x.api.resume).toHaveBeenCalledOnce();
  expect(x.api.begin).not.toHaveBeenCalled();
});

it('keeps an open request on a failed status read without command feedback', async () => {
  const x = fixture();
  x.api.status.mockResolvedValueOnce(awaiting).mockRejectedValue(new Error('offline'));
  render(x.view());
  await screen.findByRole('button', { name: 'Continue' });
  fireEvent.focus(window);
  expect(await screen.findByRole('button', { name: /Analysis settings couldn’t load/ })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Continue' }).hasAttribute('disabled')).toBe(true);
  expect(x.api.resume).not.toHaveBeenCalled();
});
