import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter, useNavigate, type NavigateFunction } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { watchModel } from '../src/hooks/watchModel';
import type { HistorySettings } from '../src/protocol';
import type { CapabilityLicenseApi, CapabilityLicenseReadiness } from '../src/services/capabilityLicenseApi';
import type { CompanionPairingApi, CompanionPairingStatus } from '../src/services/companionPairingApi';
import type { CreatorVaultApi, CreatorVaultStatus } from '../src/services/creatorVaultApi';
import type { HistorySettingsApi } from '../src/services/historySettingsApi';
import type { NlpDependencyStatus } from '../src/services/nlpDependenciesApi';
import { bridgeTransportStore } from '../src/store/transportStore';
import { useUserStore } from '../src/store/userStore';
import { theme } from '../src/theme';
import SettingsWithVaultView from '../src/views/SettingsWithVaultView';
import { desktopFixture } from './desktopOnboardingFixture';

type Section = 'pairing' | 'history' | 'activation' | 'vault';

function renderSettings(children: ReactNode) {
  return render(<ThemeProvider theme={theme} defaultMode="light"><MemoryRouter>{children}</MemoryRouter></ThemeProvider>);
}

it('keeps all five section frames present while one request is pending', () => {
  const view = renderSettings(<SettingsWithVaultView {...apis('vault')} />);
  expect(view.container.querySelectorAll('[data-settings-section]')).toHaveLength(5);
});

const unused = async () => { throw new Error('not used'); };

const history: HistorySettings = {
  creator_account_id: 'creator-1',
  settings_revision: 1,
  consent_policy_version: 'history-consent-v1',
  consent_revision: null,
  authorized_platform_creator_id: null,
  desired_state: 'not_started',
  effective_state: 'not_applied',
  effective_config_revision: null,
  recent_window_days: 30,
  page_size: 50,
  pages_per_wake: 2,
  request_interval_ms: 1000,
  retry_limit: 3,
  updated_at: '2026-07-19T12:00:00Z',
};

const readiness: CapabilityLicenseReadiness = {
  schema: 'ofca-analysis-readiness/v1',
  commercial_authority: 'required',
  analysis_admission: 'blocked',
};

const vaultStatus: CreatorVaultStatus = {
  creator_account_id: 'creator-1',
  policy: { enabled: false, policy_type: 'disabled', finite_horizon_days: null, shared: false, working_days: 90, oldest_message_at: null, revision: 0 },
  capabilities: {
    finite_retention: true,
    indefinite_retention: false,
    deletion_scopes: ['all'],
    export: true,
  },
};

/** Delivers each section's first owner view, except `slow`, which waits for `release`. */
function apis(slow: Section) {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  const answer = <T,>(section: Section, value: T) => async () => {
    if (section === slow) await gate;
    return value;
  };
  const pairingApi: CompanionPairingApi = {
    pins: vi.fn(answer<CompanionPairingStatus[]>('pairing', [])),
    revoke: vi.fn(unused),
    open: vi.fn(unused),
    get: vi.fn(unused),
    change: vi.fn(unused),
    confirmVerified: vi.fn(unused),
  };
  const historyApi: HistorySettingsApi = {
    get: vi.fn(answer('history', history)),
    update: vi.fn(unused),
    revoke: vi.fn(unused),
  };
  const activationApi: CapabilityLicenseApi = {
    redeem: vi.fn(unused),
  };
  const vaultApi: CreatorVaultApi = {
    get: vi.fn(answer('vault', vaultStatus)),
    command: vi.fn(unused),
    exportDocument: vi.fn(unused),
  };
  const desktop = desktopFixture(false);
  desktop.publish({ snapshot: { ...desktop.api.getState().snapshot!, allowed_actions: ['browser.pair', 'activation.review'] } });
  desktop.readiness(readiness, 'creator-1');
  const initialDesktop = desktop.api.getState().snapshot!;
  if (slow === 'activation') desktop.publish({ snapshot: null });
  const releaseSection = () => {
    release();
    if (slow === 'activation') desktop.publish({ snapshot: initialDesktop });
  };
  const nlpApi = {
    get: vi.fn(async (): Promise<NlpDependencyStatus> => ({ configured: false, profiles: [], acquisitions: [], available_profiles: [], selected: null, failure: 'nlp_unavailable', resume_granularity: 'verified_files_current_file_restarts' })),
    watch: vi.fn<typeof watchModel>(() => () => {}), command: vi.fn(unused),
  };
  return { activationApi, historyApi, pairingApi, release: releaseSection, vaultApi, onboardingApi: desktop.api, nlpApi };
}

