import { watchEngine } from '../src/hooks/watchEngine';
import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { EngineDependencyControls } from '../src/components/EngineDependencyControls';
import { EngineAcquisitionError, type EngineAcquisitionApi, type EngineSelection, type EngineStatus } from '../src/api/engineAcquisition';
import { theme } from '../src/theme';

const idle: EngineStatus = { operation_id: null, state: 'not_requested', installed: false, in_flight: false,
  cancel_requested: false, deadline_reached: false, progress_percent: null, reason: null, hresult: null };
const live: EngineStatus = { ...idle, operation_id: 'b'.repeat(32), state: 'acquiring', in_flight: true };
const recovering: EngineStatus = { ...idle, operation_id: live.operation_id, state: 'recovery_pending', reason: 'optional_recovery_pending' };
const installed: EngineStatus = { ...idle, operation_id: live.operation_id, state: 'installed', installed: true };
const quote = { availability: 'available' as const, explicit_selection: 'module' as const, review_digest: 'a'.repeat(64), engine_package_version: '1.0.42.0',
  expected_complete_package_bytes: 12345, declared_disk: { installed_space_budget_bytes: 4096,
    temporary_space_budget_bytes: 2048, rollback_space_budget_bytes: 0, required_free_space_bytes: 6144 } };
function fixture(initial = idle, selection: EngineSelection = 'module') {
  return { selection, supported: vi.fn(() => true), status: vi.fn().mockResolvedValue(initial), review: vi.fn().mockResolvedValue({ ...quote, explicit_selection: selection }),
    start: vi.fn().mockResolvedValue(live), cancel: vi.fn().mockResolvedValue({ ...live, state: 'cancelling', cancel_requested: true }) };
}
function view(api: EngineAcquisitionApi, account: string | null = 'account-one', selection: EngineSelection = 'module') {
  return <ThemeProvider theme={theme}><EngineDependencyControls api={api} account={account} selection={selection} /></ThemeProvider>;
}
async function review() {
  fireEvent.click(await screen.findByRole('button', { name: /^Install( again)?$/ }));
  return within(await screen.findByRole('dialog', { name: 'Review installation' }));
}
const amount = (value: number) => value === 0 ? '0 MB' : (value < 10_000 ? '<' : '') + new Intl.NumberFormat().format(0.01) + ' MB';
async function reviewClosed() {
  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Review installation' })).toBeNull());
}
async function observeStatus(api: EngineAcquisitionApi) {
  const watch = watchEngine(api, () => {});
  try { await act(async () => { await watch.check(); }); } finally { watch.stop(); }
}
async function checkStatus(api: ReturnType<typeof fixture>, status: EngineStatus) {
  api.status.mockResolvedValue(status);
  await observeStatus(api);
}
afterEach(() => { cleanup(); vi.useRealTimers(); });
describe('shared-device Engine controls', () => {
  it.each(['module', 'preview'] as const)('mount and status checks are passive for %s; review and confirmation are separate', async (selection) => {
    const api = fixture(idle, selection); render(view(api, 'account-one', selection)); await screen.findByText('Installation hasn’t started.');
    expect(api.status).toHaveBeenCalledOnce(); expect(api.review).not.toHaveBeenCalled(); expect(api.start).not.toHaveBeenCalled();
    await observeStatus(api); await waitFor(() => expect(api.status).toHaveBeenCalledTimes(2));
    const dialog = await review();
    expect(dialog.queryByText(/^Setup choice:/)).toBeNull();
    expect(dialog.queryByText('Version: 1.0.42.0')).toBeNull();
    expect(dialog.getByText(`Full download size: ${amount(12345)}`)).toBeTruthy();
    expect(dialog.queryByText(`Space for installed files: ${amount(4096)}`)).toBeNull();
    expect(dialog.queryByText(`Temporary space: ${amount(2048)}`)).toBeNull();
    expect(dialog.queryByText(`Space to restore the previous version: ${amount(0)}`)).toBeNull();
    expect(dialog.getByText(`Free space required: ${amount(6144)}`)).toBeTruthy();
    expect(api.start).not.toHaveBeenCalled();
    fireEvent.click(dialog.getByRole('button', { name: 'Install text analysis' }));
    await waitFor(() => expect(api.start).toHaveBeenCalledWith(quote.review_digest, expect.any(AbortSignal)));
    await reviewClosed();
    expect(await screen.findByText('Windows is installing text analysis.')).toBeTruthy();
    expect(api.review).toHaveBeenCalledOnce(); expect(api.cancel).not.toHaveBeenCalled();
  });
  it.each(['module', 'preview'] as const)('observes a shared operation from %s and cancellation waits for settlement', async (selection) => {
    const api = fixture(live, selection); render(view(api, 'account-one', selection)); await screen.findByText('Windows is installing text analysis.');
    expect(screen.queryByRole('button', { name: /^Install( again)?$/ })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel installation' }));
    await waitFor(() => expect(api.cancel).toHaveBeenCalledWith(live.operation_id, expect.any(AbortSignal)));
    expect(await screen.findByText('Cancelling. This can take a moment.')).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Cancel installation' }) as HTMLButtonElement).disabled).toBe(true);
    expect(api.start).not.toHaveBeenCalled(); expect(api.review).not.toHaveBeenCalled();
  });
  it.each([['checking', 'Checking…'], ['acquiring', 'Installing…']] as const)('announces the installation phase only once for %s', async (state, label) => {
    render(view(fixture({ ...live, state })));
    await screen.findByText(label);
    expect(document.querySelectorAll('[role="status"], [aria-live="polite"]')).toHaveLength(1);
  });
  it('reads a requested cancellation as one while Windows still reports the transfer', async () => {
    const api = fixture({ ...live, cancel_requested: true }); render(view(api));
    expect(await screen.findByText('Cancelling. This can take a moment.')).toBeTruthy();
    expect(screen.queryByText('Windows is installing text analysis.')).toBeNull();
    expect(screen.getByText('Cancelling…')).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Cancel installation' }) as HTMLButtonElement).disabled).toBe(true);
  });
  it('an unavailable quote cannot confirm an installation', async () => {
    const api = fixture(); api.review.mockResolvedValue({ availability: 'unavailable', reason: 'optional_quote_unavailable' });
    render(view(api)); await screen.findByText('Installation hasn’t started.');
    fireEvent.click(screen.getByRole('button', { name: /^Install( again)?$/ }));
    expect(await screen.findByText('Installation isn’t available right now.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Install text analysis' })).toBeNull(); expect(api.start).not.toHaveBeenCalled();
  });
  it('changing account or unmounting discards a late review without cancelling the device operation', async () => {
    const api = fixture(); let resolve!: (value: typeof quote) => void;
    api.review.mockImplementation(() => new Promise((done) => { resolve = done; }));
    const rendered = render(view(api)); await screen.findByText('Installation hasn’t started.');
    fireEvent.click(screen.getByRole('button', { name: /^Install( again)?$/ }));
    const signal = api.review.mock.calls[0]?.[0] as AbortSignal;
    rendered.rerender(view(api, 'account-two'));
    await act(async () => { resolve(quote); });
    expect(signal.aborted).toBe(true); expect(screen.queryByRole('dialog')).toBeNull();
    rendered.unmount(); expect(api.cancel).not.toHaveBeenCalled(); expect(api.start).not.toHaveBeenCalled();
  });
  it('polling an existing operation remains passive across account changes', async () => {
    vi.useFakeTimers(); const api = fixture(live); const rendered = render(view(api));
    await act(async () => { await Promise.resolve(); });
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(api.status.mock.calls.length).toBeGreaterThan(1);
    const oldSignal = api.status.mock.calls.at(-1)?.[0] as AbortSignal;
    rendered.rerender(view(api, 'account-two')); await act(async () => { await Promise.resolve(); });
    expect(oldSignal.aborted).toBe(true);
    rendered.unmount(); const calls = api.status.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(api.status).toHaveBeenCalledTimes(calls); expect(api.start).not.toHaveBeenCalled(); expect(api.cancel).not.toHaveBeenCalled();
  });
  it('recovery and servicing ownership fences never become a retry Start', async () => {
    const api = fixture({ ...idle, state: 'recovery_pending', operation_id: 'b'.repeat(32) });
    render(view(api)); await screen.findByText(/Waiting for Windows to finish setup/);
    expect(screen.queryByRole('button', { name: /^Install( again)?$/ })).toBeNull();
    expect(api.review).not.toHaveBeenCalled(); cleanup();
    const blocked = fixture(); blocked.start.mockRejectedValue(new EngineAcquisitionError('ownership'));
    render(view(blocked)); await screen.findByText('Installation hasn’t started.');
    const dialog = await review(); fireEvent.click(dialog.getByRole('button', { name: 'Install text analysis' }));
    await screen.findByText(/Waiting for Windows to finish setup/);
    await reviewClosed();
    blocked.status.mockResolvedValue({ ...idle, state: 'failed', operation_id: 'c'.repeat(32) });
    await observeStatus(blocked); await waitFor(() => expect(blocked.status).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole('button', { name: /^Install( again)?$/ })).toBeNull();
    expect(blocked.start).toHaveBeenCalledOnce();
  });
  it.each(['module', 'preview'] as const)('clears a %s status ownership warning only after the same operation is verified installed', async (selection) => {
    const api = fixture(recovering, selection); render(view(api, 'account-one', selection));
    await screen.findByText(/Waiting for Windows to finish setup/);
    expect(screen.getByText(/Waiting for Windows to finish setup/)).toBeTruthy();
    await checkStatus(api, installed);
    expect(screen.getByText('Installation complete.')).toBeTruthy();
    expect(screen.queryByText(/Waiting for Windows to finish setup/)).toBeNull();
    expect(screen.queryByRole('button', { name: /^Install( again)?$/ })).toBeNull();
    expect(api.review).not.toHaveBeenCalled(); expect(api.start).not.toHaveBeenCalled(); expect(api.cancel).not.toHaveBeenCalled();
  });
  it('settles a reviewed request after transient recovery without another Start or Cancel', async () => {
    const api = fixture(); api.start.mockResolvedValue(recovering);
    render(view(api)); await screen.findByText('Installation hasn’t started.');
    const dialog = await review(); fireEvent.click(dialog.getByRole('button', { name: 'Install text analysis' }));
    await screen.findByText(/Waiting for Windows to finish setup/); await reviewClosed();
    await checkStatus(api, installed);
    expect(screen.queryByText(/Waiting for Windows to finish setup/)).toBeNull();
    expect(screen.queryByRole('button', { name: /^Install( again)?$/ })).toBeNull();
    expect(api.review).toHaveBeenCalledOnce(); expect(api.start).toHaveBeenCalledOnce(); expect(api.cancel).not.toHaveBeenCalled();
  });
  it.each([
    ['another operation', { ...installed, operation_id: 'd'.repeat(32) }],
    ['no operation', { ...installed, operation_id: null }],
    ['failed operation', { ...idle, operation_id: live.operation_id, state: 'failed' as const }],
    ['unverified installation', { ...installed, installed: false }],
    ['unfinished operation', { ...installed, in_flight: true }],
    ['unresolved reason', { ...installed, reason: 'optional_not_registered' }],
    ['HRESULT', { ...installed, hresult: -1 }],
  ] as const)('preserves a status ownership fence for %s', async (_, next) => {
    const api = fixture(recovering); render(view(api)); await screen.findByText(/Waiting for Windows to finish setup/);
    await checkStatus(api, next);
    expect(screen.queryByRole('button', { name: 'Cancel installation' })).toBeNull();
    expect(screen.getByText(/Waiting for Windows to finish setup/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^Install( again)?$/ })).toBeNull();
    expect(api.start).not.toHaveBeenCalled(); expect(api.cancel).not.toHaveBeenCalled();
  });
  it.each([null, 'd'.repeat(32)])('does not rebind unresolved ownership from operation %s', async (operationId) => {
    const api = fixture({ ...recovering, operation_id: operationId }); render(view(api));
    await screen.findByText(/Waiting for Windows to finish setup/);
    await checkStatus(api, recovering);
    await checkStatus(api, installed);
    expect(screen.getByText(/Waiting for Windows to finish setup/)).toBeTruthy();
    expect(api.review).not.toHaveBeenCalled(); expect(api.start).not.toHaveBeenCalled(); expect(api.cancel).not.toHaveBeenCalled();
  });
  it('does not reuse a failed operation to clear a recovery ownership fence', async () => {
    const api = fixture(recovering); render(view(api)); await screen.findByText(/Waiting for Windows to finish setup/);
    await checkStatus(api, { ...idle, operation_id: live.operation_id, state: 'failed' });
    await checkStatus(api, installed);
    expect(screen.getByText(/Waiting for Windows to finish setup/)).toBeTruthy();
    expect(api.review).not.toHaveBeenCalled(); expect(api.start).not.toHaveBeenCalled(); expect(api.cancel).not.toHaveBeenCalled();
  });
  it.each(['review', 'start', 'cancel'] as const)('keeps an unbound %s ownership error fenced after installed status', async (command) => {
    const api = fixture(command === 'cancel' ? live : idle);
    api[command].mockRejectedValue(new EngineAcquisitionError('ownership'));
    render(view(api));
    if (command === 'cancel') {
      fireEvent.click(await screen.findByRole('button', { name: 'Cancel installation' }));
    } else if (command === 'review') {
      await screen.findByText('Installation hasn’t started.');
      fireEvent.click(screen.getByRole('button', { name: /^Install( again)?$/ }));
    } else {
      await screen.findByText('Installation hasn’t started.');
      const dialog = await review(); fireEvent.click(dialog.getByRole('button', { name: 'Install text analysis' }));
    }
    await screen.findByText(/Waiting for Windows to finish setup/); await reviewClosed();
    await checkStatus(api, recovering);
    await checkStatus(api, installed);
    expect(screen.getByText(/Waiting for Windows to finish setup/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^Install( again)?$/ })).toBeNull();
    expect(api[command]).toHaveBeenCalledOnce();
    if (command !== 'start') expect(api.start).not.toHaveBeenCalled();
    if (command !== 'cancel') expect(api.cancel).not.toHaveBeenCalled();
  });
  it.each(['account', 'api', 'purpose'] as const)('does not settle status ownership across a changed %s', async (change) => {
    const api = fixture(recovering); const rendered = render(view(api));
    await screen.findByText(/Waiting for Windows to finish setup/);
    const replacement = change === 'api' ? fixture(installed) : api;
    const selection = change === 'purpose' ? 'preview' : 'module';
    replacement.selection = selection;
    replacement.status.mockResolvedValue(installed);
    rendered.rerender(view(replacement, change === 'account' ? 'account-two' : 'account-one', selection));
    await waitFor(() => expect(replacement.status).toHaveBeenCalled());
    expect(screen.queryByText('Installation complete.')).toBeNull();
    await checkStatus(replacement, recovering);
    await checkStatus(replacement, installed);
    expect(screen.getByText(/Waiting for Windows to finish setup/)).toBeTruthy();
    expect(replacement.start).not.toHaveBeenCalled(); expect(replacement.cancel).not.toHaveBeenCalled();
  });
  it.each([null, 'c'.repeat(32)])('does not clear an uncertain request with an old or unowned Installed status %s', async (operationId) => {
    const old = { ...idle, state: 'failed' as const, operation_id: 'c'.repeat(32) };
    const api = fixture(old); api.start.mockRejectedValue(new Error('lost response'));
    render(view(api)); await screen.findByText('Windows couldn’t install the files.');
    const dialog = await review(); fireEvent.click(dialog.getByRole('button', { name: 'Install text analysis' }));
    await screen.findByText(/Waiting for Windows to finish setup/); await reviewClosed();
    await checkStatus(api, { ...installed, operation_id: operationId });
    expect(screen.getByText(/Waiting for Windows to finish setup/)).toBeTruthy();
    expect(api.start).toHaveBeenCalledOnce(); expect(api.cancel).not.toHaveBeenCalled();
  });
  it('does not promote the previous failed ticket through recovery to settle an uncertain request', async () => {
    const operationId = 'c'.repeat(32);
    const api = fixture({ ...idle, state: 'failed', operation_id: operationId });
    api.start.mockRejectedValue(new Error('lost response'));
    render(view(api)); await screen.findByText('Windows couldn’t install the files.');
    const dialog = await review(); fireEvent.click(dialog.getByRole('button', { name: 'Install text analysis' }));
    await screen.findByText(/Waiting for Windows to finish setup/); await reviewClosed();
    await checkStatus(api, { ...recovering, operation_id: operationId });
    await checkStatus(api, { ...installed, operation_id: operationId });
    expect(screen.getByText(/Waiting for Windows to finish setup/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^Install( again)?$/ })).toBeNull();
    expect(api.start).toHaveBeenCalledOnce(); expect(api.cancel).not.toHaveBeenCalled();
  });
  it('a stale review requires a fresh explicit review, with no automatic retry', async () => {
    const api = fixture(); api.start.mockRejectedValue(new EngineAcquisitionError('stale_review'));
    render(view(api)); await screen.findByText('Installation hasn’t started.');
    const dialog = await review(); fireEvent.click(dialog.getByRole('button', { name: 'Install text analysis' }));
    await screen.findByText(/Waiting for setup details|Waiting for Windows/);
    await reviewClosed();
    expect(api.review).toHaveBeenCalledOnce(); expect(api.start).toHaveBeenCalledOnce(); expect(screen.queryByRole('dialog')).toBeNull();
  });
  it('a lost Start response is not cleared by an old terminal ticket', async () => {
    const old = { ...idle, state: 'failed' as const, operation_id: 'c'.repeat(32) };
    const api = fixture(old); api.start.mockRejectedValue(new Error('lost response'));
    render(view(api)); await screen.findByText('Windows couldn’t install the files.');
    const dialog = await review(); fireEvent.click(dialog.getByRole('button', { name: 'Install text analysis' }));
    await screen.findByText(/Waiting for Windows to finish setup/);
    await reviewClosed();
    await observeStatus(api); await waitFor(() => expect(api.status).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole('button', { name: /^Install( again)?$/ })).toBeNull();
  });
  it('installed Engine does not enable model data or processing; unsupported browser stays passive', async () => {
    const api = fixture({ ...idle, state: 'installed', installed: true, operation_id: 'b'.repeat(32) });
    render(view(api)); expect(await screen.findByText('Installation complete.')).toBeTruthy();
    expect(api.review).not.toHaveBeenCalled(); cleanup();
    const browser = fixture(); browser.supported.mockReturnValue(false); render(view(browser));
    expect(screen.getByText(/Windows desktop app/)).toBeTruthy(); expect(browser.status).not.toHaveBeenCalled(); expect(browser.start).not.toHaveBeenCalled();
  });
  it('refuses an injected API whose selection differs from the panel', () => {
    const api = fixture(idle, 'preview'); render(view(api));
    expect(screen.getByText(/Setup couldn’t start/)).toBeTruthy();
    expect(api.supported).not.toHaveBeenCalled(); expect(api.status).not.toHaveBeenCalled();
    expect(api.review).not.toHaveBeenCalled(); expect(api.start).not.toHaveBeenCalled(); expect(api.cancel).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: /^Install( again)?$/ })).toBeNull();
  });
  it('refuses a cross-purpose quote from an injected API', async () => {
    const api = fixture(idle, 'preview'); api.review.mockResolvedValue(quote);
    render(view(api, 'account-one', 'preview')); await screen.findByText('Installation hasn’t started.');
    fireEvent.click(screen.getByRole('button', { name: /^Install( again)?$/ }));
    await screen.findByText(/Waiting for setup details|Waiting for Windows/);
    expect(screen.queryByRole('dialog')).toBeNull(); expect(api.start).not.toHaveBeenCalled();
  });
  it.each(['purpose', 'api'] as const)('discards a late review after its %s changes', async (change) => {
    const api = fixture(); let resolve!: (value: typeof quote) => void;
    api.review.mockImplementation(() => new Promise((done) => { resolve = done; }));
    const rendered = render(view(api)); await screen.findByText('Installation hasn’t started.');
    fireEvent.click(screen.getByRole('button', { name: /^Install( again)?$/ }));
    const signal = api.review.mock.calls[0]?.[0] as AbortSignal;
    const selection = change === 'purpose' ? 'preview' : 'module';
    const replacement = fixture(idle, selection); rendered.rerender(view(replacement, 'account-one', selection));
    await act(async () => { resolve(quote); });
    expect(signal.aborted).toBe(true); expect(screen.queryByRole('dialog')).toBeNull();
    expect(replacement.review).not.toHaveBeenCalled(); expect(replacement.start).not.toHaveBeenCalled(); expect(api.cancel).not.toHaveBeenCalled();
    const dialog = await review();
    expect(dialog.queryByText(/^Setup choice:/)).toBeNull();
    expect(api.start).not.toHaveBeenCalled();
  });
  it('changing purpose closes an already displayed review before another Start', async () => {
    const api = fixture(); const rendered = render(view(api)); await screen.findByText('Installation hasn’t started.');
    await review();
    const replacement = fixture(idle, 'preview'); rendered.rerender(view(replacement, 'account-one', 'preview'));
    await reviewClosed(); expect(api.start).not.toHaveBeenCalled(); expect(replacement.start).not.toHaveBeenCalled();
    const dialog = await review(); expect(dialog.getByText(/^Free space required:/)).toBeTruthy();
    expect(replacement.review).toHaveBeenCalledOnce();
  });
  it('does not adopt a late status from the previous API or purpose', async () => {
    const api = fixture(); let resolve!: (value: EngineStatus) => void;
    api.status.mockImplementation(() => new Promise((done) => { resolve = done; }));
    const rendered = render(view(api)); const signal = api.status.mock.calls[0]?.[0] as AbortSignal;
    const replacement = fixture(idle, 'preview'); rendered.rerender(view(replacement, 'account-one', 'preview'));
    await screen.findByText('Installation hasn’t started.');
    await act(async () => { resolve({ ...idle, state: 'installed', installed: true, operation_id: 'b'.repeat(32) }); });
    expect(signal.aborted).toBe(true); expect(screen.queryByText('Installation complete.')).toBeNull();
    expect(replacement.review).not.toHaveBeenCalled(); expect(replacement.start).not.toHaveBeenCalled(); expect(api.cancel).not.toHaveBeenCalled();
  });
  it('preserves a servicing ownership fence when switching setup purpose and API', async () => {
    const api = fixture({ ...idle, state: 'recovery_pending', operation_id: 'b'.repeat(32) });
    const rendered = render(view(api)); await screen.findByText(/Waiting for Windows to finish setup/);
    const replacement = fixture(idle, 'preview'); rendered.rerender(view(replacement, 'account-one', 'preview'));
    await screen.findByText(/Waiting for Windows/);
    expect(screen.queryByRole('button', { name: /^Install( again)?$/ })).toBeNull();
    expect(replacement.review).not.toHaveBeenCalled(); expect(replacement.start).not.toHaveBeenCalled();
  });
  it.each(['account', 'purpose', 'api'] as const)('keeps an unsettled Start fenced when its %s changes', async (change) => {
    const old = { ...idle, state: 'failed' as const, operation_id: 'c'.repeat(32) };
    const api = fixture(old); let resolve!: (value: EngineStatus) => void;
    api.start.mockImplementation(() => new Promise((done) => { resolve = done; }));
    const rendered = render(view(api)); await screen.findByText('Windows couldn’t install the files.');
    const dialog = await review(); fireEvent.click(dialog.getByRole('button', { name: 'Install text analysis' }));
    const signal = api.start.mock.calls[0]?.[1] as AbortSignal;
    const selection = change === 'purpose' ? 'preview' : 'module';
    const replacement = change === 'account' ? api : fixture(old, selection);
    rendered.rerender(view(replacement, change === 'account' ? 'account-two' : 'account-one', selection));
    await act(async () => { resolve(live); });
    expect(signal.aborted).toBe(true); await reviewClosed();
    expect(screen.getByText(/Waiting for Windows/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^Install( again)?$/ })).toBeNull();
    await observeStatus(replacement);
    expect(screen.queryByRole('button', { name: /^Install( again)?$/ })).toBeNull();
    expect(api.start).toHaveBeenCalledOnce(); expect(replacement.cancel).not.toHaveBeenCalled();
    if (replacement !== api) expect(replacement.start).not.toHaveBeenCalled();
  });
});

