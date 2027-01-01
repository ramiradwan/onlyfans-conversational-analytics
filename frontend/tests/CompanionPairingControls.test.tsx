import { startWith } from './programFixture';
import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { CompanionPairingControls } from '../src/components/CompanionPairingControls';
import type { BrowserControlApi } from '../src/services/browserControlApi';
import { createCompanionPairingApi, type CompanionPairingApi, type CompanionPairingStatus } from '../src/services/companionPairingApi';
import type { DesktopOnboardingApi } from '../src/services/desktopOnboarding';
import { desktopFixture } from './desktopOnboardingFixture';
import { bridgeTransportStore } from '../src/store/transportStore';
import { useUserStore } from '../src/store/userStore';
import { theme } from '../src/theme';

const now = new Date('2026-09-12T12:00:00Z');
const open: CompanionPairingStatus = {
  pairing_id: 'A'.repeat(43), creator_account_id: 'creator-1', generation: 1, version: 0,
  state: 'open', expires_at: '2026-09-12T12:05:00Z', comparison_code: null,
  agent_identity_thumbprint: null,
};
const awaiting: CompanionPairingStatus = {
  ...open, state: 'awaiting_confirmation', version: 3,
  comparison_code: '012345', agent_identity_thumbprint: 'B'.repeat(43),
};

function makeApi(overrides: Partial<CompanionPairingApi> = {}): CompanionPairingApi {
  return {
    pins: vi.fn(async () => []),
    revoke: vi.fn(async () => ({ ...awaiting, state: 'revoked' })),
    open: vi.fn(async () => open),
    get: vi.fn(async () => awaiting),
    change: vi.fn(async (_id, action) => ({
      ...awaiting, state: action === 'confirm' ? 'admitted' : action === 'decline' ? 'declined' : 'cancelled',
      version: 4,
    })),
    confirmVerified: vi.fn(async () => ({ ...awaiting, state: 'admitted' as const, version: 4 })),
    ...overrides,
  };
}

let revision = 0;
// Brain's change notice over the Bridge WebSocket.
async function brainNotice() {
  revision += 1;
  await act(async () => bridgeTransportStore.setCompanion({
    creator_account_id: 'creator-1', revision, changed_at: now.toISOString(),
  }));
}

function mount(api: CompanionPairingApi, onboarding: DesktopOnboardingApi = desktopFixture(false).api, browserApi?: BrowserControlApi) {
  return render(<ThemeProvider theme={theme}><CompanionPairingControls api={api} onboarding={onboarding} browserApi={browserApi} /></ThemeProvider>);
}

async function click(name: string) {
  if (name === 'Pair manually in another browser profile') {
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Connection options' })));
    name = 'Compare connection codes';
  }
  await act(async () => fireEvent.click(screen.getByRole('button', { name })));
  if (name === 'Compare connection codes') await act(async () => { await vi.advanceTimersByTimeAsync(250); });
}

beforeEach(() => {
  bridgeTransportStore.reset();
  vi.useFakeTimers();
  vi.setSystemTime(now);
  useUserStore.getState().actions.setUserRole('operator');
  bridgeTransportStore.bindAccount('creator-1');
});
afterEach(() => {
  cleanup();
  useUserStore.getState().actions.setUserRole(null);
  vi.useRealTimers();
});

