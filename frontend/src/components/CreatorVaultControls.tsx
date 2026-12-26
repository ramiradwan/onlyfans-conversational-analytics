import Inventory2Outlined from '@mui/icons-material/Inventory2Outlined';
import {
  Alert,
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  FormControlLabel,
  Radio,
  RadioGroup,
  Stack,
  Switch,
  TextField,
} from '@mui/material';
import { useLayoutEffect, useId, useRef, useState, useSyncExternalStore } from 'react';

import { Panel, quietNoteSx, SectionHeader, SettingRow, useRevealHold } from './ui';
import { useStartupMessage } from '../hooks/useStartupMessage';
import { StatusLine } from './ui/ReservedRegion';
import { VaultRowsSkeleton } from './ui/Skeletons';
import { StartupStatus } from './ui/StartupStatus';
import { useSettingsRead } from '../hooks/useCommittedRead';
import { usePermissions } from '../hooks/usePermissions';
import {
  CreatorVaultApiError, creatorVaultApi as defaultCreatorVaultApi,
  type CreatorVaultApi,
  type CreatorVaultCommand,
  type CreatorVaultExportDocument,
  type CreatorVaultStatus,
} from '../services/creatorVaultApi';
import { bridgeTransportStore, isAway } from '../store/transportStore';

export type CreatorVaultDownload = (document: CreatorVaultExportDocument) => void;

interface CreatorVaultControlsProps {
  api?: CreatorVaultApi;
  onDownload?: CreatorVaultDownload;
}

type PendingConfirmation = { kind: 'delete_all' } | { kind: 'disable' };
type ArchiveChoice = 'finite' | 'indefinite';