beforeEach(() => {
  useUserStore.getState().actions.setUserRole('creator-ceo');
  bridgeTransportStore.bindAccount('creator-1');
});

afterEach(() => {
  cleanup();
  useUserStore.getState().actions.setUserRole(null);
  bridgeTransportStore.reset();
});

describe('SettingsWithVaultView', () => {
  it('keeps code entry primary without an offer and uses the same offer dialog when one arrives', async () => {
    const { release, ...props } = apis('vault');
    const desktop = desktopFixture();
    desktop.readiness(readiness, 'creator-1');
    const { container } = renderSettings(<SettingsWithVaultView {...props} onboardingApi={desktop.api} />);
    await act(async () => release());
    const section = within(container.querySelector<HTMLElement>('#full-analytics')!);
    const code = section.getByRole('button', { name: 'Use an activation code' });
    expect(code.className).toContain('MuiButton-contained');
    await act(async () => desktop.publish({ snapshot: { ...desktop.api.getState().snapshot!, allowed_actions: ['activation.confirm'],
      decision: { operation_id: '11111111-1111-4111-8111-111111111111', action: 'activate-complimentary', expires_at: '2030-01-01T12:00:00Z',
        offer: { offer_version_id: 'test-offer', description: 'Full conversation analytics', funding: 'complimentary-pilot',
          pilot_credit_cost: 1, capability: 'analysis-run', licensed_major_version: 2, compatible_artifact_family: 'analysis-artifact',
          update_rights: true, fallback_major_versions: [1] } } } }));
    expect(section.queryByRole('button', { name: 'Use an activation code' })).toBeNull();
    expect(screen.queryByRole('dialog')).toBeNull();
    fireEvent.click(section.getByRole('button', { name: 'Review offer' }));
    const offer = within(await screen.findByRole('dialog', { name: 'Activate Full analytics' }));
    expect(offer.getByText('Uses 1 pilot credit')).toBeTruthy();
    expect(offer.getByRole('button', { name: 'Use an activation code' })).toBeTruthy();
    expect(desktop.api.begin).not.toHaveBeenCalled();
    expect(props.activationApi.redeem).not.toHaveBeenCalled();
  });

  it('opens a text analysis link once the section shows, and again on a return visit', async () => {
    const { release, ...props } = apis('vault');
    const scrolled: string[] = [];
    const original = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = function scrollIntoView(this: Element) { scrolled.push(this.id); };
    let navigate!: NavigateFunction;
    function Navigator() { navigate = useNavigate(); return null; }
    try {
      const { container } = render(<ThemeProvider theme={theme} defaultMode="light">
        <MemoryRouter initialEntries={['/settings#text-analysis']}><Navigator /><SettingsWithVaultView {...props} /></MemoryRouter>
      </ThemeProvider>);
      await act(async () => release());
      expect(scrolled).toEqual([]);
      expect(props.nlpApi.watch).toHaveBeenCalledOnce();
      const [account, publish] = props.nlpApi.watch.mock.calls[0];
      expect(account).toBe(bridgeTransportStore.getState().creatorAccountId);
      const configured: NlpDependencyStatus = { configured: true, profiles: [], acquisitions: [], available_profiles: [], selected: null,
        failure: null, resume_granularity: 'verified_files_current_file_restarts' };
      await act(async () => publish(configured));
      expect(scrolled).toEqual(['text-analysis']);
      expect(document.activeElement).toBe(container.querySelector('#text-analysis'));
      act(() => (document.activeElement as HTMLElement | null)?.blur());
      await act(async () => publish({ ...configured }));
      expect(scrolled).toEqual(['text-analysis']);
      await act(async () => navigate('/settings'));
      expect(scrolled).toEqual(['text-analysis']);
      await act(async () => navigate(-1));
      expect(scrolled).toEqual(['text-analysis', 'text-analysis']);
      expect(document.activeElement).toBe(container.querySelector('#text-analysis'));
    } finally { Element.prototype.scrollIntoView = original; }
  });

  it('marks a section that needs the creator with a dot that keeps its place, and names the status with its link', async () => {
    const { release, ...props } = apis('vault');
    const browser = { capture: 'active' as const, site_access: 'granted' as const, history_permission: 'granted' as const,
      legal_review_required: false, reported_at: '2026-07-19T12:00:00Z' };
    const agent = { creator_account_id: 'creator-1', status: 'connected' as const, agent_installation_id: null, connection_id: null,
      required_config_revision: 'r1', applied_config_revision: 'r1', required_history_settings_revision: 1,
      applied_history_settings_revision: 1, last_heartbeat_at: null, degraded_reason: null, browser };
    bridgeTransportStore.setConnection('connected');
    bridgeTransportStore.setAgent(agent);
    renderSettings(<SettingsWithVaultView {...props} />);
    await act(async () => release());
    const index = within(screen.getAllByRole('navigation', { name: 'Settings sections' })[1]);
    const link = index.getByRole('link', { name: 'Browser extension' });
    expect(link.hasAttribute('aria-label')).toBe(false);
    const dot = within(link).getByText('Browser extension').nextElementSibling!;
    expect(getComputedStyle(dot).visibility).toBe('hidden');
    await act(async () => bridgeTransportStore.setAgent({ ...agent, browser: { ...browser, site_access: 'needs_approval' } }));
    // One string, so no browser joins the label and the status with a stray space.
    expect(link.getAttribute('aria-label')).toBe('Browser extension, Needs attention');
    expect(index.getByRole('link', { name: 'Browser extension, Needs attention' })).toBe(link);
    expect(within(link).getByText('Browser extension').nextElementSibling).toBe(dot);
    expect(getComputedStyle(dot).visibility).toBe('visible');
  });

  it('keeps the pending connection action and the surrounding Settings sections mounted', async () => {
    const { release, onboardingApi, ...props } = apis('vault');
    const desktop = desktopFixture();
    const snapshot = { ...desktop.api.getState().snapshot!, allowed_actions: ['browser.pair' as const] };
    let finish!: () => void;
    vi.mocked(desktop.api.begin).mockImplementation(() => new Promise<void>(resolve => { finish = resolve; }));
    desktop.publish({ snapshot });
    const { container } = renderSettings(<SettingsWithVaultView {...props} onboardingApi={desktop.api} />);
    await act(async () => { release(); });
    const sections = [...container.querySelectorAll('[data-settings-section]')];
    const action = screen.getByRole('button', { name: 'Connect extension' });
    fireEvent.click(action);
    expect(action).toHaveProperty('disabled', true);
    expect(action.closest('[data-pairing-actions]')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Connect extension' })).toBe(action);
    expect([...container.querySelectorAll('[data-settings-section]')]).toEqual(sections);
    expect(desktop.api.begin).toHaveBeenCalledExactlyOnceWith('browser.pair');
    expect(onboardingApi.begin).not.toHaveBeenCalled();
    await act(async () => finish());
  });

  it.each<Section>(['pairing', 'history', 'activation', 'vault'])(
    'settles the other sections while %s is pending',
    async (slow) => {
      const { release, ...props } = apis(slow);
      renderSettings(<SettingsWithVaultView {...props} />);
      await act(async () => undefined);

      const headings = { pairing: 'Browser extension', history: 'Message history', activation: 'Full analytics', vault: 'Stored messages' };
      for (const [section, name] of Object.entries(headings)) {
        expect(Boolean(screen.queryByRole('heading', { name }))).toBe(section !== slow);
      }
      await act(async () => release());

      expect(screen.queryByText('Loading settings…')).toBeNull();
      expect(screen.queryByRole('heading', { name: 'Collection' })).toBeNull();
      expect(screen.getByRole('heading', { name: 'Browser extension' })).toBeTruthy();
      expect(screen.getByRole('button', { name: 'Connect extension' })).toBeTruthy();
      expect(screen.getByRole('heading', { name: 'Message history' })).toBeTruthy();
      expect(screen.getByRole('button', { name: 'Review offer' })).toBeTruthy();
      expect(screen.getByRole('heading', { name: 'Stored messages' })).toBeTruthy();
    },
  );
});

function startSettingsSession() {
  bridgeTransportStore.acceptSession({ creator_account_id: 'creator-1', binding: 'boot.scope',
    connection_id: crypto.randomUUID(), bridge_session_id: 'this-page', negotiated_protocol_version: '2', server_version: 'test' });
}

it('keeps the archive confirmation mounted during an inbox repair and a reconnect but closes it for another account', async () => {
  startSettingsSession();
  renderSettings(<SettingsWithVaultView {...apis('pairing')} />);
  fireEvent.click(await screen.findByRole('button', { name: 'Set up archive' }));
  const confirm = screen.getByRole('button', { name: 'Turn on archive' });
  confirm.focus();
  await act(async () => bridgeTransportStore.beginResync());
  expect(confirm.isConnected).toBe(true);
  expect(document.activeElement).toBe(confirm);
  await act(async () => bridgeTransportStore.markDisconnected());
  expect(confirm.isConnected).toBe(true);
  await act(async () => startSettingsSession());
  expect(confirm.isConnected).toBe(true);
  await act(async () => bridgeTransportStore.bindAccount('creator-2'));
  expect(confirm.isConnected).toBe(false);
});

it.each([
  ['archive', 'changed'], ['archive', 'same'], ['delete', 'changed'], ['delete', 'same'], ['delete', 'cancel'],
] as const)('checks the policy before accepting a retained %s confirmation after reconnect (%s)', async (action, outcome) => {
  startSettingsSession();
  const props = apis('pairing');
  renderSettings(<SettingsWithVaultView {...props} />);
  const archive = action === 'archive';
  fireEvent.click(await screen.findByRole('button', { name: archive ? 'Set up archive' : 'Delete all messages' }));
  const confirm = screen.getByRole<HTMLButtonElement>('button', { name: archive ? 'Turn on archive' : 'Delete all' });
  const blocked = () => {
    expect(confirm.isConnected).toBe(true);
    expect(confirm.disabled).toBe(true);
    fireEvent.click(confirm);
    expect(props.vaultApi.command).not.toHaveBeenCalled();
  };
  expect(confirm.disabled).toBe(false);
  await act(async () => bridgeTransportStore.markDisconnected(true));
  blocked();
  let reply!: (status: CreatorVaultStatus) => void;
  vi.mocked(props.vaultApi.get).mockImplementationOnce(() => new Promise(resolve => { reply = resolve; }));
  await act(async () => startSettingsSession());
  expect(props.vaultApi.get).toHaveBeenCalledTimes(2);
  blocked();
  if (outcome === 'cancel') fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  await act(async () => reply(outcome === 'changed' ? { ...vaultStatus, policy: { ...vaultStatus.policy, revision: 2 } } : vaultStatus));
  if (outcome === 'same') {
    expect(confirm.disabled).toBe(false);
    await act(async () => fireEvent.click(confirm));
    expect(props.vaultApi.command).toHaveBeenCalledExactlyOnceWith(archive
      ? { action: 'enable_finite', finite_horizon_days: 365, expected_revision: 0 } : { action: 'delete_all' });
  } else {
    await waitFor(() => expect(confirm.isConnected).toBe(false));
    expect(props.vaultApi.command).not.toHaveBeenCalled();
  }
});

it('shows the saved history switch when permission arrives during an inbox repair', async () => {
  startSettingsSession();
  const agent = (permission: 'missing' | 'granted') => bridgeTransportStore.setAgent({
    creator_account_id: 'creator-1', status: 'connected', agent_installation_id: crypto.randomUUID(),
    connection_id: crypto.randomUUID(), required_config_revision: 'c', applied_config_revision: 'c',
    required_history_settings_revision: 1, applied_history_settings_revision: 1,
    last_heartbeat_at: history.updated_at, degraded_reason: null,
    browser: { capture: 'active', site_access: 'granted', history_permission: permission,
      legal_review_required: false, reported_at: history.updated_at },
  });
  agent('missing');
  const props = apis('pairing');
  vi.mocked(props.historyApi.get).mockResolvedValueOnce({ ...history, consent_revision: 'saved',
    desired_state: 'running', effective_state: 'running' }).mockImplementation(() => new Promise(() => {}));
  renderSettings(<SettingsWithVaultView {...props} />);
  await screen.findByRole('button', { name: 'Allow browser access' });
  await act(async () => { bridgeTransportStore.beginResync(); agent('granted'); });
  expect((screen.getByRole('switch', { name: 'Add older messages' }) as HTMLInputElement).checked).toBe(true);
  expect(props.historyApi.get).toHaveBeenCalledOnce();
});
