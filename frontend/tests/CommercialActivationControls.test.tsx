import { ThemeProvider } from '@mui/material/styles';
import Color from 'colorjs.io';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { CommercialActivationControls } from '../src/components/CommercialActivationControls';
import { CapabilityLicenseApiError, type CapabilityLicenseApi, type CapabilityLicenseReadiness } from '../src/services/capabilityLicenseApi';
import { theme } from '../src/theme';
import { desktopFixture } from './desktopOnboardingFixture';
import { DesktopSetupClient, type DesktopAuthentication, type DesktopDecision } from '../onboarding/client.js';
import { SCOPED_SETUP_EVENT } from '../onboarding/events';
import type { DesktopOnboardingApi } from '../src/services/desktopOnboarding';

const required: CapabilityLicenseReadiness = { schema: 'ofca-analysis-readiness/v1', commercial_authority: 'required', analysis_admission: 'blocked' };
const active: CapabilityLicenseReadiness = { schema: 'ofca-analysis-readiness/v1', commercial_authority: 'active', analysis_admission: 'admitted' };
const decision: DesktopDecision = { operation_id: '11111111-1111-4111-8111-111111111111', action: 'activate-complimentary', expires_at: '2030-01-01T12:00:00Z', offer: {
  description: 'Full conversation analytics', offer_version_id: 'test-offer', funding: 'complimentary-pilot', pilot_credit_cost: 1,
  capability: 'analysis-run', licensed_major_version: 2, compatible_artifact_family: 'analysis-artifact', update_rights: true, fallback_major_versions: [1],
} };
const authentication: DesktopAuthentication = { operation_id: decision.operation_id, browser_operation_id: '22222222-2222-4222-8222-222222222222',
  state: 'selection-required', choices: { google: true, 'microsoft-personal': true, telegram: false, tiktok: false, default: true },
  actions: { select: true, cancel: true, open_browser: false, switch_account: false }, authentication_attempt: null };
type TestApi = CapabilityLicenseApi & { readiness: ReturnType<typeof vi.fn> };
function makeApi(overrides: Partial<TestApi> = {}): TestApi {
  return { readiness: vi.fn(async () => required), redeem: vi.fn(async () => ({ state: 'checking' as const })), ...overrides };
}
function mount(api: CapabilityLicenseApi, onboarding: DesktopOnboardingApi = desktopFixture().api, embedded = false) {
  return render(<ThemeProvider theme={theme}><CommercialActivationControls api={api} onboarding={onboarding} embedded={embedded} /></ThemeProvider>);
}
function openReview() {
  fireEvent.click(screen.getByRole('button', { name: 'Review offer' }));
}
function withDecision() {
  const fixture = desktopFixture();
  fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, decision, allowed_actions: ['activation.confirm'] } });
  return fixture;
}
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.useRealTimers(); });

it('opens a focused activation code dialog and returns focus on cancel and Escape', async () => {
  const api = makeApi();
  mount(api);
  const trigger = screen.getByRole('button', { name: 'Use an activation code' });
  trigger.focus();
  fireEvent.click(trigger);
  const dialog = await screen.findByRole('dialog', { name: 'Use an activation code' });
  expect(dialog.getAttribute('aria-modal')).toBe('true');
  expect(dialog.querySelector('[data-testid="PasswordOutlinedIcon"]')).toBeTruthy();
  expect(getComputedStyle(within(dialog).getByRole('button', { name: 'Cancel' })).color).toBe('var(--bridge-palette-text-primary)');
  expect(document.activeElement).toBe(within(dialog).getByRole('textbox', { name: 'Activation code' }));
  expect(within(dialog).getByRole('button', { name: 'Activate', exact: true })).toHaveProperty('disabled', true);
  fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(document.activeElement).toBe(trigger);
  fireEvent.click(trigger);
  fireEvent.keyDown(await screen.findByRole('dialog'), { key: 'Escape' });
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(document.activeElement).toBe(trigger);
  expect(api.redeem).not.toHaveBeenCalled();
});

it('fills only the admitted price value and preserves terms and sign-in privacy', async () => {
  const fixture = withDecision();
  const snapshot = fixture.api.getState().snapshot!;
  const label = { creator_id: 'offer-creator-id', display_name: 'Offer name sentinel', username: 'offer-handle-sentinel', initials: 'ZZ' };
  fixture.publish({ snapshot: { ...snapshot, facts: { ...snapshot.facts, authenticated_account_label: 'Private sign-in' },
    creator_label: label,
    analysis_readiness: { ...snapshot.analysis_readiness, creator_account_id: 'offer-creator-id' },
    decision: { ...decision, offer: { ...decision.offer, pilot_credit_cost: 3, licensed_major_version: 4,
      update_rights: false, fallback_major_versions: [] } } } });
  mount(makeApi(), fixture.api);
  fireEvent.click(screen.getByRole('button', { name: 'Review offer' }));
  const tree = await screen.findByRole('dialog', { name: 'Activate Full analytics' });
  const dialog = within(tree);
  expect(Array.from(tree.querySelectorAll('dl > div'), row => Array.from(row.children, cell => cell.textContent))).toEqual([
    ['Funding', 'Complimentary pilot'], ['Price', 'FreeUses 3 pilot credits'], ['Licensed version', '4.x'],
    ['Update rights', 'Not included'], ['Earlier versions', 'Not included'],
  ]);
  expect(tree.outerHTML).not.toMatch(/Full analytics account|Private sign-in|Offer name sentinel|offer-handle-sentinel|offer-creator-id|\bZZ\b/);
  expect(dialog.getByRole('heading', { name: 'Activate Full analytics', level: 2 })).toBeTruthy();
  expect(dialog.getAllByRole('button')).toEqual(['Activate for free', 'Not now', 'Use an activation code']
    .map(name => dialog.getByRole('button', { name, exact: true })));
  const price = dialog.getByText('Free', { exact: true });
  expect(price).toBeTruthy();
  expect(dialog.getByText('Uses 3 pilot credits')).toBeTruthy();
  expect(dialog.getByText('4.x')).toBeTruthy();
  expect(dialog.getAllByText('Not included')).toHaveLength(2);
  expect(dialog.queryByText(/Private sign-in|Full analytics account/)).toBeNull();
  for (const mode of ['light', 'dark'] as const) {
    const { text, background } = theme.colorSchemes[mode]!.palette;
    expect(new Color(text.primary).contrast(background.paper, 'WCAG21')).toBeGreaterThanOrEqual(4.5);
    expect(new Color(text.secondary).contrast(background.paper, 'WCAG21')).toBeGreaterThanOrEqual(4.5);
  }
  const priceField = price.closest('dd')!;
  const credits = dialog.getByText('Uses 3 pilot credits');
  expect(priceField.previousElementSibling?.textContent).toBe('Price');
  expect(Array.from(priceField.children)).toEqual([price, credits]);
  expect(priceField.querySelector('a, button, [role], [tabindex], [contenteditable]')).toBeNull();
  expect(price.tagName).toBe('SPAN');
  expect(getComputedStyle(priceField).backgroundColor).toBe('rgba(0, 0, 0, 0)');
  expect(getComputedStyle(credits).backgroundColor).toBe('rgba(0, 0, 0, 0)');
  expect(getComputedStyle(credits).color).toBe('var(--bridge-palette-text-secondary)');
  const priceStyle = getComputedStyle(price);
  expect(priceStyle.backgroundColor).toMatch(/^oklch\(/);
  expect(priceStyle.color).toMatch(/^oklch\(/);
  expect(priceStyle.display).toBe('inline-block');
  expect(priceStyle.borderRadius).toBe('6px');
  expect(getComputedStyle(price.closest('.MuiDialog-paper')!).backgroundColor).toBe('var(--bridge-palette-background-paper)');
});

it('swaps the code submit for a control-height pending row and waits for owner readiness', async () => {
  const api = makeApi();
  mount(api);
  fireEvent.click(screen.getByRole('button', { name: 'Use an activation code' }));
  const dialog = within(await screen.findByRole('dialog', { name: 'Use an activation code' }));
  fireEvent.change(dialog.getByRole('textbox', { name: 'Activation code' }), { target: { value: 'clr1.' + 'A'.repeat(43) } });
  const submit = dialog.getByRole('button', { name: 'Activate', exact: true });
  const action = submit.closest('.onboarding-action')!;
  expect(action).toBeTruthy();
  fireEvent.click(submit);
  const pending = await dialog.findByText('Checking your activation…');
  expect(pending.closest('.onboarding-action')).toBe(action);
  expect(dialog.getByRole('heading', { name: 'Activating Full analytics' })).toBeTruthy();
  expect(dialog.queryByRole('button', { name: 'Activate', exact: true })).toBeNull();
  expect(screen.queryByText('On')).toBeNull();
  expect(api.redeem).toHaveBeenCalledOnce();
});

it('presents a terminal unknown blocker without a recovery promise or competing action', async () => {
  const fixture = desktopFixture(false);
  fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, decision_status: { operation_id: decision.operation_id, state: 'unavailable' } } });
  mount(makeApi(), fixture.api);
  expect(screen.getByRole('heading', { name: 'Full analytics isn’t on' })).toBeTruthy();
  expect(screen.getByText('Full analytics', { exact: true }).closest('.onboarding-surface-head')).toBeTruthy();
  expect(screen.getByText('Activation couldn’t finish.')).toBeTruthy();
  expect(screen.queryByRole('button')).toBeNull();
  expect(fixture.api.begin).not.toHaveBeenCalled();
});