function defaultDownload(document: CreatorVaultExportDocument): void {
  const blob = new Blob([JSON.stringify(document, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const anchor = window.document.createElement('a');
  anchor.href = url;
  anchor.download = 'stored-messages.json';
  anchor.click();
  URL.revokeObjectURL(url);
}

// WORKING_RAW_MAX_DAYS in app/persistence/retention.py, which also holds for a shorter archive. The status doesn't carry it.
const SHORTEST_DAYS = 30;
const ARCHIVE_PURPOSE = `Messages expire within ${SHORTEST_DAYS} days unless you choose a longer period.`;

function archiveLabel(policy: CreatorVaultStatus['policy']): string {
  if (!policy.enabled) return ARCHIVE_PURPOSE;
  if (policy.policy_type === 'finite' && policy.finite_horizon_days !== null) {
    return `Keeping messages for ${Math.max(SHORTEST_DAYS, policy.finite_horizon_days)} days.`;
  }
  return policy.policy_type === 'indefinite_until_delete' ? 'Keeping messages until you delete them.' : 'On';
}

/** Stored messages section of Settings: archive length, download, and deletion. */
export function CreatorVaultControls({
  api = defaultCreatorVaultApi,
  onDownload = defaultDownload,
}: CreatorVaultControlsProps) {
  const { isCreator } = usePermissions();
  const transport = useSyncExternalStore(bridgeTransportStore.subscribe, bridgeTransportStore.getState);
  const [accepted, setAccepted] = useState<{
    status: CreatorVaultStatus; session: typeof transport.session; vault: string | null | undefined;
  } | null>(null);
  const status = accepted?.status ?? null;
  const [loading, setLoading] = useState(isCreator);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [finiteDays, setFiniteDays] = useState('365');
  const [pending, setPending] = useState<PendingConfirmation | null>(null);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [editingArchive, setEditingArchive] = useState(false);
  const [archiveChoice, setArchiveChoice] = useState<ArchiveChoice>('finite');
  const archiveTitleId = useId();
  const archiveChoiceId = useId();
  const startup = useStartupMessage('inbox');
  const download = useRef<AbortController | null>(null);
  useRevealHold(loading && !startup);

  const live = Boolean(transport.session?.binding);
  const away = isAway(transport);
  // A retained dialog can be dismissed while offline. A command needs the current connection's policy.
  const canSubmit = (current = bridgeTransportStore.getState()) => !busy && !isAway(current) && accepted !== null
    && !accepted.status.deletion_operation && accepted.session === current.session && accepted.vault === current.storage?.vault;
  const scope = useRef<AbortController | null>(null);
  useLayoutEffect(() => {
    setAccepted(null); setNotice(null); setError(null);
    if (!isCreator) setLoading(false);
  }, [api, isCreator, transport.creatorAccountId]);
  // A choice counts for the policy it was made on.
  const policy = status && JSON.stringify(status.policy);
  useLayoutEffect(() => { setConfirmOpen(false); setEditingArchive(false); }, [policy]);
  // The answer to a command is lost with the connection. The next read tells what became of it.
  useLayoutEffect(() => {
    const controller = scope.current = new AbortController();
    setBusy(false);
    return () => { controller.abort(); download.current?.abort(); };
  }, [api, isCreator, transport.creatorAccountId, transport.session, away]);
  useSettingsRead(bridgeTransportStore, 'vault', api, isCreator, live && busy, async signal => {
    try {
      const { session, storage } = bridgeTransportStore.getState();
      const next = await api.get(signal);
      if (signal.aborted) return false;
      if (live && next.creator_account_id !== bridgeTransportStore.getState().creatorAccountId) throw new Error();
      if (next.deletion_operation) {
        bridgeTransportStore.clearMessageCache();
        setConfirmOpen(false); setEditingArchive(false);
        setNotice(null);
      }
      setAccepted({ status: next, session, vault: storage?.vault });
      setError(null);
      return true;
    } catch (cause) {
      if (signal.aborted) return false;
      setAccepted(null);
      setError(null);
      return cause instanceof CreatorVaultApiError && [401, 403].includes(cause.status ?? 0);
    } finally { if (!signal.aborted) setLoading(false); }
  }, () => {
    setAccepted(null); setLoading(false);
  });

  const run = async (command: CreatorVaultCommand) => {
    if (!canSubmit()) return;
    const signal = scope.current!.signal;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const result = await api.command(command);
      if (signal.aborted) return;
      setAccepted({ status: result.status, session: transport.session, vault: transport.storage?.vault });
      if (result.status.deletion_operation) bridgeTransportStore.clearMessageCache();
      if (command.action.startsWith('enable_')) setEditingArchive(false);
      if (command.action.startsWith('delete_') && (!result.deletion_operation || result.deletion_operation.status === 'complete')) {
        setNotice('Messages deleted.');
      }
    } catch {
      if (signal.aborted) return;
      setError(command.action.startsWith('delete_')
        ? 'Messages couldn’t be deleted.'
        : 'Your change couldn’t be saved. Try again.');
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  };

  const exportVault = async () => {
    if (!canSubmit()) return;
    const signal = scope.current!.signal;
    setBusy(true);
    setError(null);
    setNotice(null);
    const controller = new AbortController();
    download.current = controller;
    try {
      const document = await api.exportDocument(controller.signal);
      if (controller.signal.aborted) return;
      onDownload(document);
      const recovery = document.manifest.copy_domains.managed_recovery;
      setNotice(
        recovery.copies_may_remain
          ? 'Download started. Some backup copies may stay on this computer for a while after you delete messages.'
          : 'Download started.',
      );
    } catch {
      if (controller.signal.aborted) return;
      setError('Your messages couldn’t be downloaded. Try again.');
    } finally {
      if (controller === download.current) download.current = null;
      if (!signal.aborted) setBusy(false);
    }
  };

  const closeArchive = () => {
    setEditingArchive(false);
    setError(null);
  };

  const confirm = () => {
    if (!canSubmit()) return;
    const current = pending;
    setConfirmOpen(false);
    if (current?.kind === 'delete_all') void run({ action: 'delete_all' });
    if (current?.kind === 'disable') void run({ action: 'disable' });
  };

  if (!isCreator) {
    return (
      <Panel>
        <SectionHeader icon={<Inventory2Outlined />} title="Stored messages" />
        <Alert severity="info" sx={quietNoteSx}>Only the account owner can manage stored messages.</Alert>
      </Panel>
    );
  }

  const waiting = !canSubmit(transport);
  const days = Number.parseInt(finiteDays, 10);
  const finiteValid = days >= SHORTEST_DAYS;
  const indefiniteAvailable = status?.capabilities.indefinite_retention === true;
  const keepChoice: ArchiveChoice = indefiniteAvailable ? archiveChoice : 'finite';
  const daysField = (
    <TextField
      helperText={`${SHORTEST_DAYS} or more`}
      label="Days to keep"
      onChange={(event) => setFiniteDays(event.target.value)}
      size="small"
      slotProps={{ htmlInput: { min: SHORTEST_DAYS } }}
      sx={{ maxWidth: 160, ml: indefiniteAvailable ? 4 : 0, my: indefiniteAvailable ? 1 : 0 }}
      type="number"
      value={finiteDays}
    />
  );

  return (
    <Panel data-visual="stored-messages" sx={{
      // Once loaded, the reserved feedback line ends the card and stands in for most of its bottom padding.
      ...(loading ? {} : { pb: 1.5 }),
      '& .MuiButton-outlined:not(.Mui-disabled)': { color: 'action.selectedForeground' },
    }}>
      <Stack data-journey-state="desktop.stored_messages" spacing={0}>
        <SectionHeader icon={<Inventory2Outlined />} sx={{ pb: 1.5 }} title="Stored messages" />

        {loading && (startup ? <StartupStatus message={startup} /> : <VaultRowsSkeleton />)}

        {!loading && (
          <>
            <SettingRow
              action={(
                // Either change asks first, so the switch moves only once the dialog is confirmed.
                <Switch
                  checked={Boolean(status?.policy.enabled)}
                  disabled={waiting}
                  onChange={() => {
                    if (status?.policy.enabled) { setPending({ kind: 'disable' }); setConfirmOpen(true); }
                    else setEditingArchive(true);
                  }}
                  slotProps={{ input: { 'aria-label': 'Archive', 'aria-haspopup': 'dialog' } }}
                />
              )}
              description={status ? archiveLabel(status.policy) : 'Waiting for storage details…'}
              reserveDescriptions={[ARCHIVE_PURPOSE, 'Keeping messages until you delete them.']}
              title="Archive"
            />

            <SettingRow
              action={(
                <Button
                  disabled={waiting || !status?.capabilities.export}
                  onClick={() => void exportVault()}
                  size="small"
                  variant="outlined"
                >
                  Download messages
                </Button>
              )}
              description="Save your stored messages to a file."
              title="Download a copy"
            />

            <SettingRow
              action={(
                <Button
                  aria-haspopup="dialog"
                  color="error"
                  disabled={waiting}
                  onClick={() => { setPending({ kind: 'delete_all' }); setConfirmOpen(true); }}
                  size="small"
                >
                  Delete all messages
                </Button>
              )}
              description="Uninstalling the app doesn’t delete them."
              title="Delete messages"
            />
          </>
        )}
        {!loading && (
          <Box sx={{ display: 'flex', gap: 1 }}>
            <Box sx={{ flex: 1, minWidth: 0 }}>
              {startup ? <StartupStatus message={startup} /> : <StatusLine
                id="vault-feedback" size={{ xs: 20, sm: 20 }}
                tone={error ? 'error' : 'secondary'}
                text={!editingArchive && error ? error : notice ?? (status?.deletion_operation ? 'Deleting messages…' : null)}
              />}
            </Box>
          </Box>
        )}
      </Stack>

      <Dialog
        aria-labelledby={archiveTitleId}
        fullWidth
        maxWidth="xs"
        onClose={closeArchive}
        open={editingArchive && status !== null && !status.policy.enabled}
      >
        <DialogTitle id={archiveTitleId}>Turn on archive</DialogTitle>
        <DialogContent>
          <Stack spacing={2}>
            <DialogContentText id={archiveChoiceId} variant="body2">
              Choose how long this computer keeps your messages.
            </DialogContentText>
            {indefiniteAvailable ? (
              <RadioGroup
                aria-labelledby={archiveChoiceId}
                onChange={(event) => setArchiveChoice(event.target.value as ArchiveChoice)}
                value={keepChoice}
              >
                <FormControlLabel control={<Radio />} label="Keep for a set number of days" value="finite" />
                <Box sx={{ height: '5rem', visibility: keepChoice === 'finite' ? 'visible' : 'hidden' }}>{daysField}</Box>
                <FormControlLabel control={<Radio />} label="Keep until I delete them" value="indefinite" />
              </RadioGroup>
            ) : (
              daysField
            )}
            {startup ? <StartupStatus message={startup} /> : <StatusLine id="archive-feedback" text={error} tone="error" />}
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button disabled={busy} onClick={closeArchive}>Cancel</Button>
          <Button
            disabled={waiting || (keepChoice === 'finite' && !finiteValid)}
            onClick={() => void run(keepChoice === 'finite'
              ? { action: 'enable_finite', finite_horizon_days: days }
              : { action: 'enable_indefinite' })}
            variant="contained"
          >
            Turn on archive
          </Button>
        </DialogActions>
      </Dialog>

      <Dialog open={confirmOpen} onClose={() => setConfirmOpen(false)}>
        <DialogTitle>
          {pending?.kind === 'delete_all' ? 'Delete all messages?' : 'Turn off the archive?'}
        </DialogTitle>
        <DialogContent>
          <DialogContentText>
            {pending?.kind === 'disable'
              ? 'Older messages kept only by the archive will be removed from this computer.'
              : 'Every stored message for this account is removed from this computer, and your numbers are updated without them. This can’t be undone.'}
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setConfirmOpen(false)}>Cancel</Button>
          <Button color="error" disabled={waiting} onClick={confirm} variant="contained">
            {pending?.kind === 'delete_all' ? 'Delete all' : 'Turn off'}
          </Button>
        </DialogActions>
      </Dialog>
    </Panel>
  );
}
