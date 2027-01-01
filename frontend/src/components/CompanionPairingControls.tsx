import AddOutlined from '@mui/icons-material/AddOutlined';
import ExtensionOutlined from '@mui/icons-material/ExtensionOutlined';
import {
  Alert, Box, Button, Checkbox, Dialog, DialogActions, DialogContent, DialogContentText,
  DialogTitle, FormControlLabel, Stack, Typography, useMediaQuery,
} from '@mui/material';
import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';

import { BrowserExtensionControls } from './BrowserExtensionControls';
import { Panel, quietNoteSx, SectionHeader, useRevealHold, type SectionMenuItem, type SectionStatus } from './ui';
import {
  companionPairingApi,
  type CompanionPairingAction,
  type CompanionPairingApi,
  type CompanionPairingStatus,
} from '../services/companionPairingApi';
import { closedInbox, startupText } from '../services/startupCopy';
import { componentTokens } from '../theme';
import { Missing } from './ui/Missing';
import { OnboardingStatus } from './ui/OnboardingCard';
import { ReadShape } from './ui/ReadShape';
import { ReservedRegion } from './ui/ReservedRegion';
import { StartupStatus } from './ui/StartupStatus';
import { useCommittedRead } from '../hooks/useCommittedRead';
import { useInterrupted } from '../hooks/useInterrupted';
import { usePermissions } from '../hooks/usePermissions';
import { browserControlApi, type BrowserControlApi } from '../services/browserControlApi';
import { answered, desktopInteractionFailure, desktopOnboardingApi, selectBrowserFeedback, type DesktopOnboardingApi } from '../services/desktopOnboarding';
import { InboxCommandRefused } from '../services/startupReadiness';
import { bridgeTransportStore } from '../store/transportStore';
import {
  EXTENSION_LABELS,
  extensionConnection,
  browserSummary,
  catchingUp,
  type ExtensionConnection,
} from '../utils/statusCopy';

const BROWSER_STATUS_LABELS = [...EXTENSION_LABELS, 'Connecting', 'Paused', 'Off'] as const;
const WINDOW_LIMIT_MS = 300_000;
const comparison = 'Compare this with the extension’s setup tab. Confirm here only if both codes match.';
const PAIRING_EXPIRED = 'Time ran out before the connection finished.';
const terminal = (status: CompanionPairingStatus) => (
  ['confirmed', 'admitted', 'declined', 'cancelled', 'expired', 'revoked'].includes(status.state)
);
function remainingLabel(seconds: number): string {
  const minutes = Math.floor(seconds / 60);
  const remainder = String(seconds % 60).padStart(2, '0');
  return `${minutes}:${remainder}`;
}

interface PairingListFeedback {
  pins: CompanionPairingStatus[] | null;
  unavailable: boolean;
  failed: 'read' | 'action' | null;
  busy: boolean;
}