it('shows accepted activation as pending while leaving stale consent actions inactive', async () => {
  const fixture = withDecision();
  const snapshot = fixture.api.getState().snapshot!;
  fixture.publish({ snapshot: { ...snapshot, decision_status: { operation_id: decision.operation_id, state: 'accepted' } } });
  mount(makeApi(), fixture.api);
  expect(screen.getByRole('heading', { name: 'Activating Full analytics' })).toBeTruthy();
  expect(screen.getByText('Full analytics', { exact: true }).closest('.onboarding-surface-head')).toBeTruthy();
  expect(screen.getByText('Checking your activation…').closest('.onboarding-action')).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Activate for free' })).toBeNull();
  expect(screen.queryByText('On')).toBeNull();
  expect(fixture.api.begin).not.toHaveBeenCalled();
  await act(async () => fixture.readiness(active));
  expect(screen.getByText('On')).toBeTruthy();
});

it('gates mismatch independently of identity labels and uses only current binding proof', async () => {
  const fixture = desktopFixture(false);
  const snapshot = { ...fixture.api.getState().snapshot!, facts: { account: 'unknown', authenticated_account_label: 'Provider sign-in' },
    pending_operations: [{ operation_id: decision.operation_id, action: 'activation.review', state: 'outcome_unknown', reason: 'account_mismatch' }] };
  fixture.publish({ snapshot: { ...snapshot, creator_label: { creator_id: 'other-creator', display_name: 'Observed account', username: null } } });
  const api = makeApi();
  render(<ThemeProvider theme={theme}><CommercialActivationControls api={api} onboarding={fixture.api}
    creatorAccountId="creator-account" /></ThemeProvider>);
  expect(screen.getByText('Sign in to the OnlyFans account you want to connect.')).toBeTruthy();
  expect(screen.queryByText(/Observed account|Provider sign-in/)).toBeNull();
  await act(async () => fixture.publish({ snapshot: { ...snapshot,
    facts: { ...snapshot.facts, account: 'verified' },
    creator_label: { creator_id: 'creator-account', display_name: null, username: null },
    allowed_actions: ['activation.review'] } }));
  expect(screen.getByRole('heading', { name: 'Full analytics unavailable' })).toBeTruthy();
  const status = screen.getByRole('status');
  expect(status.textContent).toBe('Switch to the OnlyFans account you used for setup.');
  expect(status.getAttribute('data-tone')).toBe('attention');
  expect(within(status).getByTestId('ErrorOutlineOutlinedIcon')).toBeTruthy();
  expect(screen.queryByRole('button', { name: /activate|review|activation code/i })).toBeNull();
  const message = status.textContent;
  await act(async () => fixture.publish({ connected: false }));
  expect(screen.getByRole('status').textContent).toBe(message);
  await act(async () => fixture.publish({ connected: false, error: 'session_unavailable' }));
  expect(screen.queryByText('Switch to the OnlyFans account you used for setup.')).toBeNull();
  await act(async () => { fixture.readiness(required, 'another-creator'); fixture.publish({ connected: true, error: null }); });
  expect(screen.queryByText('Switch to the OnlyFans account you used for setup.')).toBeNull();
  expect(screen.queryByRole('button', { name: 'Review offer' })).toBeNull();
  expect(fixture.api.begin).not.toHaveBeenCalled();
});

it.each(['stale', 'ambiguous'] as const)('does not claim a verified binding from %s mismatch operations', kind => {
  const fixture = desktopFixture(false);
  const outcome = { operation_id: decision.operation_id, action: 'activation.review', state: 'outcome_unknown', reason: 'account_mismatch' };
  const currentId = '33333333-3333-4333-8333-333333333333';
  fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, facts: { account: 'verified' },
    creator_label: { creator_id: 'creator-account', display_name: 'Stale name sentinel', username: null },
    decision_status: kind === 'stale' ? { operation_id: currentId, state: 'unavailable' } : undefined,
    pending_operations: kind === 'stale' ? [outcome] : [outcome, { ...outcome, operation_id: currentId, reason: 'none' }] } });
  mount(makeApi(), fixture.api);
  expect(screen.queryByRole('heading', { name: 'Full analytics unavailable' })).toBeNull();
  expect(screen.queryByText(/Stale name sentinel|OnlyFans account you used for setup/)).toBeNull();
  expect(screen.queryByRole('button', { name: /Review offer|Use an activation code/ })).toBeNull();
});

it('keeps offer review in a modal and closing it does not accept or reopen it on passive updates', async () => {
  const fixture = withDecision();
  const view = mount(makeApi(), fixture.api);
  expect(screen.queryByRole('dialog')).toBeNull();
  openReview();
  expect(await screen.findByRole('dialog', { name: 'Activate Full analytics' })).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Not now' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  await act(async () => fixture.publish());
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(fixture.api.begin).not.toHaveBeenCalled();
  view.unmount();
  mount(makeApi(), fixture.api);
  expect(screen.queryByRole('dialog')).toBeNull();
  openReview();
  expect(screen.getByRole('dialog', { name: 'Activate Full analytics' })).toBeTruthy();
});

it('shows a refused activation result after its operation leaves the pending list', async () => {
  const fixture = desktopFixture();
  fixture.publish({ operationError: { operationId: decision.operation_id, action: 'activation.review', reason: 'activation_unavailable' } });
  mount(makeApi(), fixture.api);
  expect(await screen.findByText('Full analytics activation could not be prepared.')).toBeTruthy();
  expect(fixture.api.begin).not.toHaveBeenCalled();
});

