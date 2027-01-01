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
  TextField,
} from '@mui/material';
import { useLayoutEffect, useId, useRef, useState, useSyncExternalStore } from 'react';

import { Panel, quietNoteSx, SectionHeader, SettingRow, useRevealHold } from './ui';
import { Missing } from './ui/Missing';
import { formatDateLabel, formatMessageTime } from '../analytics/formatAnalytics';
import { startupText, type Failure } from '../services/startupCopy';
import { StatusLine } from './ui/ReservedRegion';
import { VaultRowsSkeleton } from './ui/Skeletons';
import { StartupStatus } from './ui/StartupStatus';
import { useSettingsRead } from '../hooks/useCommittedRead';
import { usePermissions } from '../hooks/usePermissions';
import { useStartupMessage } from '../hooks/useStartupMessage';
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
type ArchivePolicy = CreatorVaultStatus['policy'];

function defaultDownload(document: CreatorVaultExportDocument): void {
  const blob = new Blob([JSON.stringify(document, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const anchor = window.document.createElement('a');
  anchor.href = url;
  anchor.download = 'stored-messages.json';
  anchor.click();
  URL.revokeObjectURL(url);
}

const FINITE_ARCHIVE_WARNING = 'Shortening the period or turning Archive off can permanently delete older records.';
const NO_LIMIT = 'No time limit';

function archiveOff(workingDays: ArchivePolicy['working_days']) {
  return workingDays === 30
    ? 'Messages stay for up to 30 days and results for up to 90 days.'
    : 'Messages and results stay for up to 90 days.';
}

function messageDays(policy: ArchivePolicy) {
  return policy.policy_type === 'indefinite_until_delete' ? null : Math.max(policy.working_days, policy.finite_horizon_days ?? 0);
}

function archiveLabel(policy: ArchivePolicy): string {
  if (!policy.enabled) return archiveOff(policy.working_days);
  const days = messageDays(policy);
  if (days === null && !policy.shared) return 'Messages have no time limit. Analysis stays for up to 90 days.';
  if (days === null) return `Messages and analysis · ${NO_LIMIT}`;
  if (!policy.shared) return `Messages for ${days} days. Analysis for up to 90 days.`;
  return `Messages and analysis for ${days === 365 ? '1 year' : `${days} days`}.`;
}

function cutoff(days: number) {
  return formatMessageTime(new Date(Date.now() - days * 86_400_000).toISOString());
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
  const archiveTitleId = useId();
  const archiveChoiceId = useId();
  const startup = useStartupMessage('inbox');
  const [readError, setReadError] = useState<Failure | null>(null);
  const failure = startup ? null : readError;
  const download = useRef<AbortController | null>(null);
  useRevealHold(loading && !startup);

  const live = Boolean(transport.session?.binding);
  const away = isAway(transport);
  // A retained dialog can be dismissed while offline. A command needs the current connection's policy.
  const canSubmit = (current = bridgeTransportStore.getState()) => !busy && !isAway(current) && accepted !== null
    && !accepted.status.deletion_operation && accepted.session === current.session && accepted.vault === current.storage?.vault;
  const scope = useRef<AbortController | null>(null);
  useLayoutEffect(() => {
    setAccepted(null); setNotice(null); setError(null); setReadError(null);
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
      setReadError(null);
      setAccepted({ status: next, session, vault: storage?.vault });
      setError(null);
      return true;
    } catch (cause) {
      if (signal.aborted) return false;
      setAccepted(null);
      setError(null);
      const status = cause instanceof CreatorVaultApiError ? cause.status : null;
      const denied = status === 401 || status === 403;
      setReadError({ missing: denied ? 'conversations' : 'inbox', recovery: denied ? 'none' : 'invalid', answer: status ? String(status) : undefined });
      return denied;
    } finally { if (!signal.aborted) setLoading(false); }
  }, () => {
    setAccepted(null); setLoading(false);
    setReadError({ missing: 'inbox', recovery: 'invalid', answer: null });
  });

  const run = async (command: CreatorVaultCommand) => {
    if (!canSubmit()) return;
    const signal = scope.current!.signal;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const changing = command.action.startsWith('enable_') || command.action === 'disable';
      const result = await api.command(changing && status
        ? { ...command, expected_revision: status.policy.revision } : command);
      if (signal.aborted) return;
      setAccepted({ status: result.status, session: transport.session, vault: transport.storage?.vault });
      if (changing || result.status.deletion_operation) bridgeTransportStore.clearMessageCache();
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
  const sharedAvailable = status?.capabilities.indefinite_retention === true;
  const workingDays = status?.policy.working_days ?? 90;
  const currentDays = status ? messageDays(status.policy) : workingDays;
  const editing = Boolean(status?.policy.enabled);
  const openArchive = () => {
    setFiniteDays(editing ? String(currentDays ?? (sharedAvailable ? 'unlimited' : '')) : '365');
    setEditingArchive(true);
  };
  const unlimited = sharedAvailable && finiteDays === 'unlimited';
  const days = Number(finiteDays);
  const valid = unlimited || (sharedAvailable ? days === 90 || days === 365
    : Number.isSafeInteger(days) && days >= 90 && days <= 36500);
  const unchanged = editing && status?.policy.shared === sharedAvailable && currentDays === (unlimited ? null : days);
  const shortening = valid && !unlimited && (currentDays === null || days < currentDays);
  const oldest = status?.policy.oldest_message_at;

  return (
    <Panel data-visual="stored-messages" sx={{
      // Once loaded, the reserved feedback line ends the card and stands in for most of its bottom padding.
      ...(loading ? {} : { pb: 1.5 }),
      '& .MuiButton-outlined:not(.Mui-disabled)': { color: 'action.selectedForeground' },
    }}>
      <Stack data-journey-state="desktop.stored_messages" spacing={0}>
        <SectionHeader failure={failure} icon={<Inventory2Outlined />} sx={{ pb: 1.5 }} title="Stored messages" />

        {(loading || failure) && (typeof startup === 'string' ? <StartupStatus message={startup} />
          : <Missing failure={failure}><VaultRowsSkeleton /></Missing>)}

        {!loading && !failure && (
          <>
            <SettingRow
              action={(
                <Button aria-haspopup="dialog" disabled={waiting} size="small" variant="outlined" onClick={openArchive}>
                  {editing ? 'Change archive' : 'Set up archive'}
                </Button>
              )}
              description={status ? archiveLabel(status.policy) : 'Waiting for storage details…'}
              reserveDescriptions={[archiveOff(30), 'Messages for 3650 days. Analysis for up to 90 days.']}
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
        {!loading && !failure && (
          <Box sx={{ display: 'flex', gap: 1 }}>
            <Box sx={{ flex: 1, minWidth: 0 }}>
              {typeof startup === 'string' ? <StartupStatus message={startup} /> : <StatusLine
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
        open={editingArchive && status !== null}
      >
        <DialogTitle id={archiveTitleId}>{editing ? 'Change archive' : 'Turn on archive'}</DialogTitle>
        <DialogContent>
          <Stack spacing={1.5}>
            <DialogContentText variant="body2" sx={{ overflowWrap: 'anywhere' }}>
              {status?.creator_account_id}<br />
              {oldest ? `Messages saved since ${formatDateLabel(oldest)}` : 'No messages saved yet.'}
            </DialogContentText>
            {sharedAvailable ? (
              <Box>
                <DialogContentText color="text.primary" id={archiveChoiceId}>Keep messages and analysis</DialogContentText>
                {editing && !status?.policy.shared &&
                  <DialogContentText variant="body2">Analysis now stays for up to 90 days. Saving applies your choice to both.</DialogContentText>}
                <RadioGroup aria-labelledby={archiveChoiceId} value={finiteDays}
                  onChange={event => setFiniteDays(event.target.value)}>
                  <FormControlLabel control={<Radio />} label="90 days" value="90" />
                  <FormControlLabel control={<Radio />} label="1 year (365 days)" value="365" />
                  <FormControlLabel control={<Radio />} label={NO_LIMIT} value="unlimited" />
                </RadioGroup>
              </Box>
            ) : (
              <>
                <DialogContentText>Choose how long to keep messages on this computer.</DialogContentText>
                <DialogContentText variant="body2">With Archive off, the app keeps messages for up to {workingDays} days.</DialogContentText>
                <TextField
                  helperText="Enter 90 to 36,500."
                  label="Days to keep messages"
                  onChange={event => setFiniteDays(event.target.value)}
                  size="small"
                  slotProps={{ htmlInput: { min: 90, max: 36500 } }}
                  type="number"
                  value={finiteDays}
                />
                <DialogContentText variant="body2">
                  Both periods start when each message was sent. Results expire within 90 days, even with Archive on. A longer period can’t bring back expired or deleted messages.
                </DialogContentText>
                <DialogContentText variant="body2">
                  {FINITE_ARCHIVE_WARNING} Unlinking your creator account in the desktop app starts deleting its archive.
                  Deleting a message on OnlyFans may leave a copy here.
                </DialogContentText>
                <DialogContentText variant="body2">Read the Extension Privacy Notice in extension settings.</DialogContentText>
              </>
            )}
            {shortening ? <Alert severity="warning" icon={false}>
              On this computer, the app will delete any messages sent on or before {cutoff(days)}{sharedAvailable && ' and their analysis'}.
              You can’t undo this.
            </Alert> : sharedAvailable && <DialogContentText variant="body2">
              Time limits start when each message was sent.
              If you delete a message on the site, a copy may remain on this computer.
            </DialogContentText>}
            {editing && <Button sx={{ alignSelf: 'flex-start' }} onClick={() => {
              closeArchive(); setPending({ kind: 'disable' }); setConfirmOpen(true);
            }} disabled={waiting}>Turn off archive</Button>}
            {startup ? <StartupStatus message={startupText(startup)} /> : <StatusLine id="archive-feedback" text={error} tone="error" />}
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button disabled={busy} onClick={closeArchive}>Cancel</Button>
          <Button
            disabled={waiting || !valid || unchanged}
            onClick={() => void run(unlimited
              ? { action: 'enable_indefinite' }
              : { action: 'enable_finite', finite_horizon_days: days })}
            variant="contained"
            color={shortening ? 'error' : 'primary'}
          >
            {shortening ? 'Save and delete' : editing ? 'Save' : 'Turn on archive'}
          </Button>
        </DialogActions>
      </Dialog>

      <Dialog open={confirmOpen} onClose={() => setConfirmOpen(false)}>
        <DialogTitle>
          {pending?.kind === 'delete_all' ? 'Delete all messages?' : 'Turn off archive?'}
        </DialogTitle>
        <DialogContent>
          <DialogContentText>
            {pending?.kind === 'disable'
              ? <>
                  <Box component="strong" sx={{ overflowWrap: 'anywhere' }}>{status?.creator_account_id}</Box><br />
                  {archiveOff(workingDays)}<br /><br />
                  On this computer, the app will delete any messages sent on or before {cutoff(workingDays)}.
                  {status?.policy.shared && (currentDays === null || currentDays > 90) &&
                    <> <br />It will also delete analysis of messages sent on or before {cutoff(90)}.</>} You can’t undo this.
                </>
              : 'Every stored message for this account is removed from this computer, and your numbers are updated without them. This can’t be undone.'}
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setConfirmOpen(false)}>Cancel</Button>
          <Button color="error" disabled={waiting} onClick={confirm} variant="contained">
            {pending?.kind === 'delete_all' ? 'Delete all' : 'Turn off and delete'}
          </Button>
        </DialogActions>
      </Dialog>
    </Panel>
  );
}