function PairingAttemptControls({ api, appConnected, browserApi, onboarding, connection, creatorAccountId, embedded }: {
  api: CompanionPairingApi;
  appConnected: boolean;
  browserApi: BrowserControlApi;
  onboarding: DesktopOnboardingApi;
  connection: ExtensionConnection;
  creatorAccountId: string;
  embedded: boolean;
}) {
  const narrowDialog = useMediaQuery(theme => theme.breakpoints.down('sm'));
  const [status, setStatus] = useState<CompanionPairingStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const [codesMatch, setCodesMatch] = useState(false);
  const interrupted = useInterrupted();
  const [remainingSeconds, setRemainingSeconds] = useState<number | null>(null);
  const [manualRecovery, setManualRecovery] = useState(false);
  const [openingWindow, setOpeningWindow] = useState(false);
  const expectedAccount = useRef<string | null>(null);
  const [opening, setOpening] = useState(false);
  const [entryError, setEntryError] = useState<string | null>(null);
  const [browserFeedback, setBrowserFeedback] = useState<string | null>(null);
  const [listFeedback, setListFeedback] = useState<PairingListFeedback | null>(null);
  const [disconnectItems, setDisconnectItems] = useState<readonly SectionMenuItem[] | null>(null);
  const [showFeedback, setShowFeedback] = useState(false);
  const lastKnownCount = listFeedback?.pins?.length ?? null;
  const listFailure = !embedded && listFeedback?.failed === 'read' ? { missing: 'connections' as const, recovery: 'invalid' as const } : null;
  const connectedCount = listFeedback?.failed ? null : lastKnownCount;
  const openingRef = useRef(false);
  const current = useRef<CompanionPairingStatus | null>(null);
  const deadline = useRef(0);
  const operation = useRef<AbortController | null>(null);
  const epoch = useRef(0);
  const confirmationInFlight = useRef(false);
  const desktop = useSyncExternalStore(onboarding.subscribe, onboarding.getState, onboarding.getState);
  const pairingOperation = desktop.snapshot?.pending_operations.find(value => value.action === 'browser.pair');
  const pendingPairing = pairingOperation !== undefined;
  // Operators can continue pairing without access to creator-only readiness.
  const desktopAccount = desktop.snapshot?.creator_label?.creator_id ?? desktop.snapshot?.analysis_readiness.creator_account_id;
  const pairingFeedback = desktopAccount == null || desktopAccount === creatorAccountId
    ? selectBrowserFeedback(desktop, pairingOperation?.operation_id) : null;
  const canStart = answered(desktop) && (pendingPairing || desktop.snapshot?.allowed_actions.includes('browser.pair'));
  const browser = useSyncExternalStore(bridgeTransportStore.subscribe, () => bridgeTransportStore.getState().agent?.browser ?? null);

  useEffect(() => () => {
    epoch.current += 1;
    // The owner may advance before the confirmation response arrives.
    // Neither an unresolved confirmation nor an admitted connection may be cancelled.
    const pending = current.current;
    if (confirmationInFlight.current || pending?.state === 'confirmed' || pending?.state === 'admitted') return;
    operation.current?.abort();
    if (pending && !terminal(pending)) {
      // Best effort only: the server deadline remains authoritative if navigation interrupts this.
      void api.change(pending.pairing_id, 'cancel', pending.version).catch(() => undefined);
    }
  }, [api]);

  const acceptStatus = (next: CompanionPairingStatus) => {
    const previous = current.current;
    if (next.creator_account_id !== creatorAccountId || (previous && (
      next.pairing_id !== previous.pairing_id || next.generation !== previous.generation
      || next.version < previous.version
    ))) {
      throw new Error('Connection state changed.');
    }
    if (!previous || previous.version !== next.version || previous.state !== next.state
      || previous.comparison_code !== next.comparison_code
      || previous.agent_identity_thumbprint !== next.agent_identity_thumbprint) {
      setCodesMatch(false);
    }
    current.current = next;
    setStatus(next);
    deadline.current = Math.min(deadline.current, Date.parse(next.expires_at));
    setFailed(false);
    if (terminal(next)) setManualRecovery(false);
  };

  const [elapsed, setElapsed] = useState(false);
  const attempt = useCommittedRead(api, async signal => {
    const pending = current.current;
    if (!deadline.current || (pending && terminal(pending))) return;
    const next = await api.get(pending?.pairing_id ?? null, signal);
    return () => acceptStatus(next);
  }, () => { setCodesMatch(false); setFailed(true); });

  const run = async (action: 'open' | CompanionPairingAction) => {
    if (confirmationInFlight.current || (action !== 'open' && elapsed)) return false;
    const previous = current.current;
    if (action !== 'open' && previous === null) return;
    if (action === 'confirm' && (!codesMatch || busy || failed || status !== previous
      || previous?.state !== 'awaiting_confirmation' || Date.now() >= deadline.current)) return;
    attempt.pause();
    operation.current?.abort();
    const controller = new AbortController();
    operation.current = controller;
    const binding = bridgeTransportStore.getState().session;
    const version = ++epoch.current;
    if (action === 'confirm') confirmationInFlight.current = true;
    setBusy(true);
    setFailed(false);
    setCodesMatch(false);
    if (action === 'open') {
      const owner = onboarding.getState();
      const label = owner.connected ? owner.snapshot?.creator_label : null;
      expectedAccount.current = label?.creator_id === creatorAccountId ? label.display_name ?? label.username : null;
      current.current = null;
      setStatus(null);
      setElapsed(false);
      deadline.current = Date.now() + WINDOW_LIMIT_MS;
      setOpeningWindow(true);
    }
    try {
      const next = action === 'open'
        ? await api.open(creatorAccountId, controller.signal)
        : await api.change(previous!.pairing_id, action, previous!.version, controller.signal);
      if (controller.signal.aborted || epoch.current !== version) return false;
      if (binding !== bridgeTransportStore.getState().session) { attempt.refresh(); return false; }
      acceptStatus(next);
      return true;
    } catch {
      if (!controller.signal.aborted && epoch.current === version) { setFailed(true); attempt.refresh(); }
      return false;
    } finally {
      if (action === 'confirm') confirmationInFlight.current = false;
      attempt.resume();
      if (!controller.signal.aborted && epoch.current === version) {
        setBusy(false);
        if (action === 'open') setOpeningWindow(false);
      }
    }
  };

  const connect = async () => {
    if (openingRef.current || !canStart) return;
    openingRef.current = true;
    setOpening(true);
    setEntryError(null);
    try {
      const failure = desktopInteractionFailure(await onboarding.begin('browser.pair'));
      if (failure) throw Error(failure);
    }
    catch { setEntryError('The browser connection request could not be opened.'); }
    finally { openingRef.current = false; setOpening(false); }
  };

  useEffect(() => {
    if (elapsed || (!openingWindow && (!status || terminal(status)))) return;
    const timer = setTimeout(() => {
      setElapsed(true);
      setCodesMatch(false);
      attempt.restart();
    }, Math.max(0, deadline.current - Date.now()));
    return () => clearTimeout(timer);
  }, [status, openingWindow, elapsed, attempt]);

  const approved = status?.state === 'admitted' && !listFeedback?.busy && !listFeedback?.failed &&
    listFeedback?.pins?.some(pin => pin.pairing_id === status.pairing_id && pin.generation === status.generation);
  const active = status !== null && !terminal(status);
  const awaiting = active && status.state === 'awaiting_confirmation';
  const starting = active || openingWindow || pendingPairing || opening;
  const checkingMessages = useSyncExternalStore(bridgeTransportStore.subscribe, () => catchingUp(bridgeTransportStore.getState()));
  const connected = Boolean(connectedCount);

  useEffect(() => {
    if (!active && !openingWindow) {
      setRemainingSeconds(null);
      return;
    }
    const update = () => {
      setRemainingSeconds(Math.max(0, Math.ceil((deadline.current - Date.now()) / 1000)));
    };
    update();
    // A local countdown for display; it never reads remote state.
    const timer = setInterval(update, 1000);
    return () => clearInterval(timer);
  }, [active, openingWindow, status?.pairing_id, status?.expires_at]);

  // The status names the most important current fact: a link problem, then what
  // the extension itself reports, then a healthy link. A running attempt reads
  // as connecting rather than as not connected. While the app itself has no
  // connection, nothing is known about the extension, and the header says why.
  const sectionStatus: SectionStatus<(typeof BROWSER_STATUS_LABELS)[number]> | null = !appConnected ? null : starting
    ? { label: 'Connecting', tone: 'info' }
    : connected
      ? { label: browserSummary(connection, browser, checkingMessages), tone: connection === 'unknown' || connection === 'applying_settings' ? 'default'
        : connection !== 'connected' || browser?.legal_review_required || browser && browser.site_access !== 'granted' ? 'warning'
          : browser?.capture === 'active' && !checkingMessages ? 'success' : 'default' }
      : connectedCount === null
        ? !embedded && (lastKnownCount !== null || listFeedback?.failed)
          ? { label: 'Needs attention', tone: 'warning' }
          : null
        : { label: 'Not connected', tone: 'default' };

  const attemptFeedback = approved ? connection === 'connected' ? 'Extension connected.' : 'Connection approved. Waiting for the extension.'
      : status && terminal(status) ? status.state === 'expired' ? PAIRING_EXPIRED
          : status.state === 'revoked' ? 'This browser extension was disconnected.'
            : status.state === 'declined' ? 'Connection declined.'
              : 'Connection cancelled.' : starting && !manualRecovery && !pairingFeedback ? 'Waiting for the extension…' : null;
  const unavailable = listFeedback?.unavailable || browserFeedback === startupText(closedInbox);
  const feedback = [...new Set([
    browserFeedback,
    listFeedback?.failed && !listFailure ? 'Checking connected extensions…' : null,
    pairingFeedback?.message ?? entryError,
    failed && !manualRecovery ? 'The app can’t check the connection right now.' : null,
  ].filter((text): text is string => text !== null))].join(' ') || null;
  const canCompare = !connected && !pendingPairing && (!canStart || Boolean(entryError));
  const showOptionsInline = canCompare && (lastKnownCount === 0
    || lastKnownCount === null && !listFeedback?.failed);
  const openOptions = () => {
    setFailed(false);
    setManualRecovery(true);
  };
  const optionsAction = (leading = false) => <Button aria-label={status?.state === 'expired' ? 'Connect again' : 'Connection options'} disabled={interrupted} onClick={openOptions}
    // Leading the row, the label rather than the button padding lines up with the text column.
    sx={leading ? { marginInlineStart: `-${componentTokens.MuiButton.textInset.medium}px` } : undefined}>{status?.state === 'expired' ? 'Connect again' : 'Options'}</Button>;
  useEffect(() => {
    if (!feedback) setShowFeedback(false);
  }, [feedback]);
  const expiration = remainingSeconds === null ? null : (
    <Typography variant="body2" sx={{ color: 'text.secondary', fontVariantNumeric: 'tabular-nums' }}>
      {elapsed ? 'Checking the connection…' : (awaiting ? 'Code expires in ' : 'Time left: ') + remainingLabel(remainingSeconds) + '.'}
    </Typography>
  );

  return (
    <Stack
      data-journey-state="desktop.extension_pairing"
      data-pairing-active={starting ? 'true' : undefined}
      data-pairing-path={active ? 'operator-compared' : 'desktop-task'}
      spacing={1.5}
    >
      {!embedded && <SectionHeader
        icon={<ExtensionOutlined />}
        menu={disconnectItems ?? undefined}
        failure={listFailure}
        status={listFailure && !connected ? null : sectionStatus}
        statusLabels={BROWSER_STATUS_LABELS}
        title="Browser extension"
        summary={!connected && connectedCount === 0 ? 'Connect the extension to this app' : undefined}
      />}
      {embedded && sectionStatus && <Typography role="status">{sectionStatus.label}</Typography>}
      <AdmittedPairings
        api={api}
        browserApi={browserApi}
        connection={appConnected ? connection : null}
        creatorAccountId={creatorAccountId}
        onBrowserFeedback={setBrowserFeedback}
        onFeedback={setListFeedback}
        onMenu={setDisconnectItems}
      />
      <Box data-browser-feedback sx={{ minWidth: 0, mt: '0 !important' }}>
        {(canStart || showOptionsInline) && (
          <Stack data-pairing-actions direction="row" spacing={1} useFlexGap
            sx={{ flexWrap: 'wrap', alignItems: 'flex-start', pt: 1,
              '& > button': { maxWidth: '100%', overflowWrap: 'anywhere' } }}>
            {canStart && <Button size="small" disabled={opening || manualRecovery || interrupted || !desktop.connected} onClick={() => void connect()}
              variant={connected && !entryError ? 'text' : 'contained'}
              startIcon={connected && !entryError ? <AddOutlined /> : undefined}
              // The icon, not the button padding, lines up with the text column.
              sx={connected && !entryError ? { marginInlineStart: '-3px' } : undefined}>
              {pendingPairing ? 'Continue connecting' : connected && !entryError ? 'Connect another extension' : 'Connect extension'}
            </Button>}
            {showOptionsInline && optionsAction(!canStart)}
          </Stack>
        )}
        <Stack data-reserved-region="browser-feedback" direction="row" spacing={1} useFlexGap aria-live="polite"
          sx={{ minHeight: '1.25rem', flexWrap: 'wrap', alignItems: 'flex-start' }}>
          {listFailure && !lastKnownCount && <Missing failure={listFailure}><ReadShape kind="text" width="9rem" /></Missing>}
          {attemptFeedback && <Typography data-region-content variant="body2" role="status"
            sx={{ color: 'text.secondary', lineHeight: '1.25rem', overflowWrap: 'anywhere' }}>{attemptFeedback}</Typography>}
          {unavailable ? <StartupStatus message={startupText(closedInbox)} /> : feedback && <Button data-region-content size="small" onClick={() => setShowFeedback(true)}
            sx={{ minWidth: 0, minHeight: '1.25rem', p: 0, lineHeight: '1.25rem', color: 'text.secondary' }}>Browser alert</Button>}
        </Stack>
      </Box>
      <Dialog open={showFeedback && Boolean(feedback)} onClose={() => setShowFeedback(false)} aria-labelledby="browser-alert-title">
        <DialogTitle id="browser-alert-title">Browser alert</DialogTitle>
        <DialogContent><DialogContentText role="alert">{feedback}</DialogContentText></DialogContent>
        <DialogActions sx={{ flexWrap: 'wrap', gap: 0.5 }} disableSpacing>
          {canCompare && !showOptionsInline && optionsAction()}
          <Button onClick={() => setShowFeedback(false)}>Close</Button>
        </DialogActions>
      </Dialog>
      <Dialog open={manualRecovery} onClose={() => {
        if (active && !busy && !elapsed && !interrupted) void run('cancel');
        else if (!busy) setManualRecovery(false);
      }} aria-labelledby="pairing-options-title" fullWidth maxWidth="sm" scroll={narrowDialog ? 'body' : 'paper'}
        slotProps={{ container: { sx: { alignItems: 'flex-start' } },
          paper: { sx: { verticalAlign: 'top', m: { xs: 1, sm: 4 }, width: { xs: 'calc(100% - 16px)' },
          maxWidth: { xs: 'calc(100% - 16px)', sm: 'sm' } } } }}>
        <DialogTitle id="pairing-options-title" sx={{ overflowWrap: 'anywhere' }}>
          {failed ? 'Extension connection' : awaiting ? 'Confirm the connection' : active || openingWindow
            ? 'Connect the extension to this app' : 'Connect another browser profile'}
        </DialogTitle>
        <DialogContent>
          {!active && !openingWindow && !failed && <DialogContentText>
            Use code comparison when this app cannot reach the browser profile containing your extension.
          </DialogContentText>}
          {awaiting && <Stack spacing={1} useFlexGap>
            <DialogContentText variant="body2" data-comparison={comparison} sx={{ display: 'grid',
              '&::before': { content: 'attr(data-comparison)', visibility: 'hidden', gridArea: '1 / 1' } }}>
              <span style={{ gridArea: '1 / 1' }}>{elapsed || failed ? 'Wait for the connection check to finish.' : comparison}</span>
            </DialogContentText>
            <Typography variant="body2" sx={{ color: 'text.secondary' }}>Desktop code</Typography>
            <Typography aria-label={failed || elapsed ? undefined : 'Connection comparison code'} variant="h4"
              sx={(theme) => ({ fontFamily: theme.brandTypography.displayNumeric, fontVariantNumeric: 'tabular-nums', overflowWrap: 'anywhere' })}>
              {failed || elapsed ? '••• •••' : `${status.comparison_code!.slice(0, 3)} ${status.comparison_code!.slice(3)}`}
            </Typography>
            {expiration}
            {expectedAccount.current && !failed && <Typography variant="body2" sx={{ overflowWrap: 'anywhere' }}>
              Creator account: {expectedAccount.current}
            </Typography>}
            <FormControlLabel control={<Checkbox checked={codesMatch} disabled={busy || failed || elapsed}
              onChange={(event) => setCodesMatch(event.target.checked)} />} label="The codes match" />
          </Stack>}
          {!awaiting && (active || openingWindow) && expiration}
          {active && !awaiting && !failed && <DialogContentText variant="body2">
            Open Connection details in your extension settings to see the code.
          </DialogContentText>}
          {!failed && ((active || openingWindow) && !awaiting) && (
            <Box sx={{ '& .onboarding-status:not(:empty)': { color: 'text.secondary', overflowWrap: 'anywhere' } }}>
              <OnboardingStatus tone="pending">{openingWindow ? 'Checking the connection…' : 'Waiting for the extension…'}</OnboardingStatus>
            </Box>
          )}
        </DialogContent>
        <DialogActions sx={{ flexWrap: 'wrap', gap: 0.5, '& > button': { px: { xs: 0.5, sm: 2 }, minWidth: 0, maxWidth: '100%', overflowWrap: 'anywhere' } }} disableSpacing>
          <Button disabled={busy || (active && (elapsed || interrupted))} onClick={() => active ? void run('cancel') : setManualRecovery(false)}>
            {active ? 'Cancel' : 'Close'}
          </Button>
          {awaiting && <>
            <Button disabled={busy || failed || elapsed || interrupted} onClick={() => void run('decline')}>Codes don’t match</Button>
            <Button disabled={busy || failed || elapsed || interrupted || !codesMatch} onClick={() => void run('confirm')} variant="contained">
              Confirm connection
            </Button>
          </>}
          {!active && !openingWindow && !failed && <Button disabled={busy || interrupted || !desktop.connected}
            onClick={() => { setEntryError(null); void run('open'); }}>
            Compare connection codes
          </Button>}
        </DialogActions>
        {failed && <DialogContent sx={{ pt: 0 }}>
          <OnboardingStatus tone="pending">Checking the connection…</OnboardingStatus>
        </DialogContent>}
      </Dialog>
    </Stack>
  );
}