it('shows an activation that the service refuses after the app accepted it', async () => {
  const fixture = desktopFixture();
  const { generation, journey_id } = fixture.api.getState().snapshot!;
  let review = { operation_id: '', action: 'activation.review', state: 'waiting', reason: 'none' };
  const facts = Object.fromEntries(['browser_access', 'installation', 'account', 'configuration', 'enrollment', 'pairing', 'activation', 'analysis']
    .map(name => [name, ['activation', 'analysis'].includes(name) ? 'missing' : 'verified']));
  const snapshot = { profile: 'desktop-onboarding.v2', kind: 'snapshot', journey_id, generation, revision: 1, facts,
    scope_digest: 'a'.repeat(64), expires_at: 2000000000, next_task: 'complete', local_ready: true, full_ready: false, reason: 'none',
    analysis_readiness: fixture.api.getState().snapshot!.analysis_readiness, pending_operations: [], allowed_actions: ['activation.review'] };
  let stream!: ReadableStreamDefaultController;
  const send = (value: object) => stream.enqueue(new TextEncoder().encode(
    `event: ${SCOPED_SETUP_EVENT}\ndata: ${JSON.stringify({ snapshot: value, browser_notices: [] })}\n\n`));
  const client = new DesktopSetupClient({ generation, receive: fixture.publish, request: (async (path: string, init?: RequestInit) => {
    if (path.endsWith('/session')) return Response.json({ role: 'desktop', stage: 'runtime', generation, csrf_token: 'A'.repeat(43) });
    if (path.endsWith('/events')) return new Response(new ReadableStream({ start(value) { stream = value; send(snapshot); } }),
      { headers: { 'Content-Type': 'text/event-stream' } });
    if (path.endsWith('/commands')) review = { ...review, operation_id: JSON.parse(String(init!.body)).operation_id };
    return Response.json(review);
  }) as typeof fetch });
  void client.connect();
  try {
    await waitFor(() => expect(fixture.api.getState().connected).toBe(true));
    mount(makeApi(), fixture.api);
    await act(async () => { expect((await client.act('activation.review')).state).toBe('accepted'); });
    await act(async () => send({ ...snapshot, revision: 2, pending_operations: [review], allowed_actions: [] }));
    expect(screen.queryByText('Full analytics activation could not be prepared.')).toBeNull();
    review = { ...review, state: 'refused', reason: 'activation_unavailable' };
    await act(async () => send({ ...snapshot, revision: 3 }));
    expect(await screen.findByText('Full analytics activation could not be prepared.')).toBeTruthy();
  } finally { client.stop(); }
});

it('observes an unavailable offer on the same operation and presents a later decision without another begin', async () => {
  const fixture = desktopFixture();
  const pending = { operation_id: decision.operation_id, action: 'activation.review', state: 'waiting', reason: 'activation_unavailable' };
  fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!,
    decision_status: { operation_id: decision.operation_id, state: 'unavailable' }, pending_operations: [pending], allowed_actions: [] } });
  mount(makeApi(), fixture.api);
  expect(await screen.findByText('Checking the activation offer.')).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Review offer' })).toBeNull();
  await act(async () => fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, decision,
    decision_status: { operation_id: decision.operation_id, state: 'confirmation-required' }, allowed_actions: ['activation.confirm'] } }));
  expect(screen.queryByRole('dialog')).toBeNull();
  openReview();
  expect(screen.getByRole('dialog', { name: 'Activate Full analytics' })).toBeTruthy();
  expect(fixture.api.begin).not.toHaveBeenCalled();
});

it('does not describe an unknown activation outcome as ongoing offer observation', async () => {
  const fixture = desktopFixture();
  fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!,
    decision_status: { operation_id: decision.operation_id, state: 'unavailable' }, allowed_actions: [],
    pending_operations: [{ operation_id: decision.operation_id, action: 'activation.review', state: 'outcome_unknown', reason: 'operation_unconfirmed' }] } });
  mount(makeApi(), fixture.api);
  expect(await screen.findByText('Activation has not been confirmed.')).toBeTruthy();
  expect(screen.queryByText('Checking the activation offer.')).toBeNull();
  expect(fixture.api.begin).not.toHaveBeenCalled();
});

it('receives late owner readiness without polling or replacing accepted work', async () => {
  vi.useFakeTimers();
  const fixture = desktopFixture();
  fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, decision_status: { operation_id: decision.operation_id, state: 'accepted' },
    pending_operations: [{ operation_id: decision.operation_id, action: 'activation.review', state: 'waiting', reason: 'none' }] } });
  const readiness = vi.fn().mockResolvedValue(required);
  mount(makeApi({ readiness }), fixture.api);
  await act(async () => { await vi.advanceTimersByTimeAsync(90_000); });
  expect(readiness).not.toHaveBeenCalled();
  expect(screen.queryByRole('button', { name: 'Check activation status' })).toBeNull();
  await act(async () => fixture.readiness(active));
  expect(screen.getByText('On')).toBeTruthy();
  expect(fixture.api.begin).not.toHaveBeenCalled();
});

