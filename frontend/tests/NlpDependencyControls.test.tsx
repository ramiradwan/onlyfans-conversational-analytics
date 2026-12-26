import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ModelDownloadControls, NlpDependencyControls } from '../src/components/NlpDependencyControls';
import { TextAnalysisExecutionControls } from '../src/components/TextAnalysisExecutionControls';
import type { EngineAcquisitionApi } from '../src/api/engineAcquisition';
import type { NlpDependenciesApi, NlpDependencyCommand, NlpDependencyObservation, NlpDependencyPlan, NlpDependencyResult, NlpDependencyStatus } from '../src/services/nlpDependenciesApi';
import { pendingAcquisition, nlpDependenciesApi, NlpDependenciesHttpError } from '../src/services/nlpDependenciesApi';
import { bridgeTransportStore } from '../src/store/transportStore';
import { useUserStore } from '../src/store/userStore';
import { websocketService } from '../src/services/websocketService';
import type { ReportSample } from '../src/protocol/types';
import { theme } from '../src/theme';

vi.mock('../src/components/TextAnalysisExecutionControls', () => ({ TextAnalysisExecutionControls: vi.fn(() => null) }));

const profile = { profile_id: 'topics-and-mentions', revision: 'one', profile_sha256: 'a'.repeat(64), catalogued: true, installed: false, prepared: false, withdrawn: false, storage_state: 'absent', languages: ['en'], tasks: ['message_topics', 'concept_mentions'], resources: { download_bytes: 2048, installed_bytes: 4096, rollback_bytes: 2048, temporary_bytes: 4096, transition_peak_memory_bytes: 8192, inference_threads: 2 } };
const status: NlpDependencyStatus = { configured: true, profiles: [profile], available_profiles: [], acquisitions: [], selected: null, failure: null, resume_granularity: 'verified_files_current_file_restarts' };
const unavailable: NlpDependencyStatus = { ...status, configured: false, profiles: [], failure: 'nlp_unavailable' };
const quote: NlpDependencyPlan = { operation_id: 'a'.repeat(32), profile_sha256: profile.profile_sha256, declared_full_artifact_download_bytes: 2048, data_download_bytes: 1024, incremental_data_download_bytes: 512, profile_metadata_bytes: 100, installed_bytes: 4096, rollback_bytes: 2048, acquisition_temporary_bytes: 1152, required_free_space_bytes: 6_667_734_902, transition_peak_memory_bytes: 8192, inference_threads: 2 };
const observation: NlpDependencyObservation = { id: 'b'.repeat(32), kind: 'acquire', profile_sha256: profile.profile_sha256, profile_id: profile.profile_id, revision: profile.revision, state: 'running', in_flight: true, verified_files: 2, resume_granularity: status.resume_granularity };
function fixture(initial = status) {
  let current = observation;
  let publish: (value: NlpDependencyStatus) => void = () => {};
  const api = {
    plan(next: NlpDependencyStatus) {
      api.command.mockImplementationOnce(async () => { publish(next); return { operation: quote, status: next }; });
    },
    watch(_account: string, receive: typeof publish, fail: (error: unknown) => void) {
      let active: AbortController | undefined;
      publish = receive;
      async function read() {
        active?.abort();
        const { signal } = active = new AbortController();
        try {
          const value: NlpDependencyStatus = await api.get(signal);
          if (signal.aborted) return;
          receive(value);
          const op = pendingAcquisition(value);
          if (!op) return;
          const next = await api.observe(op.id, signal);
          if (signal.aborted) return;
          const status = next.in_flight ? value : await api.get(signal);
          if (!signal.aborted) receive({ ...status, acquisitions: [{ ...next, profile_sha256: op.profile_sha256 }] });
        } catch (error) { if (!signal.aborted) fail(error); }
      }
      window.addEventListener('focus', read);
      void read();
      return () => { active?.abort(); window.removeEventListener('focus', read); publish = () => {}; };
    },
    get: vi.fn().mockResolvedValue(initial), observe: vi.fn(async (_id: string, _signal?: AbortSignal) => current),
    command: vi.fn(async (input: NlpDependencyCommand, _signal?: AbortSignal): Promise<NlpDependencyResult> => {
      if (input.action === 'pause') current = { ...current, state: 'paused', in_flight: false };
      if (input.action === 'resume') current = { ...current, state: 'running', in_flight: true };
      if (input.action === 'cancel') current = { ...current, state: 'cancelled', in_flight: false, verified_files: 0 };
      if (['acquire', 'pause', 'resume', 'cancel'].includes(input.action)) publish({ ...initial, acquisitions: [current] });
      return { status: initial, operation: input.action === 'plan' ? quote : input.action === 'acquire' ? observation.id : null };
    }),
  };
  return api;
}
function view(api: NlpDependenciesApi, account = 'account-one', engineApi?: EngineAcquisitionApi) {
  return <ThemeProvider theme={theme}><NlpDependencyControls api={api} engineApi={engineApi} creatorAccountId={account} /></ThemeProvider>;
}
beforeEach(() => { useUserStore.getState().actions.setUserRole('creator-ceo'); bridgeTransportStore.bindAccount('account-one'); });
afterEach(() => { cleanup(); bridgeTransportStore.reset(); useUserStore.getState().actions.setUserRole(null); });
async function review() { fireEvent.click(await screen.findByRole('button', { name: 'Download' })); await screen.findByRole('dialog', { name: 'Review download costs' }); }
function feedbackRegion() {
  const node = document.querySelector('[data-reserved-region="dependency-feedback"]');
  if (!(node instanceof HTMLElement)) throw new Error('Dependency feedback is missing');
  return node;
}
async function readFeedback(text: string | RegExp) {
  fireEvent.click(within(feedbackRegion()).getByRole('button', { name: 'Show details' }));
  const dialog = await screen.findByRole('dialog', { name: 'Details' });
  expect(within(dialog).getByText(text)).toBeTruthy();
  fireEvent.click(within(dialog).getByRole('button', { name: 'Close' }));
  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Details' })).toBeNull());
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}
function connect(suffix = '1') {
  bridgeTransportStore.acceptSession({ connection_id: `10000000-0000-4000-8000-00000000000${suffix}`,
    bridge_session_id: `20000000-0000-4000-8000-00000000000${suffix}`, creator_account_id: 'account-one',
    negotiated_protocol_version: '2', server_version: 'example' });
}
describe('NlpDependencyControls', () => {
  it('only names Set up report where that action is present', async () => {
    const installed = { ...profile, installed: true };
    const api = fixture({ ...status, profiles: [installed] });
    render(<ThemeProvider theme={theme}><ModelDownloadControls account="account-one" api={api} preferredProfile={profile.profile_sha256} /></ThemeProvider>);
    await screen.findByText('Download complete.');
    expect(screen.getByText('Your report uses this download.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Set up report' })).toHaveProperty('disabled', false);
    expect(screen.queryByText('Ready.')).toBeNull();
    expect(screen.queryByText('Your report needs a download first.')).toBeNull();
  });

  it('reviews only the release-selected model on the recurring mentions page and leaves other downloads alone', async () => {
    const other = { ...profile, profile_id: 'other-profile', profile_sha256: 'c'.repeat(64) };
    const api = fixture({ ...status, profiles: [other, profile], acquisitions: [{ ...observation, profile_sha256: other.profile_sha256 }] });
    render(<ThemeProvider theme={theme}><ModelDownloadControls account="account-one" api={api} preferredProfile={profile.profile_sha256} /></ThemeProvider>);
    const reviewButton = await screen.findByRole('button', { name: 'Download' });
    expect(screen.queryByText('other-profile · one')).toBeNull();
    expect(api.observe).toHaveBeenCalledWith(observation.id, expect.any(AbortSignal)); expect(api.command).not.toHaveBeenCalled();
    fireEvent.click(reviewButton);
    const modal = await screen.findByRole('dialog', { name: 'Review download costs' });
    expect(api.command.mock.calls.map(([cmd]) => cmd)).toEqual([{ action: 'plan', profile_id: profile.profile_id, revision: profile.revision }]);
    expect(within(modal).getByRole('button', { name: 'Download reviewed files' })).toBeTruthy();
    fireEvent.click(within(modal).getByRole('button', { name: 'Back' }));
    expect(api.command).toHaveBeenCalledOnce();
  });
  it.each([
    [new NlpDependenciesHttpError(401), /Sign in again/],
    [new NlpDependenciesHttpError(403), /Text analysis isn’t enabled/],
    [new Error('untrusted failure'), /Waiting for download details/],
  ] as const)('marks failed progress reads stale and recovers only by reading status (%s)', async (failure, guidance) => {
    const prepared = { ...status, profiles: [{ ...profile, installed: true, prepared: true }], acquisitions: [observation] };
    const api = fixture(prepared), pending = deferred<NlpDependencyObservation>();
    api.observe.mockReturnValueOnce(pending.promise);
    render(view(api));
    await screen.findByText('Downloading.');
    await waitFor(() => expect(api.observe).toHaveBeenCalledTimes(1));
    await act(async () => pending.reject(failure));
    expect(screen.queryByText('Downloading.')).toBeNull();
    if (!(failure instanceof NlpDependenciesHttpError)) expect(screen.getByText('Waiting for download details…')).toBeTruthy();
    expect(screen.queryByText('Ready.')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Pause' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Cancel download' })).toBeNull();
    if (failure instanceof NlpDependenciesHttpError && failure.status === 401) {
      const signIn = screen.getByRole('link', { name: 'Sign in again' });
      expect(signIn).toBeInstanceOf(HTMLAnchorElement);
      expect(signIn.getAttribute('href')).toBe('/');
      expect(signIn.getAttribute('target')).toBeNull();
    } else expect(screen.queryByRole('link', { name: 'Sign in again' })).toBeNull();
    if (failure instanceof NlpDependenciesHttpError) await readFeedback(guidance);
    else expect(screen.getByText(guidance)).toBeTruthy();
    expect(api.observe).toHaveBeenCalledTimes(1);
    api.get.mockResolvedValueOnce({ ...prepared, acquisitions: [{ ...observation, verified_files: 9 }] });
    api.observe.mockResolvedValue({ ...observation, verified_files: 9 });
    fireEvent.focus(window);
    await screen.findByText('Downloading.');
    expect(screen.queryByText(/We couldn’t check the download/)).toBeNull();
    expect(screen.queryByRole('link', { name: 'Sign in again' })).toBeNull();
    expect(api.command).not.toHaveBeenCalled();
  });
  it.each(['success', 'failure'] as const)('discards an initial read that returns after a newer status check (%s)', async (result) => {
    const api = fixture(), initial = deferred<NlpDependencyStatus>();
    api.get.mockReturnValueOnce(initial.promise);
    render(view(api));
    api.get.mockResolvedValueOnce({ ...status, profiles: [{ ...profile, installed: true, prepared: true }] });
    fireEvent.focus(window);
    await screen.findByText('Ready.');
    await act(async () => { if (result === 'success') initial.resolve(unavailable); else initial.reject(new NlpDependenciesHttpError(401)); });
    expect(screen.getByText('Ready.')).toBeTruthy();
    expect(document.querySelector('[data-reserved-region="dependency-feedback"] [role="alert"]')).toBeNull();
    expect(api.command).not.toHaveBeenCalled();
  });
  it.each(['success', 'failure'] as const)('supersedes a pending progress read when checking status (%s)', async (result) => {
    const api = fixture({ ...status, acquisitions: [observation] });
    const pending = deferred<NlpDependencyObservation>(), refreshed = deferred<NlpDependencyStatus>();
    api.observe.mockReturnValueOnce(pending.promise);
    render(view(api));
    await screen.findByText('Downloading.');
    await waitFor(() => expect(api.observe).toHaveBeenCalledTimes(1));
    const signal = api.observe.mock.calls[0][1];
    api.get.mockReturnValueOnce(refreshed.promise);
    fireEvent.focus(window);
    expect(signal?.aborted).toBe(true);
    await act(async () => { if (result === 'success') pending.resolve({ ...observation, verified_files: 3 }); else pending.reject(new NlpDependenciesHttpError(401)); });
    await act(async () => refreshed.resolve({ ...status, profiles: [{ ...profile, installed: true, prepared: true }] }));
    expect(screen.getByText('Ready.')).toBeTruthy();
    expect(screen.queryByText(/verified files/)).toBeNull();
    expect(document.querySelector('[data-reserved-region="dependency-feedback"] [role="alert"]')).toBeNull();
    expect(api.command).not.toHaveBeenCalled();
  });
  it('stops polling after a failed status check and ignores the canceled progress response', async () => {
    const api = fixture({ ...status, acquisitions: [observation] }), pending = deferred<NlpDependencyObservation>();
    api.observe.mockReturnValueOnce(pending.promise);
    render(view(api));
    await screen.findByText('Downloading.');
    await waitFor(() => expect(api.observe).toHaveBeenCalledTimes(1));
    const signal = api.observe.mock.calls[0][1];
    api.get.mockRejectedValueOnce(new NlpDependenciesHttpError(403));
    fireEvent.focus(window);
    await waitFor(() => expect(within(feedbackRegion()).getByRole('alert')).toBeTruthy());
    expect(signal?.aborted).toBe(true);
    await act(async () => pending.resolve({ ...observation, verified_files: 9 }));
    await readFeedback(/Text analysis isn’t enabled/);
    expect(screen.queryByRole('button', { name: 'Cancel download' })).toBeNull();
    expect(api.observe).toHaveBeenCalledTimes(1);
    expect(api.command).not.toHaveBeenCalled();
  });
  it('marks completion and readiness unknown when the terminal status refresh fails', async () => {
    const prepared = { ...status, profiles: [{ ...profile, installed: true, prepared: true }], acquisitions: [observation] };
    const api = fixture(prepared);
    api.observe.mockResolvedValue({ ...observation, state: 'complete', in_flight: false, verified_files: 9 });
    api.get.mockResolvedValueOnce(prepared).mockRejectedValueOnce(new Error('status unavailable'));
    render(view(api));
    await screen.findByText('Waiting for download details…');
    expect(screen.queryByText(/Download complete/)).toBeNull();
    expect(screen.queryByText('Ready.')).toBeNull();
    api.get.mockResolvedValueOnce({ ...prepared, acquisitions: [{ ...observation, state: 'complete', in_flight: false, verified_files: 9 }] });
    fireEvent.focus(window);
    await screen.findByText('Ready.');
    expect(screen.queryByText(/We couldn’t check the download/)).toBeNull();
    expect(api.observe).toHaveBeenCalledTimes(1);
    expect(api.command).not.toHaveBeenCalled();
  });
  it.each(['review', 'removal'] as const)('closes an open %s dialog when progress can no longer be verified', async (dialog) => {
    const api = fixture({ ...status, profiles: [{ ...profile, installed: dialog === 'removal', prepared: dialog === 'removal' },
      { ...profile, profile_sha256: 'c'.repeat(64) }], acquisitions: [{ ...observation, profile_sha256: 'c'.repeat(64) }] });
    const pending = deferred<NlpDependencyObservation>();
    api.observe.mockReturnValue(pending.promise);
    render(view(api));
    await screen.findByText('Downloading.');
    if (dialog === 'review') await review();
    else fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    expect(screen.getByRole('dialog')).toBeTruthy();
    await act(async () => pending.reject(new NlpDependenciesHttpError(401)));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.queryByRole('button', { name: 'Cancel download' })).toBeNull();
    expect(api.command.mock.calls.map(([input]) => input.action)).toEqual(dialog === 'review' ? ['plan'] : []);
  });
  it.each(['account', 'session'] as const)('discards a canceled progress failure after a %s change', async (change) => {
    connect();
    const api = fixture({ ...status, acquisitions: [observation] }), pending = deferred<NlpDependencyObservation>();
    api.observe.mockReturnValueOnce(pending.promise);
    const rendered = render(view(api));
    await screen.findByText('Downloading.');
    await waitFor(() => expect(api.observe).toHaveBeenCalledTimes(1));
    const signal = api.observe.mock.calls[0][1];
    api.get.mockResolvedValue({ ...status, profiles: [{ ...profile, installed: true, prepared: true }] });
    act(() => { if (change === 'account') bridgeTransportStore.bindAccount('account-two'); else connect('2'); });
    if (change === 'account') rendered.rerender(view(api, 'account-two'));
    await screen.findByText('Ready.');
    await act(async () => pending.reject(new NlpDependenciesHttpError(401)));
    expect(signal?.aborted).toBe(true);
    expect(screen.getByText('Ready.')).toBeTruthy();
    expect(document.querySelector('[data-reserved-region="dependency-feedback"] [role="alert"]')).toBeNull();
    expect(screen.queryByText(/We couldn’t check the download/)).toBeNull();
    expect(api.command).not.toHaveBeenCalled();
  });
  it('keeps text analysis offered through a failed reconnect read and hides it only after a completed one', async () => {
    connect();
    const api = fixture(), report = vi.fn();
    const failure = async () => within(await screen.findByRole('region', { name: 'Optional text analysis' })).findAllByText('Needs attention');
    api.get.mockRejectedValueOnce(new Error('status unavailable'));
    render(<ThemeProvider theme={theme}><NlpDependencyControls api={api} creatorAccountId="account-one" onAvailabilityChange={report} /></ThemeProvider>);
    // Control: a failed first read leaves text analysis hidden, as it was before any read.
    await failure();
    expect(report).not.toHaveBeenCalledWith(true);
    fireEvent.focus(window);
    await waitFor(() => expect(report).toHaveBeenLastCalledWith(true));
    api.get.mockRejectedValueOnce(new Error('status unavailable'));
    act(() => connect('2'));
    await waitFor(() => expect(api.get).toHaveBeenCalledTimes(3));
    expect(await within(screen.getByRole('region', { name: 'Optional text analysis' })).findByText('Unavailable')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Optional text analysis options' })).toBeTruthy();
    expect(report).toHaveBeenLastCalledWith(true);
    api.get.mockResolvedValueOnce(unavailable);
    fireEvent.focus(window);
    await waitFor(() => expect(report).toHaveBeenLastCalledWith(false));
  });
  it.each(['command', 'status'] as const)('resets pending %s state when the API client changes', async (request) => {
    const api = fixture(), command = deferred<NlpDependencyResult>(), read = deferred<NlpDependencyStatus>();
    if (request === 'command') api.command.mockReturnValueOnce(command.promise);
    else api.get.mockResolvedValueOnce(status).mockReturnValueOnce(read.promise);
    const rendered = render(view(api));
    await screen.findByRole('button', { name: 'Download' });
    if (request === 'command') fireEvent.click(screen.getByRole('button', { name: 'Download' }));
    else fireEvent.focus(window);
    const signal = request === 'command' ? api.command.mock.calls[0][1] : api.get.mock.calls[1][0];
    const replacement = fixture({ ...status, profiles: [{ ...profile, installed: true, prepared: true }] });
    rendered.rerender(view(replacement));
    await screen.findByText('Ready.');
    expect(signal?.aborted).toBe(true);
    expect(screen.getByRole('button', { name: 'Remove' })).toHaveProperty('disabled', false);
    await act(async () => { if (request === 'command') command.resolve({ operation: quote, status }); else read.reject(new NlpDependenciesHttpError(401)); });
    expect(screen.getByText('Ready.')).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.querySelector('[data-reserved-region="dependency-feedback"] [role="alert"]')).toBeNull();
    expect(replacement.command).not.toHaveBeenCalled();
  });
  it('reserves compact feedback from loading through combined failure and recovery', async () => {
    const api = fixture(), initial = deferred<NlpDependencyStatus>(), refreshed = deferred<NlpDependencyStatus>();
    api.get.mockReturnValueOnce(initial.promise);
    render(view(api));
    const region = feedbackRegion(), wrapper = region.parentElement, classes = region.className;
    expect(within(region).getByRole('status').textContent).toBe('Checking…');
    expect(document.querySelector('[data-journey-state="textanalysis.unavailable"]')).toBeNull();
    await readFeedback('Checking text analysis availability…');
    await act(async () => initial.reject(new Error('untrusted failure')));
    expect(feedbackRegion()).toBe(region);
    expect(feedbackRegion().parentElement).toBe(wrapper);
    expect(within(region).getByRole('alert').textContent).toBe('Needs attention');
    expect(document.querySelector('[data-journey-state="textanalysis.unavailable"]')).toBe(wrapper);
    await readFeedback('Waiting for download details…');
    expect(screen.queryByText('untrusted failure')).toBeNull();
    api.get.mockReturnValueOnce(refreshed.promise);
    fireEvent.focus(window);
    expect(feedbackRegion()).toBe(region);
    expect(feedbackRegion().parentElement).toBe(wrapper);
    expect(feedbackRegion().className).toBe(classes);
    await readFeedback('Waiting for download details…');
    await act(async () => refreshed.resolve(status));
    await screen.findByRole('button', { name: 'Download' });
    expect(region.isConnected).toBe(false);
    expect(api.command).not.toHaveBeenCalled();
  });
  it.each(['disconnect', 'session'] as const)('aborts a pending review and discards its late result after %s', async (change) => {
    connect();
    const api = fixture(), pending = deferred<NlpDependencyResult>();
    api.command.mockReturnValueOnce(pending.promise);
    render(view(api));
    fireEvent.click(await screen.findByRole('button', { name: 'Download' }));
    const signal = api.command.mock.calls[0][1];
    api.get.mockResolvedValue(unavailable);
    act(() => { if (change === 'disconnect') bridgeTransportStore.markDisconnected(); else connect('2'); });
    await act(async () => pending.resolve({ operation: quote, status }));
    expect(signal?.aborted).toBe(true);
    expect(screen.queryByRole('dialog', { name: 'Review download costs' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Download' })).toBeNull();
    await readFeedback(/Text analysis isn’t set up/);
    expect(api.command).toHaveBeenCalledTimes(1);
  });
  it('clears expanded failure feedback when the connection changes', async () => {
    connect();
    const api = fixture(); api.get.mockRejectedValueOnce(new Error('untrusted failure'));
    render(view(api));
    await waitFor(() => expect(within(feedbackRegion()).getByRole('alert').textContent).toBe('Needs attention'));
    fireEvent.click(within(feedbackRegion()).getByRole('button', { name: 'Show details' }));
    const dialog = await screen.findByRole('dialog', { name: 'Details' });
    expect(dialog.textContent).toContain('Waiting for download details…');
    api.get.mockResolvedValue(unavailable);
    act(() => bridgeTransportStore.markDisconnected());
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Details' })).toBeNull());
    await readFeedback('Text analysis isn’t set up on this computer.');
    expect(api.command).not.toHaveBeenCalled();
  });
  it('keeps shared Engine review separate when no qualified profile service is configured', async () => {
    const api = fixture(unavailable);
    const idle = { operation_id: null, state: 'not_requested' as const, installed: false, in_flight: false,
      cancel_requested: false, deadline_reached: false, progress_percent: null, reason: null, hresult: null };
    const engineApi = { selection: 'module' as const, supported: () => true, status: vi.fn().mockResolvedValue(idle),
      review: vi.fn().mockResolvedValue({ availability: 'unavailable', reason: 'optional_quote_unavailable' }),
      start: vi.fn(), cancel: vi.fn() };
    render(view(api, 'account-one', engineApi));
    expect(await screen.findByText('Installation hasn’t started.')).toBeTruthy();
    await waitFor(() => expect(document.querySelector('[data-journey-state="textanalysis.unavailable"]')).toBeTruthy());
    await readFeedback(/Text analysis isn’t set up/);
    fireEvent.click(screen.getByRole('button', { name: 'Install' }));
    expect(await screen.findByText('Installation isn’t available right now.')).toBeTruthy();
    expect(engineApi.review).toHaveBeenCalledOnce(); expect(engineApi.start).not.toHaveBeenCalled();
    expect(api.command).not.toHaveBeenCalled();
  });

  it('uses fresh plan metadata when the cached profile has no support or resource metadata', async () => {
    const cached = { ...profile, languages: null, tasks: null, resources: null };
    const api = fixture({ ...status, profiles: [cached] });
    api.plan(status);
    render(view(api));
    expect(await screen.findByText('Text analysis')).toBeTruthy();
    await review();
    const dialog = within(screen.getByRole('dialog', { name: 'Review download costs' }));
    expect(dialog.getByText('English')).toBeTruthy();
    expect(dialog.getByText('Message topics and Exact mentions')).toBeTruthy();
    expect((dialog.getByRole('button', { name: 'Download reviewed files' }) as HTMLButtonElement).disabled).toBe(false);
    expect(api.command.mock.calls.map(([input]) => input.action)).toEqual(['plan']);
  });
  it('discloses every supported language and task from the matching response profile', async () => {
    const fresh = { ...profile, languages: ['en', 'fi', 'sv'] };
    const api = fixture(); api.plan({ ...status, profiles: [fresh] });
    render(view(api)); await review();
    const dialog = within(screen.getByRole('dialog', { name: 'Review download costs' }));
    expect(dialog.getByText('English, Finnish, Swedish')).toBeTruthy();
    expect(dialog.getByText('Message topics and Exact mentions')).toBeTruthy();
    // The full-profile total stays labelled as a declared budget.
    expect(dialog.getByText(/Maximum download:/)).toBeTruthy();
    expect(api.command.mock.calls.map(([input]) => input.action)).toEqual(['plan']);
  });
  it.each([
    ['message_topics', 'Message topics'],
    ['concept_mentions', 'Exact mentions'],
  ])('accepts a fresh profile supporting only %s', async (task, label) => {
    const fresh = { ...profile, tasks: [task] };
    const api = fixture(); api.plan({ ...status, profiles: [fresh] });
    render(view(api)); await review();
    const dialog = within(screen.getByRole('dialog', { name: 'Review download costs' }));
    expect(dialog.getByText(`${label}`)).toBeTruthy();
    expect(dialog.getByText('English')).toBeTruthy();
    fireEvent.click(dialog.getByRole('button', { name: 'Download reviewed files' }));
    await waitFor(() => expect(api.command).toHaveBeenCalledWith({ action: 'acquire', profile_id: profile.profile_id, revision: profile.revision, operation_id: quote.operation_id }, expect.any(AbortSignal)));
  });
  it.each<[string, NlpDependencyStatus['profiles']]>([
    ['missing profile', []],
    ['changed digest', [{ ...profile, profile_sha256: 'c'.repeat(64) }]],
    ['changed identity', [{ ...profile, revision: 'two' }]],
    ['duplicate identity', [profile, profile]],
    ['conflicting digest identity', [profile, { ...profile, revision: 'two' }]],
    ['missing languages', [{ ...profile, languages: null }]],
    ['missing tasks', [{ ...profile, tasks: null }]],
    ['empty tasks', [{ ...profile, tasks: [] }]],
    ['duplicate tasks', [{ ...profile, tasks: ['message_topics', 'message_topics'] }]],
    ['unknown task', [{ ...profile, tasks: ['message_topics', 'unknown'] }]],
    ['missing resources', [{ ...profile, resources: null }]],
    ['mismatched resources', [{ ...profile, resources: { ...profile.resources, installed_bytes: 4097 } }]],
    ['withdrawn profile', [{ ...profile, withdrawn: true }]],
    ['uncatalogued profile', [{ ...profile, catalogued: false }]],
  ])('refuses download review with %s in the fresh response', async (_name, profiles) => {
    const api = fixture(); api.command.mockResolvedValueOnce({ operation: quote, status: { ...status, profiles: [...profiles] } });
    render(view(api));
    fireEvent.click(await screen.findByRole('button', { name: 'Download' }));
    await screen.findByText('Waiting for download details…');
    expect(screen.queryByRole('button', { name: 'Download' })).toBeNull();
    expect(screen.queryByRole('dialog', { name: 'Review download costs' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Download reviewed files' })).toBeNull();
    expect(api.command.mock.calls.map(([input]) => input.action)).toEqual(['plan']);
  });
  it('does not claim verified language or task support from unapproved or incomplete cached metadata', async () => {
    const api = fixture({ ...status, profiles: [{ ...profile, catalogued: false }, { ...profile, profile_sha256: 'd'.repeat(64), resources: null }] });
    render(view(api));
    expect(await screen.findAllByText(/^Text analysis [12]$/)).toHaveLength(2);
    expect(screen.queryByText(/Message topics|Exact mentions/)).toBeNull();
    expect(screen.queryByText(/^Supported languages:/)).toBeNull();
    expect(screen.queryByText(/^Supported tasks:/)).toBeNull();
    expect(api.command).not.toHaveBeenCalled();
  });
  it.each([
    { ...quote, profile_sha256: 'c'.repeat(64) },
    { ...quote, incremental_data_download_bytes: quote.data_download_bytes + 1 },
    { ...quote, data_download_bytes: quote.declared_full_artifact_download_bytes + 1 },
    { ...quote, acquisition_temporary_bytes: profile.resources.temporary_bytes + 1 },
    { ...quote, required_free_space_bytes: quote.acquisition_temporary_bytes - 1 },
    { ...quote, profile_metadata_bytes: 0 },
  ])('refuses an incoherent returned plan %#', async (operation) => {
    const api = fixture(); api.command.mockResolvedValueOnce({ operation, status });
    render(view(api)); fireEvent.click(await screen.findByRole('button', { name: 'Download' }));
    await screen.findByText('Waiting for download details…');
    expect(screen.queryByRole('button', { name: 'Download' })).toBeNull();
    expect(screen.queryByRole('dialog', { name: 'Review download costs' })).toBeNull();
    expect(api.command.mock.calls.map(([input]) => input.action)).toEqual(['plan']);
  });
  it('disables an open review if a later status withdraws its profile', async () => {
    const api = fixture(); render(view(api)); await review();
    api.get.mockResolvedValue({ ...status, profiles: [{ ...profile, withdrawn: true }] });
    fireEvent.focus(window);
    await waitFor(() => expect((screen.getByRole('button', { name: 'Download reviewed files' }) as HTMLButtonElement).disabled).toBe(true));
    expect(api.command.mock.calls.map(([input]) => input.action)).toEqual(['plan']);
  });
  it('preserves the unavailable baseline without automatic setup actions', async () => {
    const api = fixture(unavailable); render(view(api));
    await waitFor(() => expect(document.querySelector('[data-journey-state="textanalysis.unavailable"]')).toBeTruthy());
    await readFeedback(/Text analysis isn’t set up/);
    expect(screen.getByText('Find topics and mentions in your messages.')).toBeTruthy();
    expect(api.get).toHaveBeenCalledTimes(1); expect(api.command).not.toHaveBeenCalled(); expect(api.observe).not.toHaveBeenCalled();
    fireEvent.focus(window);
    await waitFor(() => expect(api.get).toHaveBeenCalledTimes(2));
    expect(api.command).not.toHaveBeenCalled();
  });
  it('requires exact cost review before acquiring files', async () => {
    const api = fixture(); render(view(api)); await review();
    const number = new Intl.NumberFormat();
    expect(screen.queryByText(/Estimated temporary space for analysis files/)).toBeNull();
    for (const label of ['Download now', 'Installed size', 'Rollback space', 'Peak memory during transition']) {
      expect(screen.getByText(`${label}: <${number.format(0.01)} MB`)).toBeTruthy();
    }
    expect(screen.getByText(`Minimum free space to start: ${number.format(6.67)} GB`)).toBeTruthy();
    expect(api.command.mock.calls.map(([input]) => input.action)).toEqual(['plan']);
    fireEvent.click(screen.getByRole('button', { name: 'Download reviewed files' }));
    await waitFor(() => expect(api.command).toHaveBeenCalledWith({ action: 'acquire', profile_id: profile.profile_id, revision: profile.revision, operation_id: quote.operation_id }, expect.any(AbortSignal)));
    expect(await screen.findByText('Downloading.')).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByRole('button', { name: 'Optional text analysis options' })).toBeTruthy();
  });
  it('keeps an earlier plan usable when the starting space was not quoted', async () => {
    const earlier = { ...quote };
    delete earlier.required_free_space_bytes;
    const api = fixture();
    api.command.mockResolvedValueOnce({ operation: earlier, status });
    render(view(api)); await review();
    expect(screen.queryByText(/Minimum free space to start/)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Download reviewed files' }));
    await waitFor(() => expect(api.command.mock.calls.map(([input]) => input.action)).toEqual(['plan', 'acquire']));
  });
  it('keeps download pause resume and cancellation distinct from processing controls', async () => {
    const api = fixture({ ...status, selected: { profile_id: profile.profile_id, revision: profile.revision, profile_sha256: profile.profile_sha256, mode: 'enabled', selection_epoch: 1, admission_epoch: 1 } });
    render(view(api));
    await screen.findByRole('button', { name: 'Download' });
    expect(screen.queryByRole('button', { name: 'Pause processing' })).toBeNull();
    await review(); fireEvent.click(screen.getByRole('button', { name: 'Download reviewed files' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Pause' }));
    await waitFor(() => expect(screen.getByText(/Download paused/)).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'Resume' }));
    await waitFor(() => expect(screen.getByText('Downloading.')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'Optional text analysis options' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Cancel download' }));
    await waitFor(() => expect(screen.getByText(/Download cancelled/)).toBeTruthy());
    expect(api.command.mock.calls.map(([input]) => input.action)).toEqual(['plan', 'acquire', 'pause', 'resume', 'cancel']);
  });
  it('aborts and discards pending plan results when the account changes', async () => {
    const api = fixture(); let resolve!: (result: NlpDependencyResult) => void;
    api.command.mockImplementationOnce(() => new Promise((done) => { resolve = done; }));
    const rendered = render(view(api)); fireEvent.click(await screen.findByRole('button', { name: 'Download' }));
    const signal = api.command.mock.calls[0][1]; api.get.mockResolvedValue(unavailable);
    act(() => bridgeTransportStore.bindAccount('account-two')); rendered.rerender(view(api, 'account-two'));
    await act(async () => resolve({ operation: quote, status }));
    expect(signal?.aborted).toBe(true); expect(screen.queryByRole('dialog')).toBeNull();
    await readFeedback(/Text analysis isn’t set up/);
    expect(api.command).toHaveBeenCalledTimes(1);
  });
  it('does not observe or display an acquisition returned after an account switch', async () => {
    const api = fixture(); let resolve!: (result: NlpDependencyResult) => void;
    const rendered = render(view(api)); await review();
    api.command.mockImplementationOnce(() => new Promise((done) => { resolve = done; }));
    fireEvent.click(screen.getByRole('button', { name: 'Download reviewed files' }));
    api.get.mockResolvedValue(unavailable); act(() => bridgeTransportStore.bindAccount('account-two')); rendered.rerender(view(api, 'account-two'));
    await act(async () => resolve({ operation: observation.id, status }));
    expect(api.observe).not.toHaveBeenCalled(); expect(screen.queryByRole('button', { name: 'Cancel download' })).toBeNull();
  });
  it('distinguishes installed files from prepared profiles and hides exception text', async () => {
    const api = fixture({ ...status, profiles: [{ ...profile, installed: true }] }); render(view(api));
    expect(await screen.findByText('Download complete.')).toBeTruthy();
    expect(screen.queryByText(/Select Set up report/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Use topics-and-mentions' })).toBeNull();
    api.command.mockRejectedValueOnce(new Error('untrusted server secret'));
    fireEvent.click(screen.getByRole('button', { name: 'Set up analysis' }));
    expect(await screen.findByRole('alert')).toBeTruthy(); expect(screen.queryByText(/untrusted server secret/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Download' })).toBeNull();
    expect(screen.queryByText('Download complete.')).toBeNull();
    expect(api.command).toHaveBeenCalledWith({ action: 'prepare', profile_sha256: profile.profile_sha256 }, expect.any(AbortSignal));
  });
  it('rediscovers interrupted downloads without automatically resuming them', async () => {
    const paused = { ...observation, state: 'interrupted', in_flight: false };
    const api = fixture({ ...status, acquisitions: [paused] }); api.observe.mockResolvedValue(paused);
    render(view(api));
    await screen.findByText('Approval needed.');
    expect(screen.queryByRole('button', { name: 'Resume' })).toBeNull();
    expect(api.command).not.toHaveBeenCalled();
  });
  it('leaves a range-capable interruption with the download owner', async () => {
    const paused: NlpDependencyObservation = { ...observation, state: 'interrupted', in_flight: false, resume_granularity: 'verified_files_and_rehashed_prefix' };
    const api = fixture({ ...status, acquisitions: [paused], resume_granularity: 'verified_files_and_rehashed_prefix' });
    api.observe.mockResolvedValue(paused);
    render(view(api));
    await screen.findByText('Approval needed.');
    expect(screen.queryByRole('button', { name: 'Resume' })).toBeNull();
    expect(api.command).not.toHaveBeenCalled();
  });
  it('recovers an accepted download after a lost command response through cached status', async () => {
    const api = fixture(); render(view(api)); await review();
    api.command.mockRejectedValueOnce(new Error('response lost'));
    fireEvent.click(screen.getByRole('button', { name: 'Download reviewed files' }));
    await screen.findByText('Waiting for download details…');
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Review download costs' })).toBeNull());
    expect(screen.queryByRole('button', { name: 'Download' })).toBeNull();
    api.get.mockResolvedValue({ ...status, acquisitions: [observation] });
    fireEvent.focus(window);
    await waitFor(() => expect(api.observe).toHaveBeenCalledWith(observation.id, expect.any(AbortSignal)));
    expect(await screen.findByRole('button', { name: 'Pause' })).toBeTruthy();
    expect(api.command.mock.calls.map(([input]) => input.action)).toEqual(['plan', 'acquire']);
  });
  it('does not infer durable processing state from cached dependency selection', async () => {
    const api = fixture({ ...unavailable, selected: { profile_id: profile.profile_id, revision: profile.revision, profile_sha256: profile.profile_sha256, mode: 'paused', selection_epoch: 1, admission_epoch: 1 } });
    render(view(api));
    await waitFor(() => expect(document.querySelector('[data-journey-state="textanalysis.unavailable"]')).toBeTruthy());
    await readFeedback(/Text analysis isn’t set up/);
    expect(screen.queryByText(/Saved selection:/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Enable processing' })).toBeNull();
    expect(api.command).not.toHaveBeenCalled();
  });
  it('prioritizes a running download over an older paused operation', async () => {
    const paused = { ...observation, id: 'a'.repeat(32), state: 'paused', in_flight: false };
    const api = fixture({ ...status, acquisitions: [paused, observation] }); render(view(api));
    await waitFor(() => expect(api.observe).toHaveBeenCalledWith(observation.id, expect.any(AbortSignal)));
    expect(api.observe).not.toHaveBeenCalledWith(paused.id, expect.anything());
    expect(await screen.findByRole('button', { name: 'Pause' })).toBeTruthy();
  });
  it('delegates account processing to the durable controls', async () => {
    const api = fixture({ ...status, selected: { profile_id: profile.profile_id, revision: profile.revision, profile_sha256: profile.profile_sha256, mode: 'paused', selection_epoch: 1, admission_epoch: 1 } });
    render(view(api));
    await screen.findByRole('button', { name: 'Download' });
    expect(TextAnalysisExecutionControls).toHaveBeenCalledWith(expect.objectContaining({ creatorAccountId: 'account-one', dependenciesApi: api }), undefined);
    expect(screen.queryByRole('button', { name: 'Remove text analysis for this account' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Use previous profile' })).toBeNull();
    expect(api.command).not.toHaveBeenCalled();
  });
  it('refuses a preview Engine API in the module setup location without downloading a profile', () => {
    const api = fixture(unavailable);
    const engineApi = { selection: 'preview' as const, supported: vi.fn(() => true), status: vi.fn(), review: vi.fn(), start: vi.fn(), cancel: vi.fn() };
    render(view(api, 'account-one', engineApi));
    expect(screen.getByText(/Setup couldn’t start/)).toBeTruthy();
    expect(engineApi.status).not.toHaveBeenCalled(); expect(engineApi.review).not.toHaveBeenCalled();
    expect(engineApi.start).not.toHaveBeenCalled(); expect(engineApi.cancel).not.toHaveBeenCalled(); expect(api.command).not.toHaveBeenCalled();
  });
  it('lets the creator remove a download after restart without preparing it', async () => {
    const api = fixture({ ...status, profiles: [{ ...profile, installed: true, prepared: false }] });
    render(view(api));
    await screen.findByRole('button', { name: 'Set up analysis' });
    fireEvent.click(screen.getByRole('button', { name: 'Optional text analysis options' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Remove download' }));
    expect(api.command).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Remove download' }));
    await waitFor(() => expect(api.command).toHaveBeenCalledWith(
      { action: 'remove', profile_id: profile.profile_id, revision: profile.revision }, expect.any(AbortSignal)));
    expect(api.command).toHaveBeenCalledTimes(1);
  });
  it('requires explicit preparation and shared file removal confirmation', async () => {
    const installed = { ...profile, installed: true };
    const prepared = { ...installed, prepared: true };
    const api = fixture({ ...status, profiles: [installed] }); render(view(api));
    fireEvent.click(await screen.findByRole('button', { name: 'Set up analysis' }));
    await waitFor(() => expect(api.command).toHaveBeenCalledWith({ action: 'prepare', profile_sha256: profile.profile_sha256 }, expect.any(AbortSignal)));
    expect(api.command.mock.calls).toHaveLength(1);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Set up analysis' })).toHaveProperty('disabled', false));
    api.get.mockResolvedValueOnce({ ...status, profiles: [prepared] });
    fireEvent.focus(window);
    expect(screen.queryByRole('button', { name: 'Use topics-and-mentions' })).toBeNull();
    await waitFor(() => expect((screen.getByRole('button', { name: 'Remove' }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    expect(api.command.mock.calls.some(([input]) => input.action === 'remove')).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: 'Remove download' }));
    await waitFor(() => expect(api.command.mock.calls.at(-1)?.[0]).toEqual({ action: 'remove', profile_id: profile.profile_id, revision: profile.revision }));
    expect(api.command.mock.calls.some(([input]) => ['select', 'account_enable', 'account_pause', 'rollback'].includes(input.action))).toBe(false);
  });
});

it.each([true, false])('shares committed model progress across profiles and clears ready on removal, bound %s', async bound => {
  connect();
  if (bound) bridgeTransportStore.acceptSession({ ...bridgeTransportStore.getState().session!, binding: 'boot.scope' });
  const api = nlpDependenciesApi;
  vi.spyOn(api, 'get').mockResolvedValue(status);
  vi.spyOn(api, 'command');
  const views = new Set<(sample: ReportSample) => void>();
  const spy = vi.spyOn(websocketService, 'watchModel').mockImplementation(read => {
    views.add(read);
    return () => { views.delete(read); };
  });
  const progress = vi.fn();
  const send = async (value: NlpDependencyStatus | null) => act(async () => {
    views.forEach(read => read({ creator_account_id: 'account-one', sequence: 1, sampled_at: new Date().toISOString(),
      status: value ? 'current' : 'error', value }));
  });
  try {
    render(<ThemeProvider theme={theme}>
      <ModelDownloadControls account="account-one" api={api} />
      <ModelDownloadControls account="account-one" preferredProfile={profile.profile_sha256} api={api} onReportProgress={progress} />
    </ThemeProvider>);
    expect(screen.queryByText('Downloading.')).toBeNull();
    await send({ ...status, acquisitions: [{ ...observation, profile_sha256: 'c'.repeat(64) }] });
    expect(progress.mock.lastCall?.[0].phase).toBe('missing');
    for (const state of ['running', 'paused', 'running']) {
      await send({ ...status, acquisitions: [{ ...observation, state, in_flight: state === 'running' }] });
      expect(screen.getAllByText(state === 'paused' ? 'Download paused.' : 'Downloading.')).toHaveLength(2);
    }
    await send(null);
    expect(screen.queryByRole('button', { name: 'Pause' })).toBeNull();
    expect(screen.getAllByText('Waiting for download details…')).toHaveLength(2);
    expect(progress.mock.lastCall?.[0].phase).toBe('unavailable');
    await send({ ...status, profiles: [{ ...profile, installed: true, prepared: true }] });
    expect(screen.getAllByText('Ready.')).toHaveLength(2);
    await send(status);
    expect(screen.queryByText('Ready.')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Set up report' })).toBeNull();
    expect(screen.getAllByRole('button', { name: 'Download' })).toHaveLength(2);
    expect(progress.mock.lastCall?.[0].phase).toBe('missing');
    expect(api.get).not.toHaveBeenCalled();
    expect(api.command).not.toHaveBeenCalled();
  } finally { spy.mockRestore(); vi.restoreAllMocks(); }
});

it.each([
  ['running', 'Downloading', 'Pause'], ['paused', 'Paused', 'Resume'],
  ['interrupted', 'Needs attention', 'Approve'], ['missing', 'Not installed', 'Download'],
  ['installed', 'Downloaded', 'Set up report'], ['ready', 'Ready', 'Remove'], ['unknown', 'Unavailable', null],
])('offers only the matching report action while %s', async (phase, badge, action) => {
  connect();
  const watch = vi.spyOn(websocketService, 'watchModel').mockReturnValue(() => {});
  try {
    render(<ThemeProvider theme={theme}><ModelDownloadControls account="account-one" preferredProfile={profile.profile_sha256} /></ThemeProvider>);
    const send = (error = false) => act(async () => watch.mock.calls[0][0]({ creator_account_id: 'account-one', sequence: error ? 2 : 1,
      sampled_at: new Date().toISOString(), status: error ? 'error' : 'current', value: error ? null : { ...status,
        profiles: [{ ...profile, installed: phase === 'installed' || phase === 'ready', prepared: phase === 'ready' }],
        acquisitions: ['missing', 'installed', 'ready'].includes(phase!) ? [] : [{ ...observation, state: phase === 'unknown' ? 'running' : phase, in_flight: phase === 'running' }] } }));
    await send();
    if (phase === 'unknown') await send(true);
    const card = within(screen.getByRole('region', { name: 'Download for your report' }));
    expect(card.getAllByText(badge!).length).toBeGreaterThan(0);
    expect(card.queryByText(/Supported languages|Supported tasks|· one|needs a download first/)).toBeNull();
    expect(card.queryAllByRole('button').filter(b => !b.hasAttribute('aria-haspopup')).map(b => b.textContent)).toEqual(action ? [action] : []);
    if (phase === 'unknown') expect(card.getByText('Waiting for download details…')).toBeTruthy();
  } finally { watch.mockRestore(); }
});

it('binds paused and running profiles to their own operations in Settings', async () => {
  connect();
  const watch = vi.spyOn(websocketService, 'watchModel').mockReturnValue(() => {});
  const second = { ...profile, profile_id: 'other', profile_sha256: 'c'.repeat(64) };
  const paused = { ...observation, state: 'paused', in_flight: false };
  const running = { ...observation, id: 'd'.repeat(32), profile_id: second.profile_id, profile_sha256: second.profile_sha256 };
  const value = { ...status, profiles: [profile, second], acquisitions: [paused, running] };
  const command = vi.spyOn(nlpDependenciesApi, 'command').mockResolvedValue({ operation: null, status: value });
  try {
    render(<ThemeProvider theme={theme}><ModelDownloadControls account="account-one" /></ThemeProvider>);
    await act(async () => watch.mock.calls[0][0]({ creator_account_id: 'account-one', sequence: 1,
      sampled_at: new Date().toISOString(), status: 'current', value }));
    expect(screen.queryByRole('button', { name: 'Download' })).toBeNull();
    const titles = screen.getAllByRole('heading', { level: 3 }).map(node => node.textContent);
    expect(new Set(titles).size).toBe(2);
    expect(screen.queryByText('Downloading')).toBeNull();
    expect(screen.getByText('Download paused.')).toBeTruthy();
    expect(screen.getByText('Downloading.')).toBeTruthy();
    for (const [label, op] of [['Resume', paused], ['Pause', running]] as const) {
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: label })); });
      expect(command.mock.lastCall?.[0]).toEqual({ action: label.toLowerCase(), operation_id: op.id });
    }
  } finally { watch.mockRestore(); command.mockRestore(); }
});

it('renews an expired approval for the same interrupted download only on request', async () => {
  const operation = { ...observation, state: 'interrupted', in_flight: false, transfer_issue: 'connection' as const };
  const api = fixture({ ...status, acquisitions: [operation] });
  api.observe.mockResolvedValue(operation);
  render(view(api));
  await screen.findByText('Approval expired.');
  expect(api.command).not.toHaveBeenCalled();
  expect(screen.queryByRole('button', { name: 'Resume' })).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Approve download' }));
  expect(api.command).toHaveBeenCalledWith({ action: 'resume', operation_id: operation.id }, expect.any(AbortSignal));
});