function AdmittedPairings({ api, browserApi, connection, creatorAccountId, onBrowserFeedback, onFeedback, onMenu }: {
  api: CompanionPairingApi;
  browserApi: BrowserControlApi;
  connection: ExtensionConnection | null;
  creatorAccountId: string;
  onBrowserFeedback: (text: string | null) => void;
  onFeedback: (feedback: PairingListFeedback | null) => void;
  /** Disconnecting is rare, so each linked extension's disconnect sits in the section menu. */
  onMenu: (items: readonly SectionMenuItem[] | null) => void;
}) {
  const [pins, setPins] = useState<CompanionPairingStatus[]>([]);
  const [failed, setFailed] = useState<PairingListFeedback['failed']>(null);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState<CompanionPairingStatus | null>(null);
  const [checked, setChecked] = useState(false);
  const interrupted = useInterrupted();
  const operation = useRef<AbortController | null>(null);
  const { isCreator } = usePermissions();
  const [unavailable, setUnavailable] = useState(false);
  useEffect(() => () => onFeedback(null), [onFeedback]);
  const browser = useSyncExternalStore(bridgeTransportStore.subscribe, () => bridgeTransportStore.getState().agent?.browser ?? null);
  useRevealHold(!checked);
  const list = useCommittedRead(api, async signal => {
    setBusy(true);
    const values = await api.pins(signal);
    if (values.some(pin => pin.creator_account_id !== creatorAccountId || pin.state !== 'admitted')) {
      throw new Error('Connection scope changed.');
    }
    return () => {
      setPins(values);
      setFailed(null);
      setBusy(false);
      setChecked(true);
    };
  }, () => { setFailed('read'); setBusy(false); setChecked(true); });
  useLayoutEffect(() => {
    onFeedback({ pins: checked ? pins : null, failed, unavailable, busy });
  }, [checked, pins, failed, unavailable, busy, onFeedback]);
  useEffect(() => () => operation.current?.abort(), []);
  const revoke = async (pin: CompanionPairingStatus) => {
    list.pause();
    operation.current?.abort();
    const controller = new AbortController();
    operation.current = controller;
    const binding = bridgeTransportStore.getState().session;
    setBusy(true);
    setConfirming(null);
    try {
      setUnavailable(false);
      await api.revoke(pin.pairing_id, pin.version, controller.signal);
      if (controller.signal.aborted || binding !== bridgeTransportStore.getState().session) return;
      const next = pins.filter((value) => value.pairing_id !== pin.pairing_id);
      setPins(next);
      setFailed(null);
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof InboxCommandRefused && error.reason === 'unavailable') setUnavailable(true);
      else setFailed('action');
    } finally { if (!controller.signal.aborted) setBusy(false); list.resume(); }
  };
  useEffect(() => {
    onMenu(pins.length === 0 ? null : pins.map((pin, index) => ({
      label: pins.length === 1 ? 'Disconnect browser extension' : `Disconnect linked extension ${index + 1}`,
      destructive: true,
      disabled: busy || interrupted,
      onSelect: () => setConfirming(pin),
    })));
  }, [busy, interrupted, onMenu, pins]);
  useEffect(() => () => onMenu(null), [onMenu]);
  return (
    <>
      {pins.length > 0 && (
        <ReservedRegion grow id="browser-facts" size={{ xs: 0, sm: 0 }}><BrowserExtensionControls
          api={browserApi}
          creatorAccountId={creatorAccountId}
          browser={browser}
          canManage={isCreator}
          connection={connection}
          onFeedback={onBrowserFeedback}
        /></ReservedRegion>
      )}
      <Dialog open={confirming !== null} onClose={() => setConfirming(null)}>
        <DialogTitle>Disconnect the browser extension?</DialogTitle>
        <DialogContent>
          <DialogContentText>
            New messages stop reaching this app until you connect it again.
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setConfirming(null)}>Cancel</Button>
          <Button
            color="error"
            disabled={interrupted}
            onClick={() => { if (confirming) void revoke(confirming); }}
            variant="contained"
          >
            Disconnect
          </Button>
        </DialogActions>
      </Dialog>
    </>
  );
}