describe('native commercial activation', () => {
  it('opens account-specific activation directly without an extra code-entry step', async () => {
    const fixture = desktopFixture();
    const begin = vi.fn(() => new Promise<void>(() => {}));
    const api = makeApi();
    mount(api, { ...fixture.api, begin });
    const button = await screen.findByRole('button', { name: 'Review offer' });
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
    expect(begin).not.toHaveBeenCalled();
    fireEvent.click(button); fireEvent.click(button);
    expect(begin).toHaveBeenCalledExactlyOnceWith('activation.review');
    expect((button as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByLabelText('Activation code')).toBeNull();
    expect(api.redeem).not.toHaveBeenCalled();
  });

  it.each([false, true])('reviews the actual offer inline and requires one explicit consent click (embedded=%s)', async embedded => {
    const fixture = withDecision();
    const begin = vi.fn(() => new Promise<void>(() => {}));
    const api = makeApi();
    mount(api, { ...fixture.api, begin }, embedded);
    openReview();
    expect(await screen.findByText('Activate Full analytics')).toBeTruthy();
    expect(screen.getByText('Price')).toBeTruthy();
    expect(screen.getByText('Free')).toBeTruthy();
    expect(screen.getByText('Uses 1 pilot credit')).toBeTruthy();
    expect(screen.getByText('2.x')).toBeTruthy();
    expect(screen.getByText('1.x')).toBeTruthy();
    expect(screen.getByText('Included')).toBeTruthy();
    expect(begin).not.toHaveBeenCalled();
    const button = screen.getByRole('button', { name: 'Activate for free' });
    fireEvent.click(button); fireEvent.click(button);
    expect(begin).toHaveBeenCalledExactlyOnceWith('activation.confirm');
    expect(api.redeem).not.toHaveBeenCalled();
    expect((button as HTMLButtonElement).disabled).toBe(true);
    expect(document.getElementById(button.getAttribute('aria-describedby')!)?.textContent).toBe('Confirming activation…');
  });

  it('never equates accepted activation with canonical Full readiness', async () => {
    const fixture = withDecision();
    const readiness = vi.fn().mockResolvedValueOnce(required).mockResolvedValueOnce(required).mockResolvedValue(active);
    mount(makeApi({ readiness }), fixture.api);
    await screen.findByText('Off');
    await act(async () => fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, revision: fixture.api.getState().snapshot!.revision + 1, decision: null,
      decision_status: { operation_id: decision.operation_id, state: 'accepted' }, allowed_actions: [],
      pending_operations: [{ operation_id: decision.operation_id, action: 'activation.review', state: 'accepted', reason: 'none' }] } }));
    expect(await screen.findByText('Checking your activation…')).toBeTruthy();
    expect(screen.queryByText('On')).toBeNull();
    await act(async () => fixture.readiness(active));
    expect(await screen.findByText('On')).toBeTruthy();
    expect(screen.queryByText('Checking your activation…')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Check activation status' })).toBeNull();
  });

  it('offers configured providers and sends the selected provider only after a click', async () => {
    const fixture = desktopFixture();
    fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, authentication: { ...authentication,
      choices: { google: true, 'microsoft-personal': false, telegram: false, tiktok: false, default: true } }, allowed_actions: ['auth.select', 'auth.cancel'] } });
    mount(makeApi(), fixture.api);
    expect(await screen.findByRole('button', { name: 'Continue with Google' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Continue with Microsoft' })).toBeNull();
    expect(fixture.api.begin).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Continue with Google' }));
    await waitFor(() => expect(fixture.api.begin).toHaveBeenCalledExactlyOnceWith('auth.select', { provider: 'google' }));
  });

  it('chooses another account explicitly without authorizing activation', async () => {
    const fixture = withDecision();
    fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, authentication: { ...authentication, state: 'admitted',
      actions: { select: false, cancel: true, open_browser: false, switch_account: true } }, allowed_actions: ['activation.confirm', 'auth.switch', 'auth.cancel'] } });
    mount(makeApi(), fixture.api);
    openReview();
    expect(screen.queryByRole('button', { name: 'Cancel sign-in' })).toBeNull();
    fireEvent.click(await screen.findByRole('button', { name: 'Use a different sign-in for Full analytics' }));
    expect(fixture.api.begin).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Activate for free' })).toBeNull();
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Continue with Google' }));
    fireEvent.click(screen.getByRole('button', { name: 'Back' }));
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Use a different sign-in for Full analytics' }));
    fireEvent.click(screen.getByRole('button', { name: 'Use a different sign-in for Full analytics' }));
    fireEvent.click(screen.getByRole('button', { name: 'Continue with Microsoft' }));
    await waitFor(() => expect(fixture.api.begin).toHaveBeenCalledExactlyOnceWith('auth.switch', { provider: 'microsoft-personal' }));
  });

  it('waits for Chrome without redundant launch or cancellation controls', async () => {
    const fixture = desktopFixture();
    fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, authentication: { ...authentication, state: 'selected',
      actions: { select: false, cancel: true, open_browser: true, switch_account: true } }, allowed_actions: ['auth.switch', 'auth.cancel'] } });
    mount(makeApi(), fixture.api);
    expect(await screen.findByText('Finish signing in in your browser.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Open browser' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Cancel sign-in' })).toBeNull();
    expect(fixture.api.openBrowser).not.toHaveBeenCalled();
    expect(fixture.api.begin).not.toHaveBeenCalled();
  });
  it('keeps pairing and replaced sign-in failures out of the current activation sign-in', async () => {
    const fixture = desktopFixture();
    const child = { operation_id: authentication.browser_operation_id!, action: 'auth.select', state: 'waiting', reason: 'none' };
    const pairing = { ...child, operation_id: '33333333-3333-4333-8333-333333333333', action: 'browser.pair' };
    const snapshot = { ...fixture.api.getState().snapshot!, next_task: 'complete', pending_operations: [pairing, child],
      authentication: { ...authentication, state: 'selected' as const,
        actions: { select: false, cancel: true, open_browser: true, switch_account: false } }, allowed_actions: [] };
    fixture.publish({ snapshot, error: 'browser_unavailable',
      operationError: { operationId: pairing.operation_id, action: pairing.action, reason: 'browser_unavailable' } });
    mount(makeApi(), fixture.api);
    expect(screen.queryByText('The browser action could not be confirmed.')).toBeNull();
    expect(screen.getByText('Finish signing in in your browser.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Open browser' })).toBeNull();

    await act(async () => fixture.publish({ error: 'browser_not_installed', operationError: {
      operationId: '44444444-4444-4444-8444-444444444444', action: child.action, reason: 'browser_not_installed',
    } }));
    expect(screen.queryByText('Install Chrome or Edge to continue.')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Open browser' })).toBeNull();
    await act(async () => fixture.publish({ snapshot: { ...snapshot, pending_operations: [child] },
      pending: pairing.operation_id, pendingAction: pairing.action, error: 'operation_unconfirmed', operationError: null }));
    expect(screen.queryByText('Activation has not been confirmed.')).toBeNull();
    expect(screen.getByText('Finish signing in in your browser.')).toBeTruthy();
    expect(fixture.api.openBrowser).not.toHaveBeenCalled();
    expect(fixture.api.begin).not.toHaveBeenCalled();
  });

  it('shows browser helper feedback only for the current activation sign-in', async () => {
    const fixture = desktopFixture();
    const child = { operation_id: authentication.browser_operation_id!, action: 'auth.select', state: 'waiting', reason: 'none' };
    const notice = { task_id: '33333333-3333-4333-8333-333333333333', admission_generation: '44444444-4444-4444-8444-444444444444',
      operation_id: child.operation_id, reason: 'profile_mismatch' };
    const snapshot = { ...fixture.api.getState().snapshot!, next_task: 'complete', pending_operations: [child],
      authentication: { ...authentication, state: 'selected' as const,
        actions: { select: false, cancel: true, open_browser: true, switch_account: false } }, allowed_actions: [] };
    fixture.publish({ snapshot, browserNotices: [notice] });
    mount(makeApi(), fixture.api);
    expect(screen.getByText('Switch to the browser profile that has the extension.')).toBeTruthy();
    expect(screen.queryByText('Finish signing in in your browser.')).toBeNull();
    const successor = { ...child, operation_id: '55555555-5555-4555-8555-555555555555' };
    await act(async () => fixture.publish({ snapshot: { ...snapshot, pending_operations: [successor],
      authentication: { ...snapshot.authentication, browser_operation_id: successor.operation_id } } }));
    expect(screen.queryByText('Switch to the browser profile that has the extension.')).toBeNull();
    expect(screen.getByText('Finish signing in in your browser.')).toBeTruthy();
    expect(fixture.api.openBrowser).not.toHaveBeenCalled();
    expect(fixture.api.begin).not.toHaveBeenCalled();
  });

  it.each([['browser_unavailable', 'The browser action could not be confirmed.'],
    ['browser_not_installed', 'Install Chrome or Edge to continue.'], ['edge_not_installed', 'Install Edge to continue.']])('shows an asynchronous %s launch failure and retries the same browser operation', async (error, message) => {
    const fixture = desktopFixture();
    const child = { operation_id: authentication.browser_operation_id!, action: 'auth.select', state: 'waiting', reason: 'none' };
    fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, authentication: { ...authentication, state: 'selected',
      actions: { select: false, cancel: true, open_browser: true, switch_account: false } }, allowed_actions: [], pending_operations: [child] } });
    mount(makeApi(), fixture.api);
    expect(await screen.findByText('Finish signing in in your browser.')).toBeTruthy();
    await act(async () => fixture.publish({ operationError: { operationId: child.operation_id, action: child.action, reason: error } }));
    expect(screen.getByText(message)).toBeTruthy();
    expect(screen.queryByText('Finish signing in in your browser.')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Open browser' }));
    await waitFor(() => expect(fixture.api.openBrowser).toHaveBeenCalledExactlyOnceWith(authentication.browser_operation_id));
    expect(fixture.api.begin).not.toHaveBeenCalled();
  });

  it('suppresses stale confirmation and auth controls once accepted', async () => {
    const fixture = withDecision();
    fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, authentication,
      decision_status: { operation_id: decision.operation_id, state: 'accepted' }, allowed_actions: ['activation.confirm', 'auth.select', 'auth.switch', 'auth.cancel'] } });
    mount(makeApi(), fixture.api);
    expect(await screen.findByText('Checking your activation…')).toBeTruthy();
    expect(screen.queryByRole('group', { name: 'Sign-in options' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Activate for free' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Cancel sign-in' })).toBeNull();
    expect(fixture.api.begin).not.toHaveBeenCalled();
  });

  it('retries missing offer preparation through the admitted original browser task', async () => {
    const fixture = desktopFixture();
    fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, authentication: { ...authentication, state: 'admitted',
      actions: { select: false, cancel: false, open_browser: true, switch_account: false } },
      decision_status: { operation_id: decision.operation_id, state: 'awaiting-authentication' }, allowed_actions: [],
      pending_operations: [{ operation_id: decision.operation_id, action: 'activation.review', state: 'accepted', reason: 'none' }] } });
    mount(makeApi(), fixture.api);
    expect(await screen.findByText('The activation offer is unavailable.')).toBeTruthy();
    expect(screen.queryByText('Finish signing in in your browser.')).toBeNull();
    expect(screen.queryByRole('group', { name: 'Sign-in options' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Open browser' }));
    await waitFor(() => expect(fixture.api.openBrowser).toHaveBeenCalledExactlyOnceWith(authentication.browser_operation_id));
    expect(fixture.api.begin).not.toHaveBeenCalled();
  });

  it('ignores a late browser retry failure after the original decision is accepted', async () => {
    const fixture = desktopFixture();
    let reject!: (reason: Error) => void;
    const openBrowser = vi.fn(() => new Promise<void>((_, rejectPromise) => { reject = rejectPromise; }));
    fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, authentication: { ...authentication, state: 'admitted',
      actions: { select: false, cancel: true, open_browser: true, switch_account: false } }, allowed_actions: ['auth.cancel'] } });
    mount(makeApi(), { ...fixture.api, openBrowser });
    fireEvent.click(await screen.findByRole('button', { name: 'Open browser' }));
    await act(async () => fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!,
      decision_status: { operation_id: decision.operation_id, state: 'accepted' } } }));
    await act(async () => reject(new Error('late browser reply')));
    expect(screen.getByText('Checking your activation…')).toBeTruthy();
    expect(screen.queryByText('The browser could not be opened.')).toBeNull();
    expect(openBrowser).toHaveBeenCalledOnce();
  });

  it('keeps optional activation code entry collapsed and validates an explicit paste', async () => {
    const fixture = desktopFixture(); const api = makeApi();
    mount(api, fixture.api);
    const toggle = await screen.findByRole('button', { name: 'Use an activation code' });
    expect(toggle.getAttribute('aria-haspopup')).toBe('dialog');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByLabelText('Activation code')).toBeNull();
    fireEvent.click(toggle);
    const input = screen.getByLabelText('Activation code');
    expect(input.getAttribute('autocomplete')).toBe('off');
    expect(document.activeElement).toBe(input);
    fireEvent.change(input, { target: { value: 'incomplete' } });
    fireEvent.click(screen.getByRole('button', { name: 'Activate', exact: true }));
    expect(screen.getByText('Enter the full activation code.')).toBeTruthy();
    expect(api.redeem).not.toHaveBeenCalled();
    expect(fixture.api.begin).not.toHaveBeenCalled();
  });

  it('preserves the optional code after an uncertain outcome without resubmitting on owner updates', async () => {
    const fixture = desktopFixture();
    const code = 'clr1.' + 'A'.repeat(43);
    const api = makeApi({ redeem: vi.fn().mockRejectedValue(new CapabilityLicenseApiError('Activation couldn’t be confirmed.')) });
    mount(api, fixture.api);
    fireEvent.click(await screen.findByRole('button', { name: 'Use an activation code' }));
    fireEvent.change(screen.getByLabelText('Activation code'), { target: { value: code } });
    fireEvent.click(screen.getByRole('button', { name: 'Activate', exact: true }));
    await screen.findByText('Activation couldn’t be confirmed.');
    await act(async () => fixture.publish());
    expect(api.redeem).toHaveBeenCalledExactlyOnceWith(code, expect.any(AbortSignal));
    expect((screen.getByLabelText('Activation code') as HTMLInputElement).value).toBe(code);
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Use an activation code' }));
    expect((screen.getByLabelText('Activation code') as HTMLInputElement).value).toBe(code);
    expect(fixture.api.begin).not.toHaveBeenCalled();
  });

  it('allows code recovery after accepted activation without starting another exchange', async () => {
    const fixture = withDecision();
    fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, decision: null,
      decision_status: { operation_id: decision.operation_id, state: 'accepted' }, allowed_actions: [],
      pending_operations: [{ operation_id: decision.operation_id, action: 'activation.review', state: 'waiting', reason: 'none' }] } });
    const api = makeApi();
    mount(api, fixture.api);
    expect(await screen.findByText('Checking your activation…')).toBeTruthy();
    const toggle = await screen.findByRole('button', { name: 'Use an activation code' });
    expect(toggle.getAttribute('aria-haspopup')).toBe('dialog');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(api.redeem).not.toHaveBeenCalled();
    fireEvent.click(toggle);
    const code = 'clr1.' + 'A'.repeat(43);
    fireEvent.change(screen.getByLabelText('Activation code'), { target: { value: code } });
    const submit = screen.getByRole('button', { name: 'Activate', exact: true });
    fireEvent.click(submit); fireEvent.click(submit);
    await waitFor(() => expect(api.redeem).toHaveBeenCalledExactlyOnceWith(code, expect.any(AbortSignal)));
    expect(fixture.api.begin).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Activate for free' })).toBeNull();
    expect(screen.queryByText('On')).toBeNull();
  });

  it('waits for canonical readiness after code acceptance and prevents duplicate redemption', async () => {
    const fixture = desktopFixture();
    let accept!: () => void;
    const redeem = vi.fn(() => new Promise<{ state: 'checking' }>(resolve => { accept = () => resolve({ state: 'checking' }); }));
    const readiness = vi.fn().mockResolvedValueOnce(required).mockResolvedValueOnce(required).mockResolvedValue(active);
    mount(makeApi({ redeem, readiness }), fixture.api);
    fireEvent.click(await screen.findByRole('button', { name: 'Use an activation code' }));
    fireEvent.change(screen.getByLabelText('Activation code'), { target: { value: 'clr1.' + 'A'.repeat(43) } });
    const submit = screen.getByRole('button', { name: 'Activate', exact: true });
    fireEvent.click(submit); fireEvent.click(submit);
    expect(redeem).toHaveBeenCalledOnce();
    await act(async () => accept());
    expect(screen.queryByText('On')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Activate', exact: true })).toBeNull();
    expect(screen.getByRole('textbox', { name: 'Activation code' })).toHaveProperty('disabled', true);
    expect(screen.queryByRole('button', { name: 'Check activation status' })).toBeNull();
    await act(async () => fixture.readiness(active));
    expect(await screen.findByText('On')).toBeTruthy();
    expect(screen.queryByLabelText('Activation code')).toBeNull();
    expect(redeem).toHaveBeenCalledOnce();
  });

  it('retires a pending code response on presentation replacement and resumes only the original code', async () => {
    const fixture = desktopFixture();
    let reject!: (reason: Error) => void;
    const redeem = vi.fn().mockImplementationOnce(() => new Promise((_, rejectPromise) => { reject = rejectPromise; }))
      .mockResolvedValue({ state: 'checking' });
    mount(makeApi({ redeem }), fixture.api);
    fireEvent.click(await screen.findByRole('button', { name: 'Use an activation code' }));
    const code = 'clr1.' + 'A'.repeat(43);
    fireEvent.change(screen.getByLabelText('Activation code'), { target: { value: code } });
    fireEvent.click(screen.getByRole('button', { name: 'Activate', exact: true }));
    const signal = redeem.mock.calls[0][1] as AbortSignal;
    await act(async () => fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!,
      generation: '33333333-3333-4333-8333-333333333333' } }));
    expect(signal.aborted).toBe(true);
    await act(async () => reject(new Error('late response')));
    expect((screen.getByLabelText('Activation code') as HTMLInputElement).value).toBe(code);
    expect(redeem).toHaveBeenCalledOnce();
    expect(screen.getByLabelText('Activation code')).toHaveProperty('disabled', true);
    fireEvent.change(screen.getByLabelText('Activation code'), { target: { value: 'clr1.' + 'B'.repeat(43) } });
    expect(screen.getByLabelText('Activation code')).toHaveProperty('value', code);
    fireEvent.click(screen.getByRole('button', { name: 'Resume activation' }));
    await waitFor(() => expect(redeem).toHaveBeenCalledTimes(2));
    expect(redeem).toHaveBeenNthCalledWith(2, code, expect.any(AbortSignal));
  });

  it.each([false, true])('retires code feedback when the displayed creator changes after acceptance=%s', async accepted => {
    const fixture = desktopFixture();
    let accept!: () => void;
    const redeem = vi.fn<CapabilityLicenseApi['redeem']>(() => new Promise<{ state: 'checking' }>(resolve => { accept = () => resolve({ state: 'checking' }); }));
    const api = makeApi({ redeem });
    const view = render(<ThemeProvider theme={theme}><CommercialActivationControls api={api} onboarding={fixture.api} creatorAccountId="creator-account" /></ThemeProvider>);
    fireEvent.click(await screen.findByRole('button', { name: 'Use an activation code' }));
    fireEvent.change(screen.getByLabelText('Activation code'), { target: { value: 'clr1.' + 'A'.repeat(43) } });
    fireEvent.click(screen.getByRole('button', { name: 'Activate', exact: true }));
    if (accepted) await act(async () => accept());
    view.rerender(<ThemeProvider theme={theme}><CommercialActivationControls api={api} onboarding={fixture.api} creatorAccountId="another-creator" /></ThemeProvider>);
    expect((redeem.mock.calls[0][1] as AbortSignal).aborted).toBe(!accepted);
    if (!accepted) await act(async () => accept());
    expect(screen.queryByText('Checking your activation…')).toBeNull();
    expect(redeem).toHaveBeenCalledOnce();
    expect(api.readiness).not.toHaveBeenCalled();
  });

  it('keeps an open code form during readiness loss while disabling new work', async () => {
    const fixture = desktopFixture(), api = makeApi();
    mount(api, fixture.api);
    const review = screen.getByRole('button', { name: 'Review offer' });
    fireEvent.click(await screen.findByRole('button', { name: 'Use an activation code' }));
    const code = 'clr1.' + 'A'.repeat(43);
    fireEvent.change(screen.getByLabelText('Activation code'), { target: { value: code } });
    await act(async () => fixture.publish({ connected: false }));
    expect(screen.getByLabelText('Activation code')).toHaveProperty('value', code);
    expect(review).toHaveProperty('disabled', true);
    expect(screen.getByRole('button', { name: 'Activate', exact: true })).toHaveProperty('disabled', true);
    await act(async () => { fixture.readiness(null); fixture.publish({ connected: true }); });
    expect(screen.getByRole('button', { name: 'Activate', exact: true })).toHaveProperty('disabled', true);
    expect(api.redeem).not.toHaveBeenCalled();
    await act(async () => fixture.readiness(required));
    expect(screen.getByRole('button', { name: 'Activate', exact: true })).toHaveProperty('disabled', false);
    expect(api.redeem).not.toHaveBeenCalled();
  });

  it('renders browser waiting without auto-confirming or offering a code field', async () => {
    const fixture = desktopFixture();
    fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, decision_status: { operation_id: decision.operation_id, state: 'awaiting-authentication' }, allowed_actions: [],
      pending_operations: [{ operation_id: decision.operation_id, action: 'activation.review', state: 'accepted', reason: 'none' }] } });
    mount(makeApi(), fixture.api);
    expect(await screen.findByText('Finish signing in in your browser.')).toBeTruthy();
    expect(fixture.api.begin).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Activate for free' })).toBeNull();
    expect(screen.queryByLabelText('Activation code')).toBeNull();
  });

  it('disables a stale offer during local service interruption', async () => {
    const fixture = withDecision();
    mount(makeApi(), fixture.api);
    await screen.findByText('Off');
    openReview();
    await act(async () => fixture.publish({ connected: false }));
    expect((screen.getByRole('button', { name: 'Activate for free' }) as HTMLButtonElement).disabled).toBe(true);
    expect(document.body.textContent).not.toMatch(/saved data|removed|safe|received|connection|unavailable/i);
    expect(fixture.api.begin).not.toHaveBeenCalled();
  });

  it('keeps an uncertain confirmation explicit across passive revisions', async () => {
    const fixture = withDecision();
    const begin = vi.fn().mockRejectedValue(Error('reply lost'));
    mount(makeApi(), { ...fixture.api, begin });
    openReview();
    fireEvent.click(await screen.findByRole('button', { name: 'Activate for free' }));
    expect(await screen.findByText('Activation could not be confirmed.')).toBeTruthy();
    await act(async () => fixture.publish());
    expect(begin).toHaveBeenCalledOnce();
    expect(screen.queryByText('On')).toBeNull();
    expect(screen.getByText('Activation could not be confirmed.')).toBeTruthy();
    const confirm = screen.getByRole('button', { name: 'Activate for free' });
    expect(confirm).toHaveProperty('disabled', true);
    fireEvent.click(confirm);
    expect(begin).toHaveBeenCalledOnce();
  });

  it('recovers an unavailable owner view without a component request or explicit mutation', async () => {
    const fixture = desktopFixture();
    fixture.readiness(null);
    const api = makeApi();
    mount(api, fixture.api);
    expect(screen.getByText('Activation couldn’t be checked.')).toBeTruthy();
    await act(async () => fixture.readiness(required));
    expect(screen.getByText('Off')).toBeTruthy();
    expect(api.readiness).not.toHaveBeenCalled();
    expect(fixture.api.begin).not.toHaveBeenCalled();
    expect(api.redeem).not.toHaveBeenCalled();
  });

  it('does not poll an unavailable commercial result and observes its later owner update', async () => {
    vi.useFakeTimers();
    const fixture = desktopFixture();
    fixture.readiness({ ...required, commercial_authority: 'unavailable' });
    const api = makeApi();
    mount(api, fixture.api);
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(api.readiness).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    await act(async () => fixture.readiness(active));
    expect(screen.getByText('On')).toBeTruthy();
    expect(fixture.api.begin).not.toHaveBeenCalled();
    expect(api.redeem).not.toHaveBeenCalled();
  });

  it('keeps active authority with blocked analysis distinct from Full-ready', async () => {
    const fixture = desktopFixture();
    fixture.readiness({ ...active, analysis_admission: 'blocked' });
    mount(makeApi(), fixture.api);
    expect(await screen.findByText('New messages aren’t being analyzed')).toBeTruthy();
    expect(screen.getByText('Needs attention')).toBeTruthy();
    expect(screen.queryByText('On')).toBeNull();
  });

  it('opens a newly prepared offer after an explicit review without another click', async () => {
    const fixture = desktopFixture();
    mount(makeApi(), fixture.api);
    fireEvent.click(screen.getByRole('button', { name: 'Review offer' }));
    await waitFor(() => expect(fixture.api.begin).toHaveBeenCalledExactlyOnceWith('activation.review'));
    await act(async () => fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!,
      decision, allowed_actions: ['activation.confirm'] } }));
    expect(screen.getByRole('dialog', { name: 'Activate Full analytics' })).toBeTruthy();
    expect(fixture.api.begin).toHaveBeenCalledOnce();
  });

  it('does not expose or confirm an offer for the previously displayed creator', async () => {
    const fixture = withDecision();
    const api = makeApi();
    const component = (creator: string) => <ThemeProvider theme={theme}><CommercialActivationControls api={api}
      onboarding={fixture.api} creatorAccountId={creator} /></ThemeProvider>;
    const view = render(component('creator-account'));
    openReview();
    expect(screen.getByRole('button', { name: 'Activate for free' })).toBeTruthy();
    view.rerender(component('another-creator'));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.queryByRole('button', { name: 'Review offer' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Activate for free' })).toBeNull();
    await act(async () => fixture.readiness(required, 'another-creator'));
    expect(screen.queryByRole('dialog')).toBeNull();
    await act(async () => fixture.readiness(required, 'creator-account'));
    view.rerender(component('creator-account'));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(fixture.api.begin).not.toHaveBeenCalled();
  });

  it.each(['decision', 'owner'])('rejects an outdated rendered offer after a change of %s', async changed => {
    const fixture = withDecision();
    let current = fixture.api.getState();
    const onboarding = { ...fixture.api, getState: () => current };
    mount(makeApi(), onboarding);
    const review = screen.getByRole('button', { name: 'Review offer' });
    fireEvent.click(review);
    const confirm = screen.getByRole('button', { name: 'Activate for free' });
    current = { ...current, snapshot: { ...current.snapshot!,
      revision: current.snapshot!.revision + 1,
      ...(changed === 'decision' ? { decision: { ...decision, operation_id: '33333333-3333-4333-8333-333333333333' } }
        : { analysis_readiness: { ...current.snapshot!.analysis_readiness, creator_account_id: 'another-creator' } }) } };
    fireEvent.click(confirm);
    expect(fixture.api.begin).not.toHaveBeenCalled();
  });

  it('rejects the old review trigger before the owner change is painted', () => {
    const fixture = withDecision();
    let current = fixture.api.getState();
    mount(makeApi(), { ...fixture.api, getState: () => current });
    const review = screen.getByRole('button', { name: 'Review offer' });
    current = { ...current, snapshot: { ...current.snapshot!,
      analysis_readiness: { ...current.snapshot!.analysis_readiness, creator_account_id: 'another-creator' } } };
    fireEvent.click(review);
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(fixture.api.begin).not.toHaveBeenCalled();
  });

  it('states an unavailable request without prototype recovery or protected identifiers', async () => {
    mount(makeApi(), desktopFixture(false).api, true);
    expect(await screen.findByText('The activation request is unavailable.')).toBeTruthy();
    expect(screen.queryByLabelText('Activation code')).toBeNull();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.body.textContent).not.toMatch(/reference_id|license_id|issuance_id|seat_id|package|organization_id|installation_id|proof|signature|JWS/i);
  });
});

