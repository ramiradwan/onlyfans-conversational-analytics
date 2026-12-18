import { startReadiness } from '../src/services/startupReadiness';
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

  it('removes the connected badge when the bridge is lost and restores it on recovery', async () => {
    bridgeTransportStore.setConnection('connected');
    bridgeTransportStore.setAgent({ creator_account_id: 'creator-1', status: 'connected', agent_installation_id: null, connection_id: null,
      required_config_revision: 'r1', applied_config_revision: 'r1', required_history_settings_revision: 1,
      applied_history_settings_revision: 1, last_heartbeat_at: null, degraded_reason: null, browser: null });
    mount(makeApi({ pins: vi.fn(async () => [{ ...awaiting, state: 'admitted', version: 4, comparison_code: null }]) }));
    await act(async () => {});
    expect(screen.getByText('Connected', { exact: true })).toBeTruthy();
    await act(async () => bridgeTransportStore.setConnection('disconnected'));
    expect(screen.queryByText('Connected', { exact: true })).toBeNull();
    await act(async () => bridgeTransportStore.setConnection('connected'));
    expect(screen.getByText('Connected', { exact: true })).toBeTruthy();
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
    await click('Browser alert');
    expect(screen.getByRole('alert').textContent).toBe('Connected extensions couldn’t be checked.');
  });

  it('keeps simultaneous browser and connection-list errors in one feedback region with an explicit scoped retry', async () => {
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
    await click('Browser alert');
    const feedback = screen.getByRole('alert');
    expect(feedback.textContent).toContain('The browser extension is not connected right now.');
    expect(feedback.textContent).toContain('Connected extensions couldn’t be checked.');
    expect(feedback.textContent).not.toContain('private response');
    const retry = screen.getByRole('button', { name: 'Retry checking connected extensions' });
    retry.focus();
    await click('Retry checking connected extensions');
    expect(pins).toHaveBeenCalledTimes(3);
    expect(retry).toHaveProperty('disabled', true);
    expect(screen.getByRole('button', { name: 'Retry checking connected extensions' })).toBe(retry);
    expect(api.open).not.toHaveBeenCalled();
    expect(api.change).not.toHaveBeenCalled();
    expect(browserApi.setCapture).toHaveBeenCalledTimes(1);
    await act(async () => finish([pin]));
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
    expect(screen.getByText('This attempt expires in 5:00.')).toBeTruthy();
    expect(screen.getByText('Waiting for the extension…')).toBeTruthy();
    expect(screen.getByText(/choose Connection details, then Open code comparison/)).toBeTruthy();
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
    await click('Confirm connection');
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
      get: vi.fn(async () => awaiting),
    });
    mount(api);
    await click('Pair manually in another browser profile');
    expect(screen.getByText('This attempt expires in 0:02.')).toBeTruthy();
    await brainNotice();
    expect(screen.getByLabelText('Connection comparison code').textContent).toBe('012 345');
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(screen.getByText('Time ran out before the connection finished.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Confirm connection' })).toBeNull();
    expect(api.change).not.toHaveBeenCalled();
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
    let signal: AbortSignal | undefined;
    const api = makeApi({
      open: vi.fn(async () => ({ ...open, expires_at: '2026-09-12T12:00:02Z' })),
      get: vi.fn((_id, nextSignal) => {
        signal = nextSignal;
        return new Promise((done) => { resolve = done; });
      }),
    });
    mount(api);
    await click('Pair manually in another browser profile');
    await brainNotice();
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(screen.getByText('Time ran out before the connection finished.')).toBeTruthy();
    expect(signal?.aborted).toBe(true);
    await act(async () => resolve(awaiting));
    expect(screen.queryByLabelText('Connection comparison code')).toBeNull();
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

  it('fails closed on status errors and hides comparison details until a checked retry', async () => {
    const get = vi.fn().mockRejectedValueOnce(new Error('untrusted error body')).mockResolvedValue(awaiting);
    const api = makeApi({ open: vi.fn(async () => awaiting), get });
    mount(api);
    await click('Pair manually in another browser profile');
    fireEvent.click(screen.getByRole('checkbox'));
    await brainNotice();
    expect(screen.getByRole('alert').textContent).toContain('The app can’t check the connection right now.');
    expect(screen.queryByText('untrusted error body')).toBeNull();
    expect(screen.queryByLabelText('Connection comparison code')).toBeNull();
    await brainNotice();
    expect(get).toHaveBeenCalledTimes(1);
    await click('Check connection');
    expect(screen.getByLabelText('Connection comparison code')).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Confirm connection' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('rejects status reads for another account before showing their code', async () => {
    const api = makeApi({ get: vi.fn(async () => ({ ...awaiting, creator_account_id: 'other-account' })) });
    mount(api);
    await click('Pair manually in another browser profile');
    await brainNotice();
    expect(screen.queryByLabelText('Connection comparison code')).toBeNull();
    expect(screen.getByRole('alert')).toBeTruthy();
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
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ inbox: 'ready', analytics: 'ready' })));
  const stop = startReadiness(vi.fn());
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
    expect(screen.getByText(/couldn’t open your inbox/)).toBeTruthy();
    expect(request).toHaveBeenCalledOnce();
  } finally { stop(); vi.unstubAllGlobals(); }
});