it('shares one local status read and repairs idle and interrupted acquisition', async () => {
  vi.useFakeTimers();
  const api = fixture();
  render(<>{view(api)}{view(api)}</>);
  await act(async () => {});
  expect(api.status).toHaveBeenCalledOnce();
  api.status.mockResolvedValue(live);
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.getAllByText('Windows is installing text analysis.')).toHaveLength(2);
  expect(api.status).toHaveBeenCalledTimes(2);
  api.status.mockRejectedValueOnce(new Error('interrupted')).mockResolvedValue(installed);
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  expect(screen.getAllByText(/Waiting for setup details/)).toHaveLength(2);
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  expect(screen.getAllByText('Installation complete.')).toHaveLength(2);
  expect(api.status).toHaveBeenCalledTimes(4);
  expect(api.start).not.toHaveBeenCalled();
  expect(api.cancel).not.toHaveBeenCalled();
});

it('checks the replacement on resume and bounds a burst to one local sample', async () => {
  vi.useFakeTimers();
  const api = fixture();
  render(view(api));
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  api.status.mockResolvedValue(live);
  await act(async () => {
    for (let n = 0; n < 1000; n++) window.dispatchEvent(new Event('pageshow'));
  });
  expect(api.status).toHaveBeenCalledTimes(2);
  expect(screen.getByText('Windows is installing text analysis.')).toBeTruthy();
  api.status.mockResolvedValue(installed);
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  expect(screen.getByText('Installation complete.')).toBeTruthy();
  expect(api.status).toHaveBeenCalledTimes(3);
});