it('blocks competing activation paths while the original desktop command is unconfirmed', async () => {
  const fixture = desktopFixture();
  const api = makeApi();
  mount(api, fixture.api);
  const review = screen.getByRole('button', { name: 'Review offer' });
  fireEvent.click(await screen.findByRole('button', { name: 'Use an activation code' }));
  fireEvent.change(screen.getByLabelText('Activation code'), { target: { value: 'clr1.' + 'A'.repeat(43) } });
  await act(async () => fixture.publish({ pending: '33333333-3333-4333-8333-333333333333',
    pendingAction: 'activation.confirm', error: 'operation_unconfirmed' }));
  expect(screen.getByText('Activation has not been confirmed.')).toBeTruthy();
  expect(review).toHaveProperty('disabled', true);
  expect(screen.getByRole('button', { name: 'Activate', exact: true })).toHaveProperty('disabled', true);
  fireEvent.click(screen.getByRole('button', { name: 'Activate', exact: true }));
  expect(api.redeem).not.toHaveBeenCalled();
  expect(fixture.api.begin).not.toHaveBeenCalled();
  await act(async () => fixture.publish({ pending: null, error: null }));
  expect(screen.getByRole('button', { name: 'Activate', exact: true })).toHaveProperty('disabled', false);
  expect(api.redeem).not.toHaveBeenCalled();
});