describe('companion pairing controls', () => {
  it('drains a newer revision after a held attempt and pin read without showing the late answer', async () => {
    let release!: () => void;
    const held = new Promise<void>(resolve => { release = resolve; });
    const pin = { ...awaiting, version: 4, state: 'admitted' as const, comparison_code: null };
    const get = vi.fn().mockImplementationOnce(async () => { await held; return awaiting; }).mockResolvedValue(pin);
    const pins = vi.fn().mockResolvedValueOnce([]).mockImplementationOnce(async () => { await held; return []; }).mockResolvedValue([pin]);
    const api = makeApi({ get, pins });
    mount(api);
    await click('Pair manually in another browser profile');
    await brainNotice();
    expect(get).toHaveBeenCalledTimes(1);
    const before = pins.mock.calls.length;
    await brainNotice();
    await brainNotice();
    expect(get).toHaveBeenCalledTimes(1);
    expect(pins).toHaveBeenCalledTimes(before);
    await act(async () => release());
    expect(get).toHaveBeenCalledTimes(2);
    expect(pins).toHaveBeenCalledTimes(before + 1);
    expect(screen.queryByLabelText('Connection comparison code')).toBeNull();
    await act(async () => vi.advanceTimersByTimeAsync(250));
    expect(screen.getByRole('button', { name: 'Browser extension options' })).toBeTruthy();
    expect(api.change).not.toHaveBeenCalled();
    pins.mockResolvedValue([]);
    await brainNotice();
    expect(screen.queryByText(/Connection approved/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Connection options' })).toBeTruthy();
  });

  it('rereads both pairing resources on resync even when the head has not advanced', async () => {
    const api = makeApi();
    mount(api);
    await click('Pair manually in another browser profile');
    await act(async () => bridgeTransportStore.acceptSession({ creator_account_id: 'creator-1',
      bridge_session_id: 'first', connection_id: 'first', negotiated_protocol_version: '2', server_version: 'test', binding: 'boot.scope' }));
    await brainNotice();
    const reads = vi.mocked(api.pins).mock.calls.length;
    await act(async () => bridgeTransportStore.beginResync());
    await act(async () => bridgeTransportStore.setCompanion({
      creator_account_id: 'creator-1', revision, changed_at: now.toISOString(),
    }));
    expect(api.get).toHaveBeenCalledTimes(2);
    expect(api.pins).toHaveBeenCalledTimes(reads + 1);
    expect(api.change).not.toHaveBeenCalled();
  });

  it('drains a notice delivered during open without repeating the command', async () => {
    let resolve!: (value: CompanionPairingStatus) => void;
    const api = makeApi({ open: vi.fn(() => new Promise<CompanionPairingStatus>(done => { resolve = done; })) });
    mount(api);
    await click('Pair manually in another browser profile');
    await brainNotice();
    expect(api.get).not.toHaveBeenCalled();
    await act(async () => resolve(open));
    expect(api.get).toHaveBeenCalledTimes(1);
    expect(api.open).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText('Connection comparison code')).toBeTruthy();
  });

  it('compares checkpoints to applied reads and revalidates equal revisions on a new binding', async () => {
    const api = makeApi();
    mount(api);
    await click('Pair manually in another browser profile');
    await brainNotice();
    const checkpoint = async (version: number) => act(async () => bridgeTransportStore.setCompanion({
      creator_account_id: 'creator-1', revision: version, changed_at: new Date().toISOString(),
    }));
    const reads = vi.mocked(api.pins).mock.calls.length;
    await act(async () => vi.advanceTimersByTimeAsync(5000));
    await checkpoint(revision);
    expect(api.get).toHaveBeenCalledTimes(1);
    expect(api.pins).toHaveBeenCalledTimes(reads);
    await checkpoint(revision + 1);
    expect(api.get).toHaveBeenCalledTimes(2);
    expect(api.pins).toHaveBeenCalledTimes(reads + 1);
    await act(async () => bridgeTransportStore.acceptSession({ creator_account_id: 'creator-1',
      bridge_session_id: 'second', connection_id: 'second', negotiated_protocol_version: '2', server_version: 'test' }));
    await checkpoint(revision + 1);
    expect(api.get).toHaveBeenCalledTimes(3);
    expect(api.pins).toHaveBeenCalledTimes(reads + 2);
    expect(api.open).toHaveBeenCalledTimes(1);
  });

  it('keeps the current pairing helper notice in Settings until the operation leaves', async () => {
    const source = desktopFixture(false);
    const pairing = { operation_id: '22222222-2222-4222-8222-222222222222', action: 'browser.pair', state: 'waiting', reason: 'none' };
    const notice = { task_id: '33333333-3333-4333-8333-333333333333', admission_generation: '44444444-4444-4444-8444-444444444444',
      operation_id: pairing.operation_id, reason: 'profile_mismatch' };
    const initial = source.api.getState().snapshot!;
    const snapshot = { ...initial, next_task: 'complete', pending_operations: [pairing],
      analysis_readiness: { availability: 'unauthorized' as const, creator_account_id: null, value: null } };
    source.publish({ snapshot, browserNotices: [notice] });
    mount(makeApi(), source.api);
    await act(async () => {});
    expect(screen.getByRole('button', { name: 'Continue connecting' })).toBeTruthy();
    await click('Browser alert');
    expect(screen.getByText('Switch to the browser profile that has the extension.')).toBeTruthy();
    await act(async () => source.publish({ snapshot: { ...snapshot, pending_operations: [] } }));
    expect(screen.queryByRole('button', { name: 'Browser alert' })).toBeNull();
    expect(source.api.begin).not.toHaveBeenCalled();
  });

  it('shows catch-up only while connected and keeps the linked extension controls on a drop', async () => {
    const session = { creator_account_id: 'creator-1', binding: 'scope', connection_id: 'first', bridge_session_id: 'page',
      negotiated_protocol_version: '2' as const, server_version: 'test' };
    bridgeTransportStore.acceptSession(session);
    bridgeTransportStore.setAgent({ creator_account_id: 'creator-1', status: 'connected', agent_installation_id: null, connection_id: null,
      required_config_revision: 'r1', applied_config_revision: 'r1', required_history_settings_revision: 1,
      applied_history_settings_revision: 1, last_heartbeat_at: null, degraded_reason: null, browser: { capture: 'active', site_access: 'granted',
        history_permission: 'granted', legal_review_required: false, reported_at: now.toISOString() } });
    mount(makeApi({ pins: vi.fn(async () => [{ ...awaiting, state: 'admitted', version: 4, comparison_code: null }]) }));
    await act(async () => {});
    expect(screen.getByText('Catching up', { exact: true })).toBeTruthy();
    const options = screen.getByRole('button', { name: 'Browser extension options' });
    await act(async () => bridgeTransportStore.markDisconnected());
    expect(screen.queryByText('Catching up', { exact: true })).toBeNull();
    expect(options.isConnected).toBe(true);
    await act(async () => bridgeTransportStore.acceptSession({ ...session, connection_id: 'second' }));
    expect(screen.getByText('Catching up', { exact: true })).toBeTruthy();
    expect(options.isConnected).toBe(true);
  });
  it('restores connected extensions and disconnects only the displayed account connection', async () => {
    const pin = { ...awaiting, state: 'admitted' as const, version: 4, comparison_code: null };
    const api = makeApi({ pins: vi.fn(async () => [pin]) });
    mount(api);
    await act(async () => {});
    // Disconnecting is rare, so it sits in the section menu and still asks first.
    await click('Browser extension options');
    await act(async () => fireEvent.click(screen.getByRole('menuitem', { name: 'Disconnect browser extension' })));
    expect(api.revoke).not.toHaveBeenCalled();
    await act(async () => fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Disconnect' })));
    expect(api.revoke).toHaveBeenCalledWith(pin.pairing_id, 4, expect.any(AbortSignal));
    expect(screen.queryByRole('button', { name: 'Browser extension options' })).toBeNull();
  });

  it('names each linked extension in the menu when several are linked', async () => {
    const pins = [
      { ...awaiting, state: 'admitted' as const, version: 4, comparison_code: null },
      { ...awaiting, pairing_id: 'C'.repeat(43), state: 'admitted' as const, version: 2, comparison_code: null },
    ];
    const api = makeApi({ pins: vi.fn(async () => pins) });
    mount(api);
    await act(async () => {});
    await click('Browser extension options');
    expect(screen.getAllByRole('menuitem').map((item) => item.textContent))
      .toEqual(['Disconnect linked extension 1', 'Disconnect linked extension 2']);
    await act(async () => fireEvent.click(screen.getByRole('menuitem', { name: 'Disconnect linked extension 2' })));
    await act(async () => fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Disconnect' })));
    expect(api.revoke).toHaveBeenCalledWith(pins[1].pairing_id, 2, expect.any(AbortSignal));
  });

  it('shows the linked browser state pushed through Brain, with controls only for the creator', async () => {
    const pin = { ...awaiting, state: 'admitted' as const, version: 4, comparison_code: null };
    const api = makeApi({ pins: vi.fn(async () => [pin]) });
    bridgeTransportStore.setConnection('connected');
    await act(async () => bridgeTransportStore.setAgent({
      creator_account_id: 'creator-1', status: 'connected', agent_installation_id: null, connection_id: null,
      required_config_revision: 'r1', applied_config_revision: 'r1', required_history_settings_revision: 1,
      applied_history_settings_revision: 1, last_heartbeat_at: null, degraded_reason: null,
      browser: { capture: 'paused', site_access: 'granted', history_permission: 'granted', legal_review_required: false, reported_at: now.toISOString() },
    }));
    mount(api);
    await act(async () => {});
    expect(screen.getByText('Paused.')).toBeTruthy();
    expect(screen.getByText('Paused', { exact: true })).toBeTruthy();
    const collect = () => screen.getByRole<HTMLInputElement>('switch', { name: 'Collect new messages' });
    expect(collect().checked).toBe(false);
    expect(collect()).toHaveProperty('disabled', true);
    await act(async () => useUserStore.getState().actions.setUserRole('creator-ceo'));
    expect(collect()).toHaveProperty('disabled', false);
    expect(screen.queryByText(/managed in the extension/)).toBeNull();
  });

  it('refuses a connection list from another account', async () => {
    const api = makeApi({ pins: vi.fn(async () => [{ ...awaiting, state: 'admitted', creator_account_id: 'other' }]) });
    mount(api);
    await act(async () => {});
    expect(screen.queryByRole('button', { name: 'Browser extension options' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Browser alert' })).toBeNull();
    expect(screen.getByRole('button', { name: /The app ran into an error. Show details/ }).getAttribute('data-phase')).toBe('closed');
    expect(document.querySelector('[data-read=resting]')).toBeTruthy();
    expect(screen.queryByText('Connect the extension to this app')).toBeNull();
  });

  it('keeps a failed list read separate from feedback on a browser action', async () => {
    useUserStore.getState().actions.setUserRole('creator-ceo');
    bridgeTransportStore.setConnection('connected');
    bridgeTransportStore.setAgent({ creator_account_id: 'creator-1', status: 'connected', agent_installation_id: null, connection_id: null,
      required_config_revision: 'r1', applied_config_revision: 'r1', required_history_settings_revision: 1,
      applied_history_settings_revision: 1, last_heartbeat_at: null, degraded_reason: null,
      browser: { capture: 'active', site_access: 'granted', history_permission: 'granted', legal_review_required: false, reported_at: now.toISOString() } });
    const pin = { ...awaiting, state: 'admitted' as const, version: 4, comparison_code: null };
    let finish!: (value: CompanionPairingStatus[]) => void;
    const pins = vi.fn().mockResolvedValueOnce([pin]).mockRejectedValueOnce(new Error('private response'))
      .mockImplementationOnce(() => new Promise<CompanionPairingStatus[]>((resolve) => { finish = resolve; }));
    const api = makeApi({ pins });
    const browserApi: BrowserControlApi = { setCapture: vi.fn(async () => 'unreachable'), open: vi.fn() };
    mount(api, desktopFixture(false).api, browserApi);
    await act(async () => {});
    expect(document.querySelectorAll('[data-reserved-region="browser-feedback"]')).toHaveLength(1);
    expect(document.querySelector('[data-reserved-region="pairing-result"], [data-reserved-region="pairing-links-feedback"]')).toBeNull();
    await act(async () => fireEvent.click(screen.getByRole('switch', { name: 'Collect new messages' })));
    await brainNotice();
    expect(screen.getByRole('button', { name: /The app ran into an error. Show details/ })).toBeTruthy();
    await click('Browser alert');
    const feedback = screen.getByRole('alert');
    expect(feedback.textContent).toContain('The browser extension is not connected right now.');
    expect(feedback.textContent).not.toContain('Checking connected extensions…');
    expect(feedback.textContent).not.toContain('private response');
    expect(screen.queryByRole('button', { name: 'Retry checking connected extensions' })).toBeNull();
    await brainNotice();
    expect(pins).toHaveBeenCalledTimes(3);
    expect(api.open).not.toHaveBeenCalled();
    expect(api.change).not.toHaveBeenCalled();
    expect(browserApi.setCapture).toHaveBeenCalledTimes(1);
    await act(async () => finish([pin]));
    expect(document.querySelector('[data-phase=closed]')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Retry checking connected extensions' })).toBeNull();
    expect(screen.getByRole('alert').textContent).toBe('The browser extension is not connected right now.');
  });

  it('requires explicit code comparison before versioned confirmation without exposing the identity thumbprint', async () => {
    const api = makeApi();
    const desktop = desktopFixture(false);
    desktop.publish({ snapshot: { ...desktop.api.getState().snapshot!,
      creator_label: { creator_id: 'creator-1', display_name: 'Creator label', username: null } } });
    mount(api, desktop.api);
    await click('Pair manually in another browser profile');
    expect(api.open).toHaveBeenCalledWith('creator-1', expect.any(AbortSignal));
    expect(screen.queryByLabelText('Connection comparison code')).toBeNull();
    expect(screen.getByText('Time left: 5:00.')).toBeTruthy();
    expect(screen.getByText('Waiting for the extension…')).toBeTruthy();
    expect(screen.getByText(/Open Connection details in your extension settings/)).toBeTruthy();
    await act(async () => vi.advanceTimersByTimeAsync(1000));
    expect(api.get).not.toHaveBeenCalled();
    await brainNotice();
    expect(screen.getByLabelText('Connection comparison code').textContent).toBe('012 345');
    await act(async () => desktop.publish({ snapshot: { ...desktop.api.getState().snapshot!,
      creator_label: { creator_id: 'another-creator', display_name: 'Other label', username: null } } }));
    expect(screen.getByText('Creator account: Creator label')).toBeTruthy();
    expect(screen.queryByText(/Other label/)).toBeNull();
    expect(screen.getByText(/Code expires in 4:59/)).toBeTruthy();
    expect(screen.queryByText(awaiting.agent_identity_thumbprint!)).toBeNull();
    expect(screen.queryByText(/Extension identity:/)).toBeNull();
    expect((screen.getByRole('button', { name: 'Confirm connection' }) as HTMLButtonElement).disabled).toBe(true);
    await click('Confirm connection');
    expect(api.change).not.toHaveBeenCalled();
    expect(screen.getByRole('heading', { name: 'Confirm the connection' })).toBeTruthy();
    fireEvent.click(screen.getByRole('checkbox'));
    vi.mocked(api.pins).mockResolvedValue([{ ...awaiting, state: 'admitted', comparison_code: null, version: 4 }]);
    await click('Confirm connection');
    await brainNotice();
    expect(api.change).toHaveBeenCalledWith(open.pairing_id, 'confirm', 3, expect.any(AbortSignal));
    expect(screen.getByText(/Connection approved. Waiting for the extension./)).toBeTruthy();
    await act(async () => vi.advanceTimersByTimeAsync(300_000));
    await brainNotice();
    expect(api.get).toHaveBeenCalledTimes(1);
    expect(screen.queryByLabelText('Connection comparison code')).toBeNull();
  });

  it('does not restart the original countdown when the comparison becomes available', async () => {
    const api = makeApi({
      open: vi.fn(async () => ({ ...open, expires_at: '2026-09-12T12:00:02Z' })),
      get: vi.fn().mockResolvedValueOnce(awaiting).mockResolvedValue({ ...awaiting, state: 'expired', version: 4 }),
    });
    mount(api);
    await click('Pair manually in another browser profile');
    expect(screen.getByText('Time left: 0:02.')).toBeTruthy();
    await brainNotice();
    expect(screen.getByLabelText('Connection comparison code').textContent).toBe('012 345');
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(api.get).toHaveBeenCalledTimes(2);
    expect(screen.getByText('Time ran out before the connection finished.')).toBeTruthy();
    await act(async () => vi.advanceTimersByTimeAsync(250));
    expect(screen.getByRole('button', { name: 'Connect again' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Confirm connection' })).toBeNull();
    expect(api.change).not.toHaveBeenCalled();
    await click('Connect again');
    expect(screen.getByRole('button', { name: 'Compare connection codes' })).toHaveProperty('disabled', false);
  });

  it('declines mismatched codes without requiring acceptance', async () => {
    const api = makeApi({ open: vi.fn(async () => awaiting) });
    mount(api);
    await click('Pair manually in another browser profile');
    await click('Codes don’t match');
    expect(api.change).toHaveBeenCalledWith(open.pairing_id, 'decline', 3, expect.any(AbortSignal));
    expect(screen.getByText(/Connection declined/)).toBeTruthy();
  });

  it('preserves comparison acceptance across unchanged notices and resets it when the code changes', async () => {
    const get = vi.fn()
      .mockResolvedValueOnce({ ...awaiting })
      .mockResolvedValueOnce({ ...awaiting, comparison_code: '987654' });
    const api = makeApi({ open: vi.fn(async () => awaiting), get });
    mount(api);
    await click('Pair manually in another browser profile');
    fireEvent.click(screen.getByRole('checkbox'));
    await brainNotice();
    expect((screen.getByRole('checkbox') as HTMLInputElement).checked).toBe(true);
    expect((screen.getByRole('button', { name: 'Confirm connection' }) as HTMLButtonElement).disabled).toBe(false);
    await brainNotice();
    expect((screen.getByRole('checkbox') as HTMLInputElement).checked).toBe(false);
    expect((screen.getByRole('button', { name: 'Confirm connection' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('cancels a pending window and ignores later notices', async () => {
    const api = makeApi();
    mount(api);
    await click('Pair manually in another browser profile');
    await click('Cancel');
    expect(api.change).toHaveBeenCalledWith(open.pairing_id, 'cancel', 0, expect.any(AbortSignal));
    await brainNotice();
    expect(api.get).not.toHaveBeenCalled();
  });

  it('stops at the window deadline even while a status request is pending', async () => {
    let resolve!: (value: CompanionPairingStatus) => void;
    let finish!: (value: CompanionPairingStatus) => void;
    let signal: AbortSignal | undefined;
    const api = makeApi({
      open: vi.fn(async () => ({ ...open, expires_at: '2026-09-12T12:00:02Z' })),
      get: vi.fn((_id, nextSignal) => {
        if (signal) return new Promise<CompanionPairingStatus>(done => { finish = done; });
        signal = nextSignal;
        return new Promise((done) => { resolve = done; });
      }),
    });
    mount(api);
    await click('Pair manually in another browser profile');
    await brainNotice();
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(screen.queryByText('Time ran out before the connection finished.')).toBeNull();
    expect(screen.getByText('Checking the connection…')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Cancel' })).toHaveProperty('disabled', true);
    expect(signal?.aborted).toBe(true);
    await act(async () => resolve(awaiting));
    expect(screen.queryByLabelText('Connection comparison code')).toBeNull();
    vi.mocked(api.pins).mockResolvedValue([{ ...awaiting, state: 'admitted', comparison_code: null, version: 4 }]);
    await act(async () => finish({ ...awaiting, state: 'admitted', version: 4, comparison_code: null }));
    await brainNotice();
    expect(screen.getByText('Connection approved. Waiting for the extension.')).toBeTruthy();
    expect(api.change).not.toHaveBeenCalled();
  });

  it('aborts a pending read and cancels the known window when the account changes without exposing raw account IDs', async () => {
    let resolve!: (value: CompanionPairingStatus) => void;
    let signal: AbortSignal | undefined;
    const api = makeApi({ get: vi.fn((_id, nextSignal) => {
      signal = nextSignal;
      return new Promise((done) => { resolve = done; });
    }) });
    mount(api);
    await click('Pair manually in another browser profile');
    await brainNotice();
    await act(async () => bridgeTransportStore.bindAccount('creator-2'));
    expect(signal?.aborted).toBe(true);
    expect(api.change).toHaveBeenCalledWith(open.pairing_id, 'cancel', 0);
    await act(async () => resolve(awaiting));
    expect(screen.queryByText(/creator-2/)).toBeNull();
    expect(screen.queryByLabelText('Connection comparison code')).toBeNull();
  });

  it('aborts opening on unmount without accepting its late completion', async () => {
    let resolve!: (value: CompanionPairingStatus) => void;
    let signal: AbortSignal | undefined;
    const api = makeApi({ open: vi.fn((_id, nextSignal) => {
      signal = nextSignal;
      return new Promise((done) => { resolve = done; });
    }) });
    const view = mount(api);
    await click('Pair manually in another browser profile');
    view.unmount();
    expect(signal?.aborted).toBe(true);
    await act(async () => resolve(awaiting));
    expect(api.change).not.toHaveBeenCalled();
    expect(api.get).not.toHaveBeenCalled();
  });

  it('fails closed on status errors and recovers on a notice without a retry click', async () => {
    const get = vi.fn().mockRejectedValueOnce(new Error('untrusted error body')).mockResolvedValue(awaiting);
    const api = makeApi({ open: vi.fn(async () => awaiting), get });
    mount(api);
    await click('Pair manually in another browser profile');
    fireEvent.click(screen.getByRole('checkbox'));
    await brainNotice();
    expect(screen.getByText('Checking the connection…')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Check connection' })).toBeNull();
    expect(screen.queryByText('untrusted error body')).toBeNull();
    expect(screen.queryByLabelText('Connection comparison code')).toBeNull();
    await brainNotice();
    expect(get).toHaveBeenCalledTimes(2);
    expect(screen.getByLabelText('Connection comparison code')).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Confirm connection' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('rejects status reads for another account before showing their code', async () => {
    const api = makeApi({ get: vi.fn(async () => ({ ...awaiting, creator_account_id: 'other-account' })) });
    mount(api);
    await click('Pair manually in another browser profile');
    await brainNotice();
    expect(screen.queryByLabelText('Connection comparison code')).toBeNull();
    expect(screen.getByText('Checking the connection…')).toBeTruthy();
  });

  it('requires an authenticated presentation role before opening', () => {
    useUserStore.getState().actions.setUserRole(null);
    const api = makeApi();
    mount(api);
    expect(screen.queryByRole('button', { name: 'Connect extension' })).toBeNull();
    expect(api.open).not.toHaveBeenCalled();
  });

  it('requests pairing only after a click and follows the coordinator pending operation', async () => {
    const desktop = desktopFixture();
    desktop.publish({ snapshot: { ...desktop.api.getState().snapshot!, allowed_actions: ['browser.pair'] } });
    const api = makeApi();
    mount(api, desktop.api);
    await act(async () => {});
    expect(api.open).not.toHaveBeenCalled();
    expect(desktop.api.begin).not.toHaveBeenCalled();
    await click('Connect extension');
    expect(desktop.api.begin).toHaveBeenCalledExactlyOnceWith('browser.pair');
    expect(api.open).not.toHaveBeenCalled();
    expect(api.confirmVerified).not.toHaveBeenCalled();
    await act(async () => desktop.publish({ snapshot: { ...desktop.api.getState().snapshot!, pending_operations: [{
      operation_id: '33333333-3333-4333-8333-333333333333', action: 'browser.pair', state: 'waiting', reason: 'none',
    }] } }));
    expect(screen.getByText('Waiting for the extension…')).toBeTruthy();
    expect(screen.queryByRole('checkbox')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Check connection status' })).toBeNull();
    expect(desktop.api.begin).toHaveBeenCalledTimes(1);
    await click('Continue connecting');
    expect(desktop.api.begin).toHaveBeenCalledTimes(2);
  });

  it('preserves an unresolved manual confirmation when its view unmounts', async () => {
    let finish!: (value: CompanionPairingStatus) => void;
    let signal: AbortSignal | undefined;
    const api = makeApi({ change: vi.fn((_id, _action, _version, controller) => {
      signal = controller;
      return new Promise<CompanionPairingStatus>((resolve) => { finish = resolve; });
    }) });
    const view = mount(api);
    await click('Pair manually in another browser profile');
    await brainNotice();
    await act(async () => fireEvent.click(screen.getByRole('checkbox', { name: 'The codes match' })));
    await click('Confirm connection');
    view.unmount();
    expect(signal?.aborted).toBe(false);
    expect(api.change).toHaveBeenCalledTimes(1);
    await act(async () => finish({ ...awaiting, state: 'admitted', version: 4, comparison_code: null }));
    expect(api.change).toHaveBeenCalledTimes(1);
  });
});

it('shows inbox unavailability when disconnect cannot be admitted', async () => {
  const stop = startWith();
  const pin = { ...awaiting, state: 'admitted' as const, version: 4, comparison_code: null };
  const request = vi.fn(async () => Response.json({ detail: 'storage_unavailable' }, { status: 503 }));
  try {
    const { revoke } = createCompanionPairingApi({ fetch: request, getCsrfToken: () => 'sample' });
    mount(makeApi({ pins: vi.fn(async () => [pin]), revoke }));
    await act(() => vi.advanceTimersByTimeAsync(0));
    await click('Browser extension options');
    fireEvent.click(screen.getByRole('menuitem', { name: 'Disconnect browser extension' }));
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Disconnect' }));
    await act(() => vi.advanceTimersByTimeAsync(300));
    expect(screen.getByText(/Your inbox couldn’t load/)).toBeTruthy();
    expect(request).toHaveBeenCalledOnce();
  } finally { stop(); vi.unstubAllGlobals(); }
});

function bindTestWindow(id: string) {
  bridgeTransportStore.acceptSession({ creator_account_id: 'creator-1',
    bridge_session_id: 'doc', connection_id: id, negotiated_protocol_version: '2', server_version: 'test', binding: 'boot.scope' });
}
it('recovers a committed open across a connection replacement', async () => {
  bindTestWindow('first');
  let done!: (value: CompanionPairingStatus) => void;
  const api=makeApi({ open:vi.fn(() => new Promise<CompanionPairingStatus>(resolve => { done=resolve; })) });
  mount(api);
  await click('Pair manually in another browser profile');
  await brainNotice();
  await act(async () => { bridgeTransportStore.markDisconnected(); bindTestWindow('second'); });
  await brainNotice();
  await act(async () => done(open));
  await brainNotice();
  expect(api.open).toHaveBeenCalledTimes(1);
  expect(!!screen.queryByLabelText('Connection comparison code')).toBe(true);
});
it('late confirmation cannot win over a subsequent revocation', async () => {
  bindTestWindow('first');
  let done!: (value: CompanionPairingStatus) => void;
  const other = { ...awaiting, pairing_id: 'C'.repeat(43), state: 'admitted' as const, comparison_code: null };
  const api = makeApi({ change: vi.fn(() => new Promise<CompanionPairingStatus>(resolve => { done = resolve; })) });
  mount(api);
  await click('Pair manually in another browser profile');
  await brainNotice();
  await act(async () => fireEvent.click(screen.getByRole('checkbox',{name:'The codes match'})));
  await click('Confirm connection');
  await brainNotice();
  vi.mocked(api.pins).mockResolvedValue([other]);
  await brainNotice();
  await act(async () => done({...awaiting,state:'admitted',version:4,comparison_code:null}));
  await act(async () => vi.advanceTimersByTimeAsync(500));
  await act(async () => bridgeTransportStore.setCompanion({ creator_account_id:'creator-1',revision,changed_at:new Date().toISOString() }));
  expect(!!screen.queryByText(/Connection approved/)).toBe(false);
});

it('hides comparison instructions until the app checks an elapsed code', async () => {
  const api = makeApi({ get: vi.fn().mockResolvedValueOnce(awaiting).mockImplementation(() => new Promise(() => {})) });
  mount(api);
  await click('Pair manually in another browser profile');
  await brainNotice();
  expect(screen.getByLabelText('Connection comparison code')).toBeTruthy();
  await act(async () => vi.advanceTimersByTimeAsync(300000));
  expect(screen.queryByText(/Compare this with/)).toBeNull();
  expect(screen.queryByLabelText('Connection comparison code')).toBeNull();
  expect(screen.getByText('Checking the connection…')).toBeTruthy();
});

it('recovers the open window even when the response is lost', async () => {
  bindTestWindow('first');
  const api = makeApi({ open: vi.fn().mockRejectedValue(new Error('offline')) });
  mount(api);
  await click('Pair manually in another browser profile');
  await act(async () => { bridgeTransportStore.markDisconnected(); bindTestWindow('second'); });
  await brainNotice();
  expect(api.open).toHaveBeenCalledTimes(1);
  expect(api.get).toHaveBeenCalledWith(null, expect.any(AbortSignal));
  expect(screen.getByLabelText('Connection comparison code')).toBeTruthy();
});

it('resync during a held attempt at equal revision rejects the old read', async () => {
  bindTestWindow('first');
  let done!: (value: CompanionPairingStatus) => void;
  const get=vi.fn().mockImplementationOnce(() => new Promise(resolve=>{done=resolve;})).mockResolvedValue({...awaiting,state:'cancelled',version:4});
  const api=makeApi({get});
  mount(api);
  await click('Pair manually in another browser profile');
  await brainNotice();
  const head={creator_account_id:'creator-1', revision,changed_at:now.toISOString()};
  await act(async () => {bridgeTransportStore.beginResync(); bridgeTransportStore.setCompanion(head);});
  await act(async () => done(awaiting));
  await act(async () => bridgeTransportStore.setCompanion({...head}));
  expect(get.mock.calls.length).toBe(2);
});

it('applies a slow reply across equal markers, and reads again after a change or a failure', async () => {
  const { createCommittedRead } = await import('../src/hooks/useCommittedRead');
  let notify = () => {};
  let storage = { history: 'one', vault: null, text_analysis: 'one' };
  const say = async (text_analysis: string) => { storage = { ...storage, text_analysis }; notify(); await Promise.resolve(); };
  const applied = vi.fn();
  let resolve!: () => Promise<void>, reject!: () => Promise<void>;
  const settle = async (end: () => void) => { end(); for (let n = 0; n < 4; n++) await Promise.resolve(); };
  const read = vi.fn(() => new Promise<() => void>((done, fail) => {
    resolve = () => settle(() => done(applied));
    reject = () => settle(() => fail(new Error('unavailable')));
  }));
  const entry = createCommittedRead(read, vi.fn(), {
    subscribe(callback) { notify = callback; return () => {}; },
    getState: () => ({ session: null, connection: 'connected', bindingRevision: 1, storage } as ReturnType<typeof bridgeTransportStore.getState>),
  });
  const stop = entry.subscribe();
  try {
    for (let n = 0; n < 6; n++) await say('one');
    await resolve();
    for (let n = 0; n < 6; n++) await say('one');
    expect(applied).toHaveBeenCalledOnce();
    expect(read).toHaveBeenCalledOnce();
    await say('two');
    await say('three');
    await resolve();
    expect(applied).toHaveBeenCalledOnce();
    expect(read).toHaveBeenCalledTimes(3);
    await reject();
    await say('three');
    await resolve();
    await say('three');
    expect(applied).toHaveBeenCalledTimes(2);
    expect(read).toHaveBeenCalledTimes(4);
  } finally { stop(); }
});

it('finishes the initial pin inventory when admission overtakes its read before the first checkpoint', async () => {
  const pins = vi.fn().mockImplementationOnce(() => new Promise(() => {})).mockResolvedValue([]);
  mount(makeApi({ pins }));
  await act(async () => bindTestWindow('first'));
  expect(pins).toHaveBeenCalledTimes(2);
  expect(screen.getByRole('button', { name: 'Connection options' })).toBeTruthy();
});
