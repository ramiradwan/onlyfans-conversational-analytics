import HistoryOutlined from '@mui/icons-material/HistoryOutlined';
import PlayCircleOutlined from '@mui/icons-material/PlayCircleOutlined';
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  FormControlLabel,
  Stack,
  Switch,
  Typography,
  useMediaQuery,
} from '@mui/material';
import { useEffect, useId, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { Panel, quietNoteSx, SectionHeader, SettingRow, useRevealHold } from './ui';
import { Missing, ReadSign, Unavailable } from './ui/Missing';
import { ReadShape } from './ui/ReadShape';

import { useStartupMessage } from '../hooks/useStartupMessage';
import { StatusLine } from './ui/ReservedRegion';
import { historyRequestRecovery, recoveryClass } from '../../shared-setup/recovery.js';
import { useSettingsRead } from '../hooks/useCommittedRead';
import { usePermissions } from '../hooks/usePermissions';
import type { HistorySettings } from '../protocol';
import { browserControlApi, type BrowserControlApi } from '../services/browserControlApi';
import { answered, desktopOnboardingApi, selectAnalysisReadiness, type DesktopOnboardingApi } from '../services/desktopOnboarding';
import { focusDesktopWindow } from '../services/desktopWindow';
import { historyRecoveryJournal, type HistoryChange, type HistoryBaseline, type HistoryRecoveryJournal } from '../services/historyRecovery';
import {
  historySettingsApi as defaultHistorySettingsApi,
  HistorySettingsApiError, historyFailure,
  type HistorySettingsApi,
} from '../services/historySettingsApi';
import type { Failure } from '../services/startupCopy';
import { LoadingCaption } from './ui/Skeletons';
import { StartupStatus } from './ui/StartupStatus';
import { InboxCommandRefused } from '../services/startupReadiness';
import { bridgeTransportStore, isInterrupted, type BridgeTransportStore } from '../store/transportStore';
import { presentHistory } from '../utils/historyPresentation';
import { extensionConnection } from '../utils/statusCopy';

const HISTORY_PURPOSE = 'Use older messages to see results sooner.';
const PERMISSION_PURPOSE = 'Older messages start syncing after you allow access in your browser.';
const STARTING_HISTORY = 'Starting message history…';
const ADDING_HISTORY = 'Adding older messages. Message counts update as they arrive.';
const WAITING_FOR_EXTENSION = 'Available once the browser extension is connected.';
const ALLOW_BROWSER_ACCESS = 'Allow browser access';
const HISTORY_ROW_ACTIONS = [ALLOW_BROWSER_ACCESS];
// The Settings row reserves room for the longer descriptions an extension push can bring.
const SETTINGS_HISTORY_STATUS = [ADDING_HISTORY, PERMISSION_PURPOSE, HISTORY_PURPOSE, WAITING_FOR_EXTENSION,
  'History collection is waiting for the browser extension to connect.',
  'Waiting for the extension to apply message history settings.'];
const HISTORY_CONSENT_POINTS = [
  'Read-only: it never sends messages or changes your account.',
  'Synced message history stays on this computer.',
  'Pause or turn it off at any time.',
];

// Optional promotion is presentation state, scoped to the current account,
// journey and legal policy, not to a disposable desktop session generation.
const dismissedReviews = new WeakMap<HistorySettingsApi, Set<string>>();
function rememberDismissal(api: HistorySettingsApi, scope: string) {
  let scopes = dismissedReviews.get(api);
  if (!scopes) { scopes = new Set(); dismissedReviews.set(api, scopes); }
  scopes.add(scope);
  if (scopes.size > 128) scopes.delete(scopes.values().next().value!);
}

export interface MessageHistoryControlsProps {
  api?: HistorySettingsApi;
  browserApi?: BrowserControlApi;
  desktopApi?: DesktopOnboardingApi;
  store?: BridgeTransportStore;
  reviewCreatorId?: string;
  continuation?: boolean;
  recoveryJournal?: HistoryRecoveryJournal;
  onStatusLabelChange?: (label: string | null) => void;
}

interface PermissionReturn {
  creatorId: string;
  journeyId: string;
  generation: string;
  expires: number;
  delivered: boolean;
}

const CHANGE_UNCONFIRMED = 'Your change hasn’t been confirmed.';

function sameEffect(change: HistoryChange, next: HistorySettings): boolean {
  const before = change.before;
  if (next.creator_account_id !== before.creator_account_id
    || next.consent_policy_version !== before.consent_policy_version
    || next.desired_state !== change.desired) return false;
  if (change.desired === 'revoked') {
    return next.consent_revision === null && next.authorized_platform_creator_id === null;
  }
  if (next.recent_window_days !== before.recent_window_days || next.page_size !== before.page_size
    || next.pages_per_wake !== before.pages_per_wake || next.request_interval_ms !== before.request_interval_ms
    || next.retry_limit !== before.retry_limit) return false;
  if (change.acceptConsent) {
    return next.consent_revision !== null && next.consent_revision !== before.consent_revision
      && next.authorized_platform_creator_id !== null
      && (before.authorized_platform_creator_id === null
        || next.authorized_platform_creator_id === before.authorized_platform_creator_id);
  }
  return next.consent_revision === before.consent_revision
    && next.authorized_platform_creator_id === before.authorized_platform_creator_id;
}

function settingsIdentity(value: HistoryBaseline | null): string | null {
  return value === null ? null : JSON.stringify([value.creator_account_id, value.settings_revision,
    value.consent_policy_version, value.consent_revision, value.authorized_platform_creator_id]);
}

/** Shared history consent, permission, progress and management controls. */
export function MessageHistoryControls({ api = defaultHistorySettingsApi, browserApi = browserControlApi,
  desktopApi = desktopOnboardingApi, store = bridgeTransportStore, reviewCreatorId, continuation = false,
  recoveryJournal, onStatusLabelChange }: MessageHistoryControlsProps) {
  const { canManageHistorySync } = usePermissions();
  const narrowDialog = useMediaQuery(theme => theme.breakpoints.down('sm'));
  const transport = useSyncExternalStore(
    store.subscribe,
    store.getState,
    store.getState,
  );
  const [loadedSettings, setSettings] = useState<HistorySettings | null>(null);
  const latest = useRef<HistorySettings | null>(null);
  const accountId = reviewCreatorId ?? transport.creatorAccountId;
  const settings = loadedSettings && (accountId === null || loadedSettings.creator_account_id === accountId)
    ? loadedSettings : null;
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [readError, setReadError] = useState<Failure | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [consentSelection, setConsentSelection] = useState<string | null>(null);
  const [revokeSelection, setRevokeSelection] = useState<string | null>(null);
  const identity = settingsIdentity(settings);
  const consentAccepted = identity !== null && consentSelection === identity;
  const confirmRevoke = identity !== null && revokeSelection === identity;
  const [localPendingChange, setPendingChange] = useState<HistoryChange | null>(null);
  const [refusedIdentity, setRefusedIdentity] = useState<string | null>(null);
  const [recoveryWake, setRecoveryWake] = useState(0);
  const [openReview, setOpenReview] = useState<string | null>(null);
  const continuationHeading = useRef<HTMLHeadingElement>(null);
  const [dismissedReview, setDismissedReview] = useState<string | null>(null);
  // Settings asks for consent in a dialog opened from the switch. It stays with the account it was opened for,
  // and a settings change underneath only resets its checkbox, which is scoped to the exact settings.
  const [consentDialog, setConsentDialog] = useState<string | null>(null);
  const dialogScope = settings?.creator_account_id ?? null;
  const consentTitleId = useId();
  const consentWarningId = useId();
  const desktop = useSyncExternalStore(desktopApi.subscribe, desktopApi.getState, desktopApi.getState);
  const journal = recoveryJournal ?? historyRecoveryJournal(api, defaultHistorySettingsApi);
  const savedChange = useSyncExternalStore(journal.subscribe, journal.getState, journal.getState);
  const currentOwnerScope = (owner = desktopApi.getState(), creator = store.getState().creatorAccountId) =>
    owner.connected && owner.snapshot?.local_ready
      && owner.snapshot.analysis_readiness?.availability === 'current'
      && owner.snapshot.analysis_readiness.creator_account_id === accountId
      && creator === accountId ? owner.snapshot.journey_id : null;
  const ownerScope = currentOwnerScope(desktop, transport.creatorAccountId);
  const savedForAccount = savedChange !== null && savedChange.before.creator_account_id === accountId;
  const savedForScope = savedForAccount && ownerScope !== null && savedChange.journeyId === ownerScope
    && settings !== null && savedChange.before.consent_policy_version === settings.consent_policy_version;
  const pendingChange = savedForScope ? savedChange : localPendingChange;
  const pendingScopeCheck = savedForAccount && !savedForScope && ownerScope === null;
  const [permissionReturn, setPermissionReturn] = useState<PermissionReturn | null>(null);
  const consumedPermissionReturn = useRef<PermissionReturn | null>(null);
  const permissionRequest = useRef<AbortController | null>(null);
  const [openingPermission, setOpeningPermission] = useState(false);
  const mutation = useRef<AbortController | null>(null);
  const review = reviewCreatorId !== undefined;
  // What is shown goes by the last answers. A command needs both connections.
  const reviewCurrent = (shown = false) => {
    if (!review) return true;
    const current = store.getState();
    const owner = desktopApi.getState();
    const readiness = selectAnalysisReadiness(owner, reviewCreatorId);
    const browser = current.agent?.browser;
    return current.creatorAccountId === reviewCreatorId && (shown || current.connection === 'connected')
      && current.agent?.creator_account_id === reviewCreatorId && extensionConnection(current.agent) === 'connected'
      && (shown ? answered(owner) : owner.connected) && owner.snapshot?.generation === desktop.snapshot?.generation
      && owner.snapshot?.journey_id === desktop.snapshot?.journey_id
      && readiness.availability === 'current' && readiness.value?.commercial_authority === 'active'
      && readiness.value?.analysis_admission === 'admitted'
      && browser?.capture === 'active' && browser.site_access === 'granted' && !browser.legal_review_required;
  };
  const reviewAvailable = reviewCurrent(true);
  const reviewJourney = review ? desktop.snapshot?.journey_id : undefined;
  useEffect(() => {
    setBusy(false);
    setPendingChange(null);
    setRefusedIdentity(null);
    setRevokeSelection(null);
    setConsentSelection(null);
    return () => { mutation.current?.abort(); mutation.current = null; };
  }, [review, reviewCreatorId, reviewJourney, transport.creatorAccountId]);

  const currentAccount = (value: HistoryBaseline) => {
    const current = store.getState().creatorAccountId;
    const owner = desktopApi.getState().snapshot;
    return current !== null && current === value.creator_account_id && current === accountId
      && (!review || owner?.journey_id === reviewJourney && owner?.analysis_readiness?.creator_account_id === value.creator_account_id);
  };
  const currentChange = (change: HistoryChange) => currentAccount(change.before)
    && (!('journeyId' in change) || currentOwnerScope() === change.journeyId);
  const acceptSnapshot = (next: HistorySettings) => {
    if ((accountId !== null && next.creator_account_id !== accountId)
      || store.getState().creatorAccountId !== transport.creatorAccountId
      || (latest.current !== null && (latest.current.creator_account_id !== next.creator_account_id
        || latest.current.settings_revision > next.settings_revision))) return false;
    latest.current = next;
    setReadError(null);
    setSettings(next);
    return true;
  };

  // Only a current, changed owner snapshot can settle an interrupted write.
  // A read of the old revision does not prove a delayed request never committed.
  const reconcileChange = async (change: HistoryChange, signal: AbortSignal, refused = false) => {
    try {
      const next = await api.get(signal);
      if (signal.aborted || !currentChange(change) || !currentAccount(next)
        || next.settings_revision < change.before.settings_revision
        || (!refused && next.settings_revision === change.before.settings_revision
          && next.consent_policy_version === change.before.consent_policy_version)) return false;
      if (!acceptSnapshot(next)) return false;
      if (sameEffect(change, next)) {
        setError(null);
        if (change.desired === 'revoked') store.clearMessageCache();
      } else if (refused && settingsIdentity(next) === settingsIdentity(change.before)) {
        setRefusedIdentity(settingsIdentity(next));
        setError('The app couldn’t change message history settings.');
      } else {
        setError('Message history settings changed.');
      }
      journal.clear(change);
      setPendingChange(null);
      return true;
    } catch (cause) {
      // The read failed; only a transport failure is eligible for a timed retry.
      if (!signal.aborted && historyFailure(cause) !== 'transport') throw cause;
      return false;
    }
  };

  useEffect(() => {
    if (!savedChange || !ownerScope || !settings || busy || mutation.current || !currentAccount(settings)) return;
    // Never resurrect an old account, journey or disclosure decision.
    if (!savedForScope) {
      journal.clear(savedChange);
      return;
    }
    if (settings.settings_revision <= savedChange.before.settings_revision) {
      if (journal.restoredBaseline(savedChange, settings) && journal.clear(savedChange)) {
        // Current settings are authoritative, but the previous outcome is not.
        // A new explicit change still uses the same owner revision guard.
        setError('Your previous change wasn’t confirmed. These are your current settings.');
      } else setError(CHANGE_UNCONFIRMED);
      return;
    }
    if (sameEffect(savedChange, settings)) {
      setError(null);
      if (savedChange.desired === 'revoked') store.clearMessageCache();
    } else setError('Message history settings changed.');
    journal.clear(savedChange);
  }, [journal, savedChange, savedForScope, ownerScope, settings, busy]);

  useEffect(() => {
    if (pendingChange === null) return;
    const wake = () => setRecoveryWake(value => value + 1);
    const visible = () => { if (document.visibilityState === 'visible') wake(); };
    window.addEventListener('focus', wake);
    document.addEventListener('visibilitychange', visible);
    return () => {
      window.removeEventListener('focus', wake);
      document.removeEventListener('visibilitychange', visible);
    };
  }, [pendingChange]);
  const startup = useStartupMessage('inbox');
  const failure = startup ? null : readError;
  const missing = failure && <Missing failure={failure}><ReadShape kind="text" width="75%" /></Missing>;
  useRevealHold(loading && !startup);

  useEffect(() => {
    setOpeningPermission(false);
    return () => {
      permissionRequest.current?.abort();
      permissionRequest.current = null;
    };
  }, [transport.creatorAccountId, desktop.connected, desktop.snapshot?.journey_id, desktop.snapshot?.generation]);

  useEffect(() => {
    if (!permissionReturn) return;
    if (performance.now() >= permissionReturn.expires || !desktop.connected
      || desktop.snapshot?.journey_id !== permissionReturn.journeyId
      || desktop.snapshot.generation !== permissionReturn.generation
      || transport.creatorAccountId !== permissionReturn.creatorId) {
      setPermissionReturn(null);
      return;
    }
    if (permissionReturn.delivered && transport.connection === 'connected'
      && transport.agent?.creator_account_id === permissionReturn.creatorId
      && transport.agent.status === 'connected'
      && transport.agent.browser?.history_permission === 'granted') {
      setPermissionReturn(null);
      if (consumedPermissionReturn.current !== permissionReturn) {
        consumedPermissionReturn.current = permissionReturn;
        void focusDesktopWindow().catch(() => { /* Window focus does not change permission state. */ });
      }
      return;
    }
    const timer = setTimeout(() => setPermissionReturn(null), permissionReturn.expires - performance.now());
    return () => clearTimeout(timer);
  }, [permissionReturn, desktop.connected, desktop.snapshot?.journey_id, desktop.snapshot?.generation,
    transport.creatorAccountId, transport.connection, transport.agent]);

  const historyScope = useMemo(() => ({ api, accountId, reviewJourney, recoveryWake }),
    [api, accountId, reviewJourney, recoveryWake]);
  useSettingsRead(store, 'history', historyScope, true, busy, async signal => {
    try {
      if (pendingChange) return await reconcileChange(pendingChange, signal);
      const next = await api.get(signal);
      if (signal.aborted || mutation.current) return false;
      if ((accountId !== null || transport.session) && !currentAccount(next)) {
        latest.current = null;
        setSettings(null);
        setReadError({ missing: 'history', recovery: 'none' });
        setLoading(false);
        return true;
      }
      if (next.desired_state === 'revoked') store.clearMessageCache();
      if (latest.current?.creator_account_id !== accountId) latest.current = null;
      if (!acceptSnapshot(next)) return false;
      setError(null);
      setLoading(false);
      return next.desired_state === 'not_started' || next.desired_state === next.effective_state;
    } catch (cause) {
      if (signal.aborted) return false;
      const refused = historyFailure(cause) !== 'transport';
      if (refused) { latest.current = null; setSettings(null); store.clearMessageCache(); }
      const status = cause instanceof HistorySettingsApiError ? cause.status : null;
      setReadError({ missing: 'history', recovery: status === 401 || status === 403 ? 'none' : 'invalid',
        answer: status ? String(status) : undefined });
      setLoading(false);
      return refused;
    }
  }, () => {
    setReadError({ missing: 'history', recovery: 'invalid', answer: null });
    setLoading(false);
  });

  const allowBrowserHistory = async (value = settings) => {
    const current = store.getState();
    if (permissionRequest.current || pendingChange || pendingScopeCheck || !canManageHistorySync || !value
      || !currentAccount(value) || !reviewCurrent() || latest.current !== value || !value.consent_revision
      || value.desired_state !== 'running' || current.connection !== 'connected'
      || current.agent?.creator_account_id !== value.creator_account_id
      || current.agent.browser?.history_permission !== 'missing') return;
    const controller = new AbortController();
    permissionRequest.current = controller;
    setOpeningPermission(true);
    setError(null);
    const snapshot = desktop.snapshot;
    const intent: PermissionReturn | null = desktop.connected && snapshot?.journey_id
      && transport.creatorAccountId && transport.agent?.creator_account_id === transport.creatorAccountId
      && transport.agent.browser?.history_permission === 'missing'
      ? { creatorId: transport.creatorAccountId, journeyId: snapshot.journey_id,
        generation: snapshot.generation, expires: performance.now() + 90_000, delivered: false } : null;
    setPermissionReturn(intent);
    try {
      const result = await browserApi.open('history', controller.signal);
      if (controller.signal.aborted) return;
      setPermissionReturn(current => current && current === intent && result === 'delivered'
        ? { ...current, delivered: true } : current === intent ? null : current);
      if (result === 'unreachable') setError('The browser extension is not connected.');
    } catch (cause) {
      if (controller.signal.aborted) return;
      setPermissionReturn(current => current === intent ? null : current);
      setError(cause instanceof InboxCommandRefused ? cause.message : 'The browser permission prompt could not be opened.');
    } finally {
      if (permissionRequest.current === controller) {
        permissionRequest.current = null;
        setOpeningPermission(false);
      }
    }
  };

  const submitChange = async (desired: HistoryChange['desired'], acceptConsent = false) => {
    if (!settings || loading || busy || pendingChange || pendingScopeCheck || mutation.current || !canManageHistorySync
      || refusedIdentity === identity || !currentAccount(settings) || latest.current !== settings || !reviewCurrent()) return;
    const hasReceipt = settings.consent_revision !== null && settings.desired_state !== 'revoked';
    if (desired === 'revoked' ? review || !confirmRevoke || !hasReceipt
      : acceptConsent ? !consentAccepted || hasReceipt || desired !== 'running'
        : !hasReceipt || desired === settings.desired_state || review && (desired !== 'running' || settings.desired_state !== 'paused')) return;
    const requested: HistoryChange = { before: settings, desired, acceptConsent };
    // Record the intent before dispatch, even if the renderer is closed while
    // the request is still outstanding. This marker cannot authorize anything.
    if (ownerScope && currentOwnerScope() !== ownerScope) return;
    const saved = ownerScope ? journal.claim(ownerScope, requested) : null;
    if (ownerScope && !saved && (journal.getState() || desired === 'running')) {
      setError(journal.getState() ? CHANGE_UNCONFIRMED : 'The app could not save the request. No change was sent.');
      return;
    }
    // A local presentation-storage failure must not prevent a creator from
    // pausing or revoking history under the existing revision guard.
    const change = saved ?? requested;
    const controller = new AbortController();
    mutation.current = controller;
    setBusy(true);
    setError(null);
    setConsentSelection(null);
    try {
      const next = desired === 'revoked' ? await api.revoke(settings.settings_revision, controller.signal)
        : await api.update(settings.settings_revision, {
          desired_state: desired,
          consent_policy_version: acceptConsent ? settings.consent_policy_version : null,
          accept_consent: acceptConsent,
          recent_window_days: settings.recent_window_days,
          page_size: settings.page_size,
          pages_per_wake: settings.pages_per_wake,
          request_interval_ms: settings.request_interval_ms,
          retry_limit: settings.retry_limit,
        }, controller.signal);
      if (controller.signal.aborted || !currentChange(change)) return;
      if (!currentAccount(next) || next.settings_revision <= settings.settings_revision || !acceptSnapshot(next)) {
        throw new Error('unconfirmed_history_change');
      }
      journal.clear(change);
      if (sameEffect(change, next)) {
        if (desired === 'revoked') store.clearMessageCache();
        // Preserve the existing Settings gesture, but never open the browser
        // after a read-only reconciliation of a competing or lost write.
        if (!review && desired === 'running' && currentChange(change)) await allowBrowserHistory(next);
      } else {
        setError('Message history settings changed.');
      }
    } catch (cause) {
      if (controller.signal.aborted || !currentChange(change)) return;
      if (cause instanceof InboxCommandRefused) {
        journal.clear(change);
        setError(cause.message);
        return;
      }
      const disposition = historyFailure(cause);
      const refused = recoveryClass(historyRequestRecovery, disposition) === 'authorization_refused';
      let reconciled = false;
      try { reconciled = await reconcileChange(change, controller.signal, refused); }
      catch { /* A rejected read is not evidence about the write. */ }
      if (!reconciled && !controller.signal.aborted && currentChange(change)) {
        if (refused) {
          journal.clear(change);
          setRefusedIdentity(settingsIdentity(settings));
          setError('The app couldn’t change message history settings.');
        } else {
          if (!saved) setPendingChange(change);
          setError(CHANGE_UNCONFIRMED);
        }
      }
    } finally {
      if (mutation.current === controller) {
        mutation.current = null;
        setRevokeSelection(null);
        setBusy(false);
      }
    }
  };

  const update = (desired: 'running' | 'paused', acceptConsent = false) => submitChange(desired, acceptConsent);
  const revoke = () => submitChange('revoked');
  const controlsDisabled = loading || busy || pendingChange !== null || pendingScopeCheck || accountId === null
    || transport.creatorAccountId !== accountId || refusedIdentity === identity && identity !== null || isInterrupted(transport);

  const hasConsent = settings !== null
    && settings.consent_revision !== null
    && settings.desired_state !== 'revoked';
  const paused = hasConsent && settings.desired_state === 'paused';
  const agent = transport.agent;
  const waitingForExtension = settings !== null && !hasConsent && (!agent || extensionConnection(agent) === 'offline');
  const presentation = settings && !pendingChange ? presentHistory(settings, agent, transport.coverage) : null;
  // What the browser does right now is known only over the connection. A setting and what is saved stay.
  const unknown = transport.connection !== 'connected' && !['Off', 'Paused', 'Saved'].includes(presentation?.label ?? 'Off');
  // The Settings index names a history status only when it needs the creator.
  const statusLabel = loading || unknown || presentation?.tone !== 'warning' ? null : presentation.label;
  useEffect(() => {
    onStatusLabelChange?.(statusLabel);
  }, [onStatusLabelChange, statusLabel]);
  const permissionNeeded = hasConsent && settings.desired_state === 'running'
    && agent?.creator_account_id === accountId && agent?.browser?.history_permission === 'missing';
  const reviewScope = continuation && settings && reviewJourney && accountId
    ? JSON.stringify([accountId, reviewJourney, settings.consent_policy_version]) : null;
  const dismissed = reviewScope !== null && (dismissedReview === reviewScope
    || dismissedReviews.get(api)?.has(reviewScope) === true);
  const reviewNeeded = !hasConsent || paused || permissionNeeded;
  const dialogOpen = continuation && reviewScope !== null && openReview === reviewScope
    && reviewAvailable && (reviewNeeded || busy || pendingChange !== null);
  const canUseActions = canManageHistorySync && !waitingForExtension && reviewAvailable && !loading && settings !== null;
  useEffect(() => {
    if (openReview !== null && (!reviewAvailable || openReview !== reviewScope
      || !reviewNeeded && !busy && pendingChange === null)) setOpenReview(null);
  }, [openReview, reviewAvailable, reviewScope, reviewNeeded, busy, pendingChange]);
  // Consent or another account ends the dialog, so a later turn-off or a return to this account never reopens it.
  useEffect(() => { if (hasConsent) setConsentDialog(null); }, [hasConsent]);
  useEffect(() => () => setConsentDialog(null), [accountId]);

  const consentDetails = (
    <>
      <Box component="ul" sx={{ color: 'text.secondary', m: 0, pl: 2.5, typography: 'body2' }}>
        {HISTORY_CONSENT_POINTS.map((point) => <li key={point}>{point}</li>)}
      </Box>
      <Typography id={consentWarningId} variant="body2" color="text.primary">
        If you turn on history and allow browser access, the extension can automatically make repeated requests
        to OnlyFans for earlier chats and messages. OnlyFans may treat these requests as a breach of its rules.
        Your account, payments and earnings could be at risk.
      </Typography>
    </>
  );
  const consentCheckbox = (
    <FormControlLabel
      control={(
        <Checkbox
          checked={consentAccepted}
          disabled={controlsDisabled}
          slotProps={{ input: { 'aria-describedby': consentWarningId } }}
          onChange={(event) => setConsentSelection(event.target.checked ? identity : null)}
        />
      )}
      label="I allow read-only syncing of my older messages to this computer."
    />
  );
  const loadingStatus = typeof startup === 'string' ? <StartupStatus message={startup} /> : (
    <Box role="status" aria-label="Loading message history settings">
      <LoadingCaption>Checking message history settings…</LoadingCaption>
    </Box>
  );
  const historyFeedback = error && (
    <StatusLine id="history-feedback" essential size={{ xs: 20 }}
      tone={error !== 'Message history settings changed.' ? 'error' : 'secondary'} text={error} />
  );

  if (!continuation) {
    // The switch shows the confirmed setting and pauses or resumes. Turning off withdraws consent, so it sits in the menu.
    const consentOpen = consentDialog !== null && consentDialog === dialogScope && !hasConsent;
    const errorTone = error !== null && error !== 'Message history settings changed.';
    // While the consent dialog is open it carries the feedback, so the row behind it doesn't repeat it.
    const detailText = (consentOpen ? null : error) ?? (waitingForExtension ? WAITING_FOR_EXTENSION
      : !hasConsent ? HISTORY_PURPOSE
        : permissionNeeded ? PERMISSION_PURPOSE
          : unknown ? null
            : presentation?.label === 'Adding messages' ? ADDING_HISTORY : presentation?.detail ?? null);
    const control = permissionNeeded && canUseActions ? (
      <Button key="permission" disabled={controlsDisabled || openingPermission} onClick={() => void allowBrowserHistory()}
        size="small" variant="outlined">
        {ALLOW_BROWSER_ACCESS}
      </Button>
    ) : (
      <Switch
        key="history"
        checked={hasConsent && !paused}
        disabled={!canUseActions || controlsDisabled}
        onChange={() => {
          if (!canUseActions || controlsDisabled) return;
          if (hasConsent) { void update(paused ? 'running' : 'paused'); return; }
          setConsentSelection(null);
          setConsentDialog(dialogScope);
        }}
        slotProps={{ input: { 'aria-label': 'Add older messages' } }}
      />
    );
    return (
      <Panel sx={{ gap: 1.5 }}>
        <SectionHeader
          icon={<HistoryOutlined />}
          menu={hasConsent && canUseActions ? [{
            label: 'Turn off message history',
            destructive: true,
            disabled: controlsDisabled,
            onSelect: () => setRevokeSelection(identity),
          }] : undefined}
          title="Message history" failure={failure}
        />
        {!canManageHistorySync && (
          <Alert severity="info" sx={quietNoteSx}>Only the account owner can change message history.</Alert>
        )}
        {loading ? loadingStatus : missing && !settings ? missing : settings !== null ? (
          <Box data-journey-state="desktop.message_history">
            <SettingRow
              action={control}
              // Trading the switch for the permission button never rewraps the status.
              reserveActions={HISTORY_ROW_ACTIONS}
              detail={<StatusLine id="history-feedback" essential size={{ xs: 20 }} reserveTexts={SETTINGS_HISTORY_STATUS}
                tone={errorTone && !consentOpen ? 'error' : 'secondary'} text={detailText} />}
              title="Add older messages"
            />
          </Box>
        ) : historyFeedback}

        <Dialog aria-labelledby={consentTitleId} onClose={() => { if (!busy) setConsentDialog(null); }} open={consentOpen}>
          <DialogTitle id={consentTitleId}>Turn on message history?</DialogTitle>
          <DialogContent>
            <Stack spacing={1.5}>
              <DialogContentText variant="body2">{HISTORY_PURPOSE}</DialogContentText>
              {consentDetails}
              {consentCheckbox}
              {error && <StatusLine id="history-consent-feedback" essential size={{ xs: 0 }} text={error}
                tone={errorTone ? 'error' : 'secondary'} />}
            </Stack>
          </DialogContent>
          <DialogActions sx={{ flexWrap: 'wrap', gap: 0.5 }} disableSpacing>
            <Button disabled={busy} onClick={() => setConsentDialog(null)}>Not now</Button>
            <Button disabled={!consentAccepted || controlsDisabled} onClick={() => void update('running', true)} variant="contained">
              Turn on message history
            </Button>
          </DialogActions>
        </Dialog>

        <Dialog open={confirmRevoke} onClose={() => !busy && setRevokeSelection(null)}>
          <DialogTitle>Turn off message history?</DialogTitle>
          <DialogContent>
            <DialogContentText>
              Older messages stop syncing. Messages already synced stay on this computer.
            </DialogContentText>
          </DialogContent>
          <DialogActions sx={{ flexWrap: 'wrap', gap: 0.5 }} disableSpacing>
            <Button disabled={busy} onClick={() => setRevokeSelection(null)}>Keep message history on</Button>
            <Button color="error" disabled={controlsDisabled} onClick={() => void revoke()} variant="contained">
              Turn off
            </Button>
          </DialogActions>
        </Dialog>
      </Panel>
    );
  }

  // The dashboard continuation reviews history in a dialog with this primary action.
  const historyAction = !hasConsent ? (
    <Button disabled={!consentAccepted || controlsDisabled} onClick={() => void update('running', true)} variant="contained">
      {review ? 'Allow message history' : 'Turn on message history'}
    </Button>
  ) : permissionNeeded ? (
    <Button disabled={controlsDisabled || openingPermission} onClick={() => void allowBrowserHistory()} variant="contained">
      Allow browser access
    </Button>
  ) : paused ? (
    <Button disabled={controlsDisabled} onClick={() => void update('running')} size="small" startIcon={<PlayCircleOutlined />} variant="outlined">Resume</Button>
  ) : null;

  const controls = (
    <Panel emphasis="quiet" sx={{ gap: 1.5, p: 0 }}>
      {!reviewAvailable && <Unavailable>Message history isn’t available for this account.</Unavailable>}

      {loading ? loadingStatus : settings !== null ? (
        <Stack data-journey-state="desktop.message_history" spacing={1.5}>
          {waitingForExtension ? (
            <Typography variant="body2" sx={{ color: 'text.secondary' }}>{WAITING_FOR_EXTENSION}</Typography>
          ) : !hasConsent ? (
            <>
              {!review && <Typography component="h3" variant="subtitle1">Turn on message history?</Typography>}
              <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                {review ? `${HISTORY_PURPOSE} Your browser may ask you to allow access next.` : HISTORY_PURPOSE}
              </Typography>
              {consentDetails}
            </>
          ) : review && permissionNeeded ? <Typography variant="body2" sx={{ color: 'text.secondary' }}>{PERMISSION_PURPOSE}</Typography> : null}

          {!canManageHistorySync && (
            <Alert severity="info">Only the account owner can change message history.</Alert>
          )}

          {!hasConsent && !waitingForExtension && canManageHistorySync && reviewAvailable && <Box>{consentCheckbox}</Box>}
        </Stack>
      ) : null}
      {historyFeedback}
    </Panel>
  );
  const ready = reviewAvailable && reviewScope !== null && settings !== null && !loading;
  const offer = ready && pendingChange === null && !pendingScopeCheck && (!hasConsent || paused) && !dismissed && settings.desired_state !== 'revoked';
  const quiet = ready && pendingChange === null && !pendingScopeCheck && (!hasConsent || paused) && !offer;
  const acquisitionTitle = presentation?.label === 'Adding messages' ? 'Message history'
    : presentation?.label === 'Starting' || presentation?.label === 'Waiting' && transport.coverage.phase === 'not_started'
      ? STARTING_HISTORY
      : presentation?.label === 'Waiting' ? 'Waiting for message history'
        : presentation?.label === 'Update needed' ? 'Update needed'
          : presentation?.label === 'Account needed' ? 'Open your creator account'
          : presentation?.label === 'Needs attention' || presentation?.label === 'Incomplete' ? 'Message history needs attention'
            : 'Waiting for messages';
  const title = !ready ? 'Waiting for messages'
    : pendingChange !== null || pendingScopeCheck ? 'Checking message history'
      : quiet ? 'Waiting for messages'
        : offer ? paused ? 'Message history is paused' : 'Add older conversations'
          : permissionNeeded ? 'Add older conversations' : acquisitionTitle;
  const detail = (pendingChange !== null || pendingScopeCheck) && ready ? 'Your change hasn’t been confirmed.'
    : offer ? paused ? 'Resume adding older messages when you’re ready.'
      : HISTORY_PURPOSE
      : permissionNeeded && ready ? PERMISSION_PURPOSE
        : ready && presentation?.label === 'Adding messages' ? ADDING_HISTORY
          : ready && acquisitionTitle === STARTING_HISTORY ? null
            : ready && hasConsent && !quiet ? presentation?.detail ?? null
              : 'Results will appear as messages become available.';
  const dismiss = () => {
    if (!reviewScope) return;
    rememberDismissal(api, reviewScope);
    setDismissedReview(reviewScope);
    setOpenReview(null);
  };
  return (
    <>
      <Panel component="section" emphasis="quiet" aria-labelledby="history-continuation-title"
        data-dashboard-task-part={`history:${!ready ? 'loading' : offer ? 'review' : quiet ? 'quiet' : permissionNeeded ? 'permission' : 'acquisition'}`}
        sx={{ p: 0 }}>
        <Stack direction="row" sx={{ alignItems: 'center' }}>
        <Typography ref={continuationHeading} tabIndex={-1} component="h2" id="history-continuation-title" variant="h5"
          sx={{ overflowWrap: 'anywhere' }}>{title}</Typography>
        <ReadSign failure={failure} />
        </Stack>
        {missing ?? (loading && startup ? loadingStatus : detail && <Typography variant="body2" sx={{ color: 'text.secondary' }}>{detail}</Typography>)}
        {offer && <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
          <Button variant="outlined" disabled={controlsDisabled} onClick={() => setOpenReview(reviewScope)}>Review message history</Button>
          <Button onClick={dismiss}>Not now</Button>
        </Stack>}
        {quiet && <Button variant="text" disabled={controlsDisabled} onClick={() => setOpenReview(reviewScope)}
          sx={{ alignSelf: 'flex-start' }}>Message history</Button>}
        {ready && permissionNeeded && !dialogOpen && <Button variant="outlined"
          disabled={controlsDisabled || openingPermission} onClick={() => void allowBrowserHistory()}
          sx={{ alignSelf: 'flex-start' }}>Allow browser access</Button>}
        {error && error !== detail && !dialogOpen && <StatusLine id="history-continuation-feedback" text={error} tone="error" />}
      </Panel>
      <Dialog open={dialogOpen} onClose={() => setOpenReview(null)} aria-labelledby="history-review-title" fullWidth maxWidth="sm"
        scroll={narrowDialog ? 'body' : 'paper'}
        slotProps={{
          paper: { sx: { m: { xs: 1, sm: 4 }, width: { xs: 'calc(100% - 16px)' },
            maxWidth: { xs: 'calc(100% - 16px)', sm: 'sm' } } },
          transition: { onExited: () => {
            if (document.activeElement === document.body) continuationHeading.current?.focus();
          } },
        }}>
        <DialogTitle id="history-review-title" sx={{ overflowWrap: 'anywhere' }}>Add older conversations</DialogTitle>
        <DialogContent>{controls}</DialogContent>
        <DialogActions sx={{ flexWrap: 'wrap', gap: 1, '& > button': { maxWidth: '100%', overflowWrap: 'anywhere' } }} disableSpacing>
          {!hasConsent ? <Button onClick={dismiss}>Not now</Button> : <Button onClick={() => setOpenReview(null)}>Close</Button>}
          {canUseActions && historyAction}
        </DialogActions>
      </Dialog>
    </>
  );
}