it('does not reopen acceptance of the same unconfirmed offer after presentation renewal', async () => {
  const fixture = withDecision();
  const begin = vi.fn().mockRejectedValue(Error('reply lost'));
  mount(makeApi(), { ...fixture.api, begin });
  openReview();
  fireEvent.click(await screen.findByRole('button', { name: 'Activate for free' }));
  await screen.findByText('Activation could not be confirmed.');
  await act(async () => fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!,
    generation: '33333333-3333-4333-8333-333333333333' } }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  openReview();
  expect(screen.getByRole('button', { name: 'Activate for free' })).toHaveProperty('disabled', true);
  fireEvent.click(screen.getByRole('button', { name: 'Activate for free' }));
  expect(begin).toHaveBeenCalledOnce();
});

it('preserves accepted code recovery across disconnect and renewal without resubmitting', async () => {
  const fixture = desktopFixture();
  const api = makeApi();
  mount(api, fixture.api);
  fireEvent.click(await screen.findByRole('button', { name: 'Use an activation code' }));
  const code = 'clr1.' + 'A'.repeat(43);
  fireEvent.change(screen.getByLabelText('Activation code'), { target: { value: code } });
  fireEvent.click(screen.getByRole('button', { name: 'Activate', exact: true }));
  await screen.findByText('Checking your activation…');
  await act(async () => {});
  await act(async () => fixture.publish({ connected: false }));
  await act(async () => fixture.publish({ connected: true, snapshot: { ...fixture.api.getState().snapshot!,
    generation: '33333333-3333-4333-8333-333333333333' } }));
  expect(screen.getByLabelText('Activation code')).toHaveProperty('value', code);
  expect(screen.queryByRole('button', { name: 'Activate', exact: true })).toBeNull();
  expect(screen.getByRole('textbox', { name: 'Activation code' })).toHaveProperty('disabled', true);
  expect(screen.queryByRole('button', { name: 'Resume activation' })).toBeNull();
  expect(api.redeem).toHaveBeenCalledOnce();
  await act(async () => fixture.readiness(active));
  expect(screen.getByText('On')).toBeTruthy();
  expect(screen.queryByLabelText('Activation code')).toBeNull();
});

