import { createTextAnalysisApi } from '../src/services/textAnalysisApi';
import { createTextAnalysisClient } from '../src/services/textAnalysisClient';
import { bridgeTransportStore, createBridgeTransportStore } from '../src/store/transportStore';
import { readStoreData, recheck } from '../src/services/startupReadiness';
import { startWith } from './programFixture';
import { MessageHistoryControls } from '../src/components/MessageHistoryControls';
import { createHistorySettingsApi } from '../src/services/historySettingsApi';
import { createCreatorVaultApi } from '../src/services/creatorVaultApi';
import { TextAnalysisExecutionControls } from '../src/components/TextAnalysisExecutionControls';
import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { CreatorVaultControls } from '../src/components/CreatorVaultControls';
import type {
  CreatorVaultApi,
  CreatorVaultCommand,
  CreatorVaultCommandResult,
  CreatorVaultExportDocument,
  CreatorVaultStatus,
} from '../src/services/creatorVaultApi';
import { useUserStore } from '../src/store/userStore';
import { theme } from '../src/theme';

const disabled: CreatorVaultStatus = {
  creator_account_id: 'creator-1',
  policy: {
    enabled: false,
    policy_type: 'disabled',
    finite_horizon_days: null,
    shared: false,
    working_days: 30,
    oldest_message_at: null,
    revision: 0,
  },
  capabilities: {
    finite_retention: true,
    indefinite_retention: false,
    deletion_scopes: ['message', 'conversation', 'participant', 'all'],
    export: true,
  },
};

const enabled: CreatorVaultStatus = {
  ...disabled,
  policy: {
    enabled: true,
    policy_type: 'finite',
    finite_horizon_days: 365,
    shared: false,
    working_days: 30,
    oldest_message_at: null,
    revision: 1,
  },
};

const exportDocument: CreatorVaultExportDocument = {
  manifest: {
    export_type: 'creator_vault',
    content: {
      conversation_count: 1,
      message_count: 1,
      sha256: 'sha256:test',
    },
    copy_domains: {
      managed_recovery: {
        inspection_complete: false,
        copies_may_remain: true,
      },
      this_export_after_delivery: {
        managed_by_product: false,
        observable_by_product: false,
        managed_vault_deletion_applies: false,
      },
    },
  },
  conversations: [{ conversation_id: 'chat-1' }],
  messages: [{ message_id: 'message-1' }],
};

function result(
  input: CreatorVaultCommand,
  status: CreatorVaultStatus,
): CreatorVaultCommandResult {
  return {
    action: input.action,
    status,
    deletion_revision: input.action.startsWith('delete_') ? 2 : null,
  };
}

const ARCHIVE_OFF = 'Messages stay for up to 30 days and results for up to 90 days.';
// An open dialog hides the page behind it from assistive technology, so checks made then look past that.
const archiveButton = () => screen.getByRole('button', { name: /^(Set up|Change) archive$/ });

beforeEach(() => {
  useUserStore.getState().actions.setUserRole('creator-ceo');
});

afterEach(() => {
  cleanup();
  useUserStore.getState().actions.setUserRole(null);
});