it('resolves a lost start on return without another installation', async () => {
  const api = fixture();
  api.start.mockRejectedValue(new Error('reply lost'));
  render(view(api));
  await screen.findByText('Installation hasn\u2019t started.');
  const dialog = await review();
  fireEvent.click(dialog.getByRole('button', { name: 'Install text analysis' }));
  await screen.findByText(/Waiting for Windows to finish setup/);
  api.status.mockResolvedValue(installed);
  await act(async () => { window.dispatchEvent(new Event('focus')); });
  await screen.findByText('Installation complete.', {}, { timeout: 2500 });
  expect(screen.queryByText(/Waiting for Windows to finish setup/)).toBeNull();
  expect(api.start).toHaveBeenCalledOnce();
  expect(api.cancel).not.toHaveBeenCalled();
});

it('discards a passive read that overlaps cancel and still checks the outcome', async () => {
  vi.useFakeTimers();
  const api = fixture(live);
  let release!: (value: EngineStatus) => void;
  api.status.mockResolvedValueOnce(live).mockImplementationOnce(() => new Promise(resolve => { release = resolve; }));
  render(view(api));
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Cancel installation' })); });
  api.status.mockResolvedValue(installed);
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); release(live); });
  expect(screen.queryByText('Windows is installing text analysis.')).toBeNull();
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  expect(screen.getByText('Installation complete.')).toBeTruthy();
  expect(api.cancel).toHaveBeenCalledOnce();
});