it('allows only a different code after a definite code refusal', async () => {
  const fixture = desktopFixture();
  const api = makeApi({ redeem: vi.fn().mockRejectedValueOnce(new CapabilityLicenseApiError('This code has expired.', 410, 'refused'))
    .mockResolvedValue({ state: 'checking' }) });
  mount(api, fixture.api);
  fireEvent.click(await screen.findByRole('button', { name: 'Use an activation code' }));
  const input = screen.getByLabelText('Activation code');
  fireEvent.change(input, { target: { value: 'clr1.' + 'A'.repeat(43) } });
  fireEvent.click(screen.getByRole('button', { name: 'Activate', exact: true }));
  await screen.findByText('This code has expired.');
  expect(screen.getByRole('button', { name: 'Activate', exact: true })).toHaveProperty('disabled', true);
  expect(screen.queryByRole('button', { name: 'Resume activation' })).toBeNull();
  expect(input).toHaveProperty('disabled', false);
  fireEvent.change(input, { target: { value: 'clr1.' + 'B'.repeat(43) } });
  fireEvent.click(screen.getByRole('button', { name: 'Activate', exact: true }));
  await waitFor(() => expect(api.redeem).toHaveBeenCalledTimes(2));
  expect(api.redeem).toHaveBeenNthCalledWith(2, 'clr1.' + 'B'.repeat(43), expect.any(AbortSignal));
});