describe('CreatorVaultControls', () => {
  it('exercises finite enable, confirmed deletion, export, and confirmed disable through the API', async () => {
    const command = vi.fn(async (input: CreatorVaultCommand) => (
      result(input, input.action === 'disable' ? disabled : enabled)
    ));
    const api: CreatorVaultApi = {
      get: vi.fn(async () => disabled),
      command,
      exportDocument: vi.fn(async () => exportDocument),
    };
    const onDownload = vi.fn();

    render(
      <ThemeProvider theme={theme} defaultMode="light">
        <CreatorVaultControls api={api} onDownload={onDownload} />
      </ThemeProvider>,
    );

    expect(await screen.findByText(ARCHIVE_OFF)).toBeTruthy();
    expect(archiveButton().textContent).toBe('Set up archive');
    expect(screen.queryByLabelText('Days to keep messages')).toBeNull();
    // The archive changes only once the change is confirmed.
    fireEvent.click(archiveButton());
    expect(screen.getByText(ARCHIVE_OFF)).toBeTruthy();
    const archiveDialog = within(screen.getByRole('dialog'));
    expect(archiveDialog.queryByRole('radio')).toBeNull();
    expect(screen.queryByText(/removed automatically/)).toBeNull();
    expect(screen.queryByLabelText(/ ID$/)).toBeNull();

    const submit = archiveDialog.getByRole('button', { name: 'Turn on archive' });
    const field = archiveDialog.getByRole('spinbutton', { name: 'Days to keep messages', description: 'Enter 90 to 36,500.' });
    expect(archiveDialog.getByText(/Results expire within 90 days, even with Archive on/)).toBeTruthy();
    expect(archiveDialog.getByText(/Both periods start when each message was sent/)).toBeTruthy();
    expect(archiveDialog.getByText(/turning Archive off can permanently delete older records/)).toBeTruthy();
    expect(archiveDialog.getByText(/Extension Privacy Notice in extension settings/)).toBeTruthy();
    for (const [value, accepted] of [['0', false], ['', false], ['30', false], ['89', false], ['90', true], ['90.5', false], ['36500', true], ['36501', false]] as const) {
      fireEvent.change(field, { target: { value } });
      expect([value, !submit.hasAttribute('disabled')]).toEqual([value, accepted]);
    }
    fireEvent.change(archiveDialog.getByLabelText('Days to keep messages'), {
      target: { value: '365' },
    });
    fireEvent.click(submit);
    await waitFor(() => expect(command).toHaveBeenCalledWith({
      action: 'enable_finite', expected_revision: 0,
      finite_horizon_days: 365,
    }));
    await waitFor(() => expect(screen.queryByLabelText('Days to keep messages')).toBeNull());
    expect(archiveButton().textContent).toBe('Change archive');
    expect(screen.getByText('Messages for 365 days. Analysis for up to 90 days.')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Delete all messages' }));
    expect(command).not.toHaveBeenCalledWith({ action: 'delete_all' });
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete all' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(command).toHaveBeenCalledWith({ action: 'delete_all' }));
    expect(await screen.findByText('Messages deleted.')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Download messages' }));
    await waitFor(() => expect(api.exportDocument).toHaveBeenCalledTimes(1));
    expect(onDownload).toHaveBeenCalledWith(exportDocument);
    expect(await screen.findByText(/Some backup copies may stay on this computer/)).toBeTruthy();

    fireEvent.click(archiveButton());
    fireEvent.click(screen.getByRole('button', { name: 'Turn off archive' }));
    expect(command).not.toHaveBeenCalledWith({ action: 'disable', expected_revision: 1 });
    expect(screen.getByText('Messages for 365 days. Analysis for up to 90 days.')).toBeTruthy();
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Turn off and delete' }));
    await waitFor(() => expect(command).toHaveBeenCalledWith({ action: 'disable', expected_revision: 1 }));
    expect(await screen.findByText(ARCHIVE_OFF)).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(archiveButton().textContent).toBe('Set up archive');
  });

  it('shows the 90-day default before setup and when turning Archive off for a new account', async () => {
    const initial: CreatorVaultStatus = { ...disabled, policy: { ...disabled.policy, working_days: 90 } };
    const saved: CreatorVaultStatus = { ...enabled, policy: { ...enabled.policy, working_days: 90 } };
    const command: CreatorVaultApi['command'] = async (input) => result(input, saved);
    render(<ThemeProvider theme={theme} defaultMode="light">
      <CreatorVaultControls api={{ get: async () => initial, command, exportDocument: vi.fn() }} />
    </ThemeProvider>);
    const label = 'Messages and results stay for up to 90 days.';
    expect(await screen.findByText(label)).toBeTruthy();
    fireEvent.click(archiveButton());
    expect(screen.getByText('With Archive off, the app keeps messages for up to 90 days.')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Turn on archive' }));
    await screen.findByText('Messages for 365 days. Analysis for up to 90 days.');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    fireEvent.click(archiveButton());
    fireEvent.click(screen.getByRole('button', { name: 'Turn off archive' }));
    expect(screen.getByRole('dialog').textContent).toContain(label);
  });

  it.each([[7, 30], [30, 30], [31, 31]])('says for an archive of %s days that messages stay for %s', async (stored, kept) => {
    const status = { ...enabled, policy: { ...enabled.policy, finite_horizon_days: stored } };
    render(<ThemeProvider theme={theme} defaultMode="light">
      <CreatorVaultControls api={{ get: async () => status, command: vi.fn(), exportDocument: vi.fn() }} />
    </ThemeProvider>);
    expect(await screen.findByText(`Messages for ${kept} days. Analysis for up to 90 days.`)).toBeTruthy();
  });

  it('shows deletion progress and blocks downloads during automatic cleanup', async () => {
    const incompleteStatus: CreatorVaultStatus = {
      ...enabled,
      deletion_operation: {
        operation_id: 'operation-1',
        status: 'incomplete',
        deletion_revision: 2,
      },
    };
    const command = vi.fn(async (input: CreatorVaultCommand) => ({
      ...result(input, incompleteStatus),
      deletion_operation: incompleteStatus.deletion_operation,
    }));
    const retryDeletion = vi.fn(async () => ({
      operation_id: 'operation-1',
      status: 'complete' as const,
      deletion_revision: 2,
    }));
    const api: CreatorVaultApi = {
      get: vi.fn(async () => enabled),
      command,
      retryDeletion,
      exportDocument: vi.fn(async () => exportDocument),
    };

    render(
      <ThemeProvider theme={theme} defaultMode="light">
        <CreatorVaultControls api={api} onDownload={vi.fn()} />
      </ThemeProvider>,
    );

    expect(await screen.findByText('Messages for 365 days. Analysis for up to 90 days.')).toBeTruthy();
    const feedback = document.querySelector('[data-reserved-region="vault-feedback"]')!;
    const archive = screen.getByRole('heading', { name: 'Archive' });
    const deletion = screen.getByRole('heading', { name: 'Delete messages' });
    expect(archive.compareDocumentPosition(feedback) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(deletion.compareDocumentPosition(feedback) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(document.querySelectorAll('[data-reserved-region="vault-feedback"]')).toHaveLength(1);
    fireEvent.click(screen.getByRole('button', { name: 'Delete all messages' }));
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete all' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(await screen.findByText('Deleting messages…')).toBeTruthy();
    expect(screen.queryByText('Messages deleted.')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Finish deleting' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Download messages' }).hasAttribute('disabled')).toBe(true);
    expect(retryDeletion).not.toHaveBeenCalled();
  });

  it('shows the indefinite option only when the backend capability permits it', async () => {
    const api: CreatorVaultApi = {
      get: vi.fn(async () => ({
        ...disabled,
        capabilities: {
          ...disabled.capabilities,
          indefinite_retention: true,
        },
      })),
      command: vi.fn(async (input) => result(input, {
        ...enabled,
        policy: {
          enabled: true,
          policy_type: 'indefinite_until_delete',
          finite_horizon_days: null,
          shared: false,
          working_days: 30,
          oldest_message_at: null,
          revision: 1,
        },
      })),
      exportDocument: vi.fn(async () => exportDocument),
    };

    render(
      <ThemeProvider theme={theme} defaultMode="light">
        <CreatorVaultControls api={api} onDownload={vi.fn()} />
      </ThemeProvider>,
    );

    fireEvent.click(await screen.findByRole('button', { name: 'Set up archive' }));
    const archiveDialog = within(screen.getByRole('dialog'));
    expect(archiveDialog.getByRole('radio', { name: '90 days' })).toBeTruthy();
    fireEvent.click(archiveDialog.getByRole('radio', { name: 'No time limit' }));
    expect(archiveDialog.queryByRole('spinbutton', { name: 'Days to keep messages' })).toBeNull();
    fireEvent.click(archiveDialog.getByRole('button', { name: 'Turn on archive' }));
    await waitFor(() => expect(api.command).toHaveBeenCalledWith({
      action: 'enable_indefinite', expected_revision: 0,
    }));
  });

  it('shortens the archive directly and previews the loss before saving', async () => {
    const current = {
      ...enabled, policy: { ...enabled.policy, shared: true, oldest_message_at: '2022-01-03T08:13:00Z' },
      capabilities: { ...enabled.capabilities, indefinite_retention: true },
    };
    const command = vi.fn(async (input: CreatorVaultCommand) => result(input, {
      ...current, policy: { ...current.policy, finite_horizon_days: 90, revision: 2 },
    }));
    render(<ThemeProvider theme={theme}>
      <CreatorVaultControls api={{ get: async () => current, command, exportDocument: vi.fn() }} />
    </ThemeProvider>);
    fireEvent.click(await screen.findByRole('button', { name: 'Change archive' }));
    const dialog = within(screen.getByRole('dialog'));
    expect(dialog.getByText(/creator-1/)).toBeTruthy();
    expect(dialog.getByText(/2022/)).toBeTruthy();
    expect(dialog.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true);
    fireEvent.click(dialog.getByRole('radio', { name: '90 days' }));
    expect(dialog.getByText(/on or before/)).toBeTruthy();
    expect(command).not.toHaveBeenCalled();
    fireEvent.click(dialog.getByRole('button', { name: 'Save and delete' }));
    await screen.findByText('Messages and analysis for 90 days.');
    expect(command).toHaveBeenCalledExactlyOnceWith({ action: 'enable_finite', finite_horizon_days: 90, expected_revision: 1 });
  });

  it('shows the analysis limit on an earlier unlimited archive', async () => {
    const current: CreatorVaultStatus = {
      ...enabled, capabilities: { ...enabled.capabilities, indefinite_retention: true },
      policy: { ...enabled.policy, policy_type: 'indefinite_until_delete', finite_horizon_days: null },
    };
    render(<ThemeProvider theme={theme}>
      <CreatorVaultControls api={{ get: async () => current, command: vi.fn(), exportDocument: vi.fn() }} />
    </ThemeProvider>);
    await screen.findByText('Messages have no time limit. Analysis stays for up to 90 days.');
    fireEvent.click(archiveButton());
    expect(screen.getByText(/Saving applies your choice to both/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Turn off archive' }));
    expect(within(screen.getByRole('dialog')).getByText('creator-1')).toBeTruthy();
    expect(screen.queryByText(/It will also delete analysis/)).toBeNull();
  });

  it('keeps an existing period until the owner explicitly applies it to analysis', async () => {
    const current = { ...enabled, capabilities: { ...enabled.capabilities, indefinite_retention: true } };
    const command = vi.fn(async (input: CreatorVaultCommand) => result(input, {
      ...current, policy: { ...current.policy, shared: true, revision: 2 },
    }));
    render(<ThemeProvider theme={theme}>
      <CreatorVaultControls api={{ get: async () => current, command, exportDocument: vi.fn() }} />
    </ThemeProvider>);
    await screen.findByText('Messages for 365 days. Analysis for up to 90 days.');
    fireEvent.click(screen.getByRole('button', { name: 'Change archive' }));
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(command).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Change archive' }));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await screen.findByText('Messages and analysis for 1 year.');
    expect(command).toHaveBeenCalledExactlyOnceWith({ action: 'enable_finite', finite_horizon_days: 365, expected_revision: 1 });
  });

  it('withholds creator-only Vault state and mutations from operators', async () => {
    useUserStore.getState().actions.setUserRole('operator');
    const api: CreatorVaultApi = {
      get: vi.fn(async () => disabled),
      command: vi.fn(),
      exportDocument: vi.fn(async () => exportDocument),
    };

    render(
      <ThemeProvider theme={theme} defaultMode="light">
        <CreatorVaultControls api={api} onDownload={vi.fn()} />
      </ThemeProvider>,
    );

    expect(screen.getByText('Only the account owner can manage stored messages.')).toBeTruthy();
    expect(api.get).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Set up archive' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Turn on archive' })).toBeNull();
  });
});

it.each(['history', 'stored messages', 'export'])('recovers the %s read after a starting response', async kind => {
  vi.useFakeTimers();
  const stop = startWith();
  try {
    await act(() => vi.advanceTimersByTimeAsync(0));
    const get = vi.fn<typeof fetch>();
    if (kind === 'export') get.mockResolvedValueOnce(Response.json(enabled));
    get.mockResolvedValueOnce(Response.json({ detail: 'starting' }, { status: 503 }));
    get.mockResolvedValueOnce(Response.json(kind === 'export' ? exportDocument : kind === 'history' ? {
      creator_account_id: 'sample', settings_revision: 1, consent_policy_version: 'history-consent-v1',
      consent_revision: null, authorized_platform_creator_id: null, desired_state: 'not_started',
      effective_state: 'not_applied', effective_config_revision: null, recent_window_days: 30,
      page_size: 50, pages_per_wake: 2, request_interval_ms: 1000, retry_limit: 3, updated_at: '2026-01-01T00:00:00Z',
    } : enabled));
    const download = vi.fn();
    render(<ThemeProvider theme={theme}>
      {kind === 'history' ? <MessageHistoryControls api={createHistorySettingsApi({ fetch: get })} />
        : <CreatorVaultControls api={createCreatorVaultApi({ fetch: get })} onDownload={download} />}
    </ThemeProvider>);
    await act(() => vi.advanceTimersByTimeAsync(0));
    if (kind === 'export') fireEvent.click(screen.getByRole('button', { name: 'Download messages' }));
    await act(() => vi.advanceTimersByTimeAsync(50));
    expect(screen.getByText('Opening your inbox…').closest('[aria-live="polite"]')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    act(() => { stop.push(); });
    await act(() => vi.advanceTimersByTimeAsync(1000));
    expect(get).toHaveBeenCalledTimes(kind === 'export' ? 3 : 2);
    expect(get.mock.calls.at(-1)?.[0]).toBe(get.mock.calls.at(-2)?.[0]);
    expect(screen.queryByText('Opening your inbox…')).toBeNull();
    if (kind === 'export') expect(download).toHaveBeenCalledOnce();
    else expect(screen.getByText(kind === 'history' ? 'Add older messages' : 'Download messages')).toBeTruthy();
  } finally { cleanup(); stop(); vi.useRealTimers(); vi.unstubAllGlobals(); }
});

it('replaces a pending processing check with unavailable analytics in settings', async () => {
  const stop = startWith();
  const transport = createBridgeTransportStore();
  transport.bindAccount('sample');
  transport.acceptSession({ creator_account_id: 'sample', negotiated_protocol_version: '2', server_version: 'sample',
    connection_id: '10000000-0000-4000-8000-000000000001', bridge_session_id: '20000000-0000-4000-8000-000000000001' });
  const api = createTextAnalysisApi();
  const current = vi.spyOn(api, 'current').mockImplementation(() => new Promise(() => {}));
  try {
    await act(async () => {});
    render(<ThemeProvider theme={theme}><TextAnalysisExecutionControls creatorAccountId="sample"
      transport={transport} client={createTextAnalysisClient(api)} /></ThemeProvider>);
    expect(current).toHaveBeenCalledOnce();
    expect(screen.getAllByText('Checking…').length).toBeGreaterThan(0);
    act(() => recheck('analytics', 'unavailable'));
    expect(screen.getByRole('button', { name: /Analytics couldn’t load/ }).getAttribute('data-phase')).toBe('closed');
    expect(screen.queryAllByText('Checking…')).toHaveLength(0);
    expect(current).toHaveBeenCalledOnce();
  } finally { cleanup(); stop(); vi.unstubAllGlobals(); }
});

it.each(['history', 'stored messages', 'export', 'publication'])('bounds a stalled 503 body for %s', async kind => {
  vi.useFakeTimers();
  const cancel = vi.fn();
  const request = vi.fn<typeof fetch>(async () => new Response(new ReadableStream({
    start(controller) { controller.enqueue(new TextEncoder().encode('{"detail":"starting"}')); },
    cancel,
  }), { status: 503 }));
  vi.stubGlobal('fetch', request);
  const stop = startWith();
  try {
    const vault = createCreatorVaultApi({ fetch: request });
    const read = kind === 'publication'
      ? readStoreData('analytics', fetch, '/api/v1/insights/findings/publication', { signal: new AbortController().signal })
      : kind === 'history' ? createHistorySettingsApi({ fetch: request }).get()
        : kind === 'export' ? vault.exportDocument() : vault.get();
    const outcome = vi.fn();
    void read.then(outcome, error => outcome({ status: error.status, name: error.constructor.name }));
    await vi.advanceTimersByTimeAsync(5000);
    if (kind === 'publication') expect(outcome).toHaveBeenCalledWith(expect.objectContaining({ status: 503 }));
    else expect(outcome).toHaveBeenCalledWith({ status: 503, name: kind === 'history' ? 'HistorySettingsApiError' : 'CreatorVaultApiError' });
    expect(request).toHaveBeenCalledOnce();
    expect(cancel).toHaveBeenCalledOnce();
  } finally { stop(); vi.useRealTimers(); vi.unstubAllGlobals(); }
});

it('shows unavailable in the open archive dialog instead of a generic save failure', async () => {
  const stop = startWith();
  try {
    const api = createCreatorVaultApi({ getCsrfToken: () => 'sample', fetch: async (_path, init) =>
      init?.method === 'POST' ? Response.json({ detail: 'storage_unavailable' }, { status: 503 }) : Response.json(disabled) });
    render(<ThemeProvider theme={theme}><CreatorVaultControls api={api} /></ThemeProvider>);
    await screen.findByText(ARCHIVE_OFF);
    fireEvent.click(archiveButton());
    const dialog = within(screen.getByRole('dialog'));
    fireEvent.click(dialog.getByRole('button', { name: 'Turn on archive' }));
    expect(await dialog.findByText(/Your inbox couldn’t load/)).toBeTruthy();
    expect(dialog.queryByText(/couldn’t be saved/)).toBeNull();
  } finally { stop(); vi.unstubAllGlobals(); }
});

function bindStorage() {
  bridgeTransportStore.bindAccount('creator-1');
  bridgeTransportStore.acceptSession({ creator_account_id: 'creator-1', binding: 'boot.scope',
    connection_id: crypto.randomUUID(), bridge_session_id: crypto.randomUUID(), negotiated_protocol_version: '2', server_version: 'test' });
}
function storage(history: string, vault: string) {
  bridgeTransportStore.setSystem({ creator_account_id: 'creator-1', processing_mode: 'realtime', readiness: 'ready',
    updated_at: new Date().toISOString(), detail: null, storage: { history, vault } });
}

it('recovers the initial vault read and follows policy and maintenance without replay', async () => {
  bindStorage();
  storage('a', 'one');
  const api = { get: vi.fn().mockRejectedValueOnce(new Error('interrupted')).mockResolvedValue(disabled),
    command: vi.fn(), exportDocument: vi.fn(), retryDeletion: vi.fn() };
  try {
    render(<ThemeProvider theme={theme}><CreatorVaultControls api={api} /></ThemeProvider>);
    await act(async () => {});
    expect(screen.queryByText(/Reload the page|unavailable|couldn’t check stored messages/i)).toBeNull();
    expect(screen.getByRole('button', { name: /Your inbox couldn’t load/ }).getAttribute('data-phase')).toBe('closed');
    await act(async () => { storage('a', 'one'); });
    expect(archiveButton().textContent).toBe('Set up archive');
    expect(api.get).toHaveBeenCalledTimes(2);
    await act(async () => { storage('changed', 'one'); });
    expect(api.get).toHaveBeenCalledTimes(2);
    api.get.mockResolvedValueOnce({ ...enabled, deletion_operation: { operation_id: 'job', status: 'pending', deletion_revision: 1 } });
    await act(async () => { storage('a', 'two'); });
    expect(archiveButton().textContent).toBe('Change archive');
    expect(screen.getByText('Deleting messages…')).toBeTruthy();
    api.get.mockResolvedValue(enabled);
    await act(async () => { storage('a', 'three'); });
    expect(screen.queryByText('Deleting messages…')).toBeNull();
    await act(async () => { bindStorage(); });
    expect(api.get).toHaveBeenCalledTimes(5);
    expect(api.command).not.toHaveBeenCalled();
    expect(api.retryDeletion).not.toHaveBeenCalled();
  } finally { cleanup(); bridgeTransportStore.reset(); }
});

it('replaces a hung vault read at repair and drops its late policy', async () => {
  vi.useFakeTimers();
  bindStorage();
  storage('a', 'one');
  const late = Promise.withResolvers<typeof enabled>();
  const api = { get: vi.fn().mockReturnValueOnce(late.promise).mockResolvedValue(disabled),
    command: vi.fn(), exportDocument: vi.fn(), retryDeletion: vi.fn() };
  try {
    render(<ThemeProvider theme={theme}><CreatorVaultControls api={api} /></ThemeProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(12000); storage('a', 'one'); });
    expect(api.get).toHaveBeenCalledTimes(2);
    await act(async () => late.resolve(enabled));
    expect(archiveButton().textContent).toBe('Set up archive');
  } finally { cleanup(); bridgeTransportStore.reset(); vi.useRealTimers(); }
});