it.each(['not_requested', 'checking', 'recovery_pending', 'failed'] as const)('shows a single installation step for %s', async state => {
  const api = fixture({ ...idle, state });
  render(view(api));
  await act(async () => {});
  expect(screen.queryByRole('button', { name: 'Check installation status' })).toBeNull();
  if (state === 'checking' || state === 'recovery_pending') {
    expect(screen.queryAllByRole('button').filter(button => !button.hasAttribute('disabled'))).toHaveLength(0);
    if (state === 'recovery_pending') expect(screen.getByText(/Waiting for Windows to finish setup/)).toBeTruthy();
  } else expect(screen.getByRole('button', { name: state === 'failed' ? 'Install again' : 'Install' })).toBeTruthy();
  expect(api.start).not.toHaveBeenCalled();
});

it('retires a hung passive installation read and ignores its late answer', async () => {
  vi.useFakeTimers();
  const api = fixture(installed), late = Promise.withResolvers<EngineStatus>();
  api.status.mockReturnValueOnce(late.promise);
  const receive = vi.fn();
  const owner = watchEngine(api, receive);
  try {
    await vi.advanceTimersByTimeAsync(12000);
    expect(receive).toHaveBeenLastCalledWith(installed);
    late.resolve(idle);
    await vi.advanceTimersByTimeAsync(0);
    expect(receive).toHaveBeenLastCalledWith(installed);
  } finally { owner.stop(); vi.useRealTimers(); }
});

it.each([
  ['optional_cancelled', 'You cancelled the installation.'],
  ['optional_windows_failed', 'Windows couldn’t install the files.'],
  ['optional_broker_create_failed', 'The installer couldn’t start.'],
])('names the install failure %s', async (reason, copy) => {
  render(view(fixture({ ...idle, state: 'failed', reason })));
  await screen.findByText(copy);
});