it('never carries an uncertain code into a different creator account', async () => {
  const fixture = desktopFixture();
  const api = makeApi({ redeem: vi.fn().mockRejectedValue(new CapabilityLicenseApiError('Activation couldn’t be confirmed.')) });
  mount(api, fixture.api);
  fireEvent.click(await screen.findByRole('button', { name: 'Use an activation code' }));
  fireEvent.change(screen.getByLabelText('Activation code'), { target: { value: 'clr1.' + 'A'.repeat(43) } });
  fireEvent.click(screen.getByRole('button', { name: 'Activate', exact: true }));
  await screen.findByRole('button', { name: 'Resume activation' });
  await act(async () => fixture.publish({ connected: false }));
  expect(screen.getByRole('button', { name: 'Resume activation' })).toHaveProperty('disabled', true);
  await act(async () => fixture.readiness(required, 'another-creator'));
  await act(async () => fixture.publish({ connected: true }));
  expect(screen.queryByRole('button', { name: 'Resume activation' })).toBeNull();
  expect(screen.queryByLabelText('Activation code')).toBeNull();
  fireEvent.click(await screen.findByRole('button', { name: 'Use an activation code' }));
  expect(screen.getByLabelText('Activation code')).toHaveProperty('value', '');
  expect(api.redeem).toHaveBeenCalledOnce();
});

it('does not promote a separate activation code while a current commercial offer is available', async () => {
  const fixture = withDecision();
  const api = makeApi({ redeem: vi.fn().mockRejectedValue(new CapabilityLicenseApiError('Activation couldn’t be confirmed.')) });
  mount(api, fixture.api);
  expect(await screen.findByRole('button', { name: 'Review offer' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Use an activation code' })).toBeNull();
  expect(screen.queryByRole('dialog')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Review offer' }));
  const dialog = screen.getByRole('dialog');
  expect(within(dialog).queryByLabelText('Activation code')).toBeNull();
  const action = within(dialog).getByRole('button', { name: 'Use an activation code' });
  action.focus();
  fireEvent.click(action);
  const codeDialog = within(await screen.findByRole('dialog', { name: 'Use an activation code' }));
  expect(document.activeElement).toBe(codeDialog.getByLabelText('Activation code'));
  fireEvent.click(codeDialog.getByRole('button', { name: 'Cancel' }));
  const offer = within(await screen.findByRole('dialog', { name: 'Activate Full analytics' }));
  expect(document.activeElement).toBe(offer.getByRole('button', { name: 'Use an activation code' }));
  expect(api.redeem).not.toHaveBeenCalled();
  expect(fixture.api.begin).not.toHaveBeenCalled();
  fireEvent.click(offer.getByRole('button', { name: 'Use an activation code' }));
  const code = 'clr1.' + 'A'.repeat(43);
  fireEvent.change(screen.getByLabelText('Activation code'), { target: { value: code } });
  fireEvent.click(screen.getByRole('button', { name: 'Activate', exact: true }));
  expect(await screen.findByRole('button', { name: 'Resume activation' })).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  expect(offer.getByRole('button', { name: 'Activate for free' })).toHaveProperty('disabled', true);
  fireEvent.click(offer.getByRole('button', { name: 'Use an activation code' }));
  expect(screen.getByLabelText('Activation code')).toHaveProperty('value', code);
  expect(api.redeem).toHaveBeenCalledExactlyOnceWith(code, expect.any(AbortSignal));
  expect(fixture.api.begin).not.toHaveBeenCalled();
});

it('presents a current explicit Full intent only as review, never activation, and remembers dismissal', async () => {
  const fixture = withDecision();
  const api = makeApi();
  const snapshot = fixture.api.getState().snapshot!;
  const intent = { journey_id: snapshot.journey_id, request_id: '77777777-7777-4777-8777-777777777777',
    disclosure_bundle_id: 'b'.repeat(64) };
  const draw = () => render(<ThemeProvider theme={theme}><CommercialActivationControls api={api} onboarding={fixture.api}
    creatorAccountId="creator-account" presentationIntent={intent} /></ThemeProvider>);
  const view = draw();
  expect(await screen.findByRole('dialog', { name: 'Activate Full analytics' })).toBeTruthy();
  expect(fixture.api.begin).not.toHaveBeenCalled();
  expect(api.redeem).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Not now' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  view.unmount();
  draw();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(screen.getByRole('button', { name: 'Review offer' })).toBeTruthy();
  expect(fixture.api.begin).not.toHaveBeenCalled();
});

it('does not prepare an activation or open a new ceremony solely from an unprepared Full intent', async () => {
  const fixture = desktopFixture();
  const intent = { journey_id: fixture.api.getState().snapshot!.journey_id, request_id: '77777777-7777-4777-8777-777777777777',
    disclosure_bundle_id: 'c'.repeat(64) };
  render(<ThemeProvider theme={theme}><CommercialActivationControls api={makeApi()} onboarding={fixture.api}
    creatorAccountId="creator-account" presentationIntent={intent} /></ThemeProvider>);
  expect(await screen.findByRole('button', { name: 'Review offer' })).toBeTruthy();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(fixture.api.begin).not.toHaveBeenCalled();
  expect(fixture.api.openBrowser).not.toHaveBeenCalled();
});

it('offers an explicit fresh review only after the owner permits replacement', async () => {
  const fixture = desktopFixture(false);
  const pending = { operation_id: decision.operation_id, action: 'activation.review', state: 'outcome_unknown', reason: 'operation_unconfirmed' };
  fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, pending_operations: [pending] } });
  mount(makeApi(), fixture.api);
  expect(screen.queryByRole('button', { name: 'Review offer again' })).toBeNull();
  await act(async () => fixture.publish({ snapshot: { ...fixture.api.getState().snapshot!, allowed_actions: ['activation.review'] } }));
  expect(screen.getByText('Activation was not completed.')).toBeTruthy();
  expect(fixture.api.begin).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Review offer again' }));
  expect(fixture.api.begin).toHaveBeenCalledExactlyOnceWith('activation.review');
  expect(fixture.api.openBrowser).not.toHaveBeenCalled();
  expect(screen.queryByRole('button', { name: 'Activate for free' })).toBeNull();
});