/** Browser extension section of Settings: connection status, pairing, and disconnect. */
export function CompanionPairingControls({ api = companionPairingApi, browserApi = browserControlApi, onboarding = desktopOnboardingApi, embedded = false }: {
  api?: CompanionPairingApi;
  browserApi?: BrowserControlApi;
  onboarding?: DesktopOnboardingApi;
  embedded?: boolean;
}) {
  const { canViewSettings } = usePermissions();
  const { agent, creatorAccountId, connection } = useSyncExternalStore(
    bridgeTransportStore.subscribe,
    bridgeTransportStore.getState,
    bridgeTransportStore.getState,
  );
  return (
    <Panel emphasis={embedded ? 'quiet' : 'secondary'} sx={embedded ? {
      p: 0,
      '& [data-reserved-region]': { minBlockSize: 0, minHeight: 0 },
      '& [data-reading-viewport]': { height: 'auto' },
      // The reserved feedback line ends the card and stands in for most of its bottom padding.
    } : canViewSettings && creatorAccountId ? { pb: 1.5 } : undefined}>
      {canViewSettings && creatorAccountId ? (
        <PairingAttemptControls
          key={creatorAccountId}
          api={api}
          appConnected={connection === 'connected'}
          browserApi={browserApi}
          onboarding={onboarding}
          connection={extensionConnection(agent?.creator_account_id === creatorAccountId ? agent : null)}
          creatorAccountId={creatorAccountId}
          embedded={embedded}
        />
      ) : (
        <>
          <SectionHeader icon={<ExtensionOutlined />} title="Browser extension" />
          <Alert severity="info" sx={quietNoteSx}>Finish setting up the desktop app before connecting the browser extension.</Alert>
        </>
      )}
    </Panel>
  );
}
