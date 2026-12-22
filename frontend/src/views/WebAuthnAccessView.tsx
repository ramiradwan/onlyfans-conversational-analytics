import { useEffect, useRef, useState, useSyncExternalStore } from 'react';

import type { DesktopState } from '../../onboarding/client.js';
import { authorityRecoveryView, type RecoveryAction } from '../../shared-setup/authority-recovery.js';
import { nativePasskeyPresentation, passkeyPermissionMessage, passkeyWindow } from '../../shared-setup/passkey-window.js';
import { invalidateSavedEntry } from '../../shared-setup/saved-data-entry';
import {
  AccessFollower, EnrollmentOutcomeError, lapsedAccess, LoginOutcomeError, PASSKEY_STATUS_RETRY_DELAYS, WebAuthnStatusError, webauthnApi,
  type AccessState, type PushedAccess, type WebAuthnApi,
} from '../../shared-setup/webauthn';
import { AuthorityRecoveryTask } from '../components/AuthorityRecoveryTask';
import { OnboardingPasskeyTask } from '../components/OnboardingPasskeyTask';
import type { AuthorityRecoveryApi } from '../services/desktopOnboarding';
import { usePasskeyOpen } from '../services/usePasskeyOpen';

const noDesktop: DesktopState = { snapshot: null, pending: null, connected: false, error: null };
const noSubscribe = () => () => {};
const noState = () => noDesktop;


function failureMessage(enroll: boolean): string {
  // NotAllowedError does not uniquely establish cancellation, expiry or why
  // the browser refused a ceremony. State only the observed incomplete step.
  return enroll
    ? 'Passkey setup didn’t finish.'
    : 'Sign-in didn’t finish.';
}

interface WebAuthnAccessViewProps {
  api?: WebAuthnApi;
  onAuthenticated?: () => void;
  recoveryApi?: AuthorityRecoveryApi;
  sessionNotice?: string;
  savedDataAvailable?: boolean;
}

export function WebAuthnAccessView({
  api = webauthnApi,
  onAuthenticated = () => window.location.reload(),
  recoveryApi,
  sessionNotice,
  savedDataAvailable = false,
}: WebAuthnAccessViewProps) {
  const desktop = useSyncExternalStore(recoveryApi?.subscribe ?? noSubscribe, recoveryApi?.getState ?? noState);
  const [recoveryActing, setRecoveryActing] = useState<RecoveryAction | null>(null);
  const recoveryAction = useRef<RecoveryAction | null>(null);
  const protectedView = authorityRecoveryView(desktop, recoveryActing);
  const hadProtected = useRef(false);
  const protectedRef = useRef(Boolean(protectedView));
  protectedRef.current = Boolean(protectedView);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [enrolled, setEnrolled] = useState<boolean | null>(null);
  const [nativeRequired, setNativeRequired] = useState(false);
  const [passkeyPermission, setPasskeyPermission] = useState(false);
  const nativePresentation = nativePasskeyPresentation();
  const [access, setAccess] = useState<AccessState | null>(null);
  const [checking, setChecking] = useState(Boolean(api.state));
  const [checkAttempt, setCheckAttempt] = useState(0);
  const [recoveringStatus, setRecoveringStatus] = useState(false);
  const [readingStatus, setReadingStatus] = useState(false);
  const reading = useRef(false);
  const completed = useRef(false);
  const recovery = useRef(false);
  const recoveryWasEnrollment = useRef(false);
  const sessionWasAuthenticated = useRef(false);
  const statusRetries = useRef(0);
  const ceremony = useRef<AbortController | null>(null);
  const authenticated = useRef(onAuthenticated);
  authenticated.current = onAuthenticated;
  const shownEnrolled = useRef(enrolled);
  shownEnrolled.current = enrolled;
  // A read asked for by a pushed change keeps the current screen until it answers.
  const quiet = useRef(false);
  const [follower] = useState(() => new AccessFollower(() => {
    if (completed.current) return;
    quiet.current = true;
    setCheckAttempt(value => value + 1);
  }));
  const task = useRef<HTMLDivElement>(null);
  const statusRead = useRef<AbortController | null>(null);
  useEffect(() => {
    if (!api.state) return;
    const controller = new AbortController();
    let away = false;
    const leave = () => { away = task.current?.hidden === false; };
    const retire = () => {
      away = true;
      if (statusRead.current) statusRead.current.abort();
      ceremony.current?.abort();
      setBusy(false);
    };
    const resume = (event: Event) => {
      if (completed.current || (!away && (event.type === 'focus'
        || event instanceof PageTransitionEvent && !event.persisted))) return;
      away = false;
      if (statusRead.current?.signal.aborted) setCheckAttempt(value => value + 1);
      else follower.reconcile();
    };
    window.addEventListener('blur', leave);
    window.addEventListener('pagehide', retire);
    window.addEventListener('pageshow', resume);
    window.addEventListener('focus', resume);
    void api.watch?.(controller.signal, (value, checkpoint) => {
      invalidateSavedEntry();
      follower.push(value, checkpoint);
    });
    return () => {
      controller.abort();
      window.removeEventListener('blur', leave);
      window.removeEventListener('pagehide', retire);
      window.removeEventListener('pageshow', resume);
      window.removeEventListener('focus', resume);
    };
  }, [api, follower]);
  useEffect(() => {
    if (!api.state || completed.current) return;
    const controller = new AbortController();
    statusRead.current = controller;
    const silent = quiet.current;
    quiet.current = false;
    let mounted = true;
    let settled = false;
    let retry: ReturnType<typeof setTimeout> | null = null;
    const finish = (outcome: PushedAccess | null) => { settled = true; follower.release(outcome); };
    const retryStatus = () => {
      const delay = PASSKEY_STATUS_RETRY_DELAYS[statusRetries.current];
      setRecoveringStatus(delay !== undefined);
      setError(null);
      if (delay === undefined) return;
      statusRetries.current += 1;
      retry = setTimeout(() => setCheckAttempt(value => value + 1), delay);
    };
    const timeout = setTimeout(() => {
      controller.abort();
      if (!mounted) return;
      reading.current = false;
      setReadingStatus(false);
      setChecking(false); setEnrolled(null); setAccess(null);
      retryStatus();
      finish(null);
    }, 8000);
    follower.hold();
    reading.current = true;
    setReadingStatus(true);
    if (!silent) { setChecking(true); setEnrolled(null); setAccess(null); setError(null); }
    void api.state(controller.signal).then((state) => {
      if (controller.signal.aborted) return;
      statusRetries.current = 0;
      setRecoveringStatus(false);
      // Reconcile a possibly committed ceremony without starting a new one.
      const reconciledCeremony = recovery.current;
      const canRebootstrap = state.authenticated && (!sessionNotice || (silent || reconciledCeremony) && !sessionWasAuthenticated.current);
      sessionWasAuthenticated.current = state.authenticated;
      setNativeRequired(state.nativeRequired === true);
      if (state.authenticated) void passkeyWindow('discard_passkey_unlock');
      if (reconciledCeremony) {
        setError(canRebootstrap ? null : failureMessage(recoveryWasEnrollment.current));
        recovery.current = false;
      } else if (shownEnrolled.current === null) setError(null);
      setEnrolled(state.enrolled); setAccess(null);
      if (canRebootstrap && !protectedRef.current) {
        completed.current = true;
        finish('available');
        authenticated.current();
      } else finish('available');
    }).catch((cause: unknown) => {
      if (controller.signal.aborted) return;
      const lapsed = lapsedAccess(cause);
      setEnrolled(null); setAccess(lapsed);
      if (lapsed) { setRecoveringStatus(false); setError(null); finish(lapsed); return; }
      const kind = cause instanceof WebAuthnStatusError ? cause.kind : 'invalid';
      if (kind === 'network' || kind === 'unavailable') {
        retryStatus();
      } else {
        setRecoveringStatus(false);
        setError(kind === 'session' ? 'This app session is no longer authorized.'
          : kind === 'forbidden' ? 'The app isn’t allowed to check access on this computer.'
            : 'The app can’t confirm passkey status on this computer.');
        settled = true;
        follower.releaseRefused();
        return;
      }
      finish(cause instanceof WebAuthnStatusError ? cause.access : null);
    }).finally(() => {
      clearTimeout(timeout);
      if (!controller.signal.aborted) {
        reading.current = false;
        setReadingStatus(false);
        setChecking(false);
      }
    });
    return () => {
      mounted = false; reading.current = false; controller.abort(); clearTimeout(timeout);
      if (retry !== null) clearTimeout(retry);
      if (!settled) follower.abandon();
    };
  }, [api, checkAttempt, follower, sessionNotice]);
  useEffect(() => () => {
    ceremony.current?.abort();
    ceremony.current = null;
    completed.current = false;
    recovery.current = false;
    statusRetries.current = 0;
  }, [api]);

  useEffect(() => {
    if (protectedView) { hadProtected.current = true; return; }
    if (hadProtected.current && desktop.connected && desktop.snapshot) {
      hadProtected.current = false;
      quiet.current = false;
      setChecking(true);
      setCheckAttempt(value => value + 1);
    }
  }, [protectedView, desktop.connected, desktop.snapshot]);

  const performRecovery = async (action: RecoveryAction) => {
    const current = authorityRecoveryView(desktop, recoveryAction.current);
    if (!recoveryApi || !current || current.disabled || (current.action !== action && !(action === 'auth.cancel' && current.cancel))) return;
    recoveryAction.current = action;
    setRecoveryActing(action);
    try { await recoveryApi.act(action); }
    catch { /* The existing coordinator stream owns unknown outcomes. */ }
    finally { recoveryAction.current = null; setRecoveryActing(null); }
  };

  const authenticate = async (enroll: boolean, automatic = false) => {
    if (protectedView || busy || checking || reading.current || recovery.current || completed.current || access || ceremony.current
      || api.state && enrolled === null || nativeRequired && (enroll || !nativePresentation)) return;
    const controller = new AbortController();
    ceremony.current = controller;
    // A change pushed during the ceremony is read once it ends.
    follower.hold();
    let signedIn = false;
    setBusy(true);
    setError(null);
    setPasskeyPermission(false);
    try {
      if (nativePresentation && !automatic) await passkeyWindow('discard_passkey_unlock');
      if (controller.signal.aborted || protectedRef.current) return;
      if (enroll) await api.enroll(controller.signal);
      else if (nativeRequired) await api.login(controller.signal, true);
      else await api.login(controller.signal);
      if (!controller.signal.aborted && !protectedRef.current) { signedIn = true; completed.current = true; authenticated.current(); }
    } catch (cause) {
      if (controller.signal.aborted) return;
      const unknown = (cause instanceof EnrollmentOutcomeError && cause.enrolled === null)
        || (cause instanceof LoginOutcomeError && cause.outcomeUnknown);
      if (unknown && api.state) {
        recovery.current = true;
        recoveryWasEnrollment.current = enroll;
        statusRetries.current = 0;
        setEnrolled(null);
        setRecoveringStatus(true);
        setError(null);
        setCheckAttempt(value => value + 1);
      } else {
        if (cause instanceof EnrollmentOutcomeError) setEnrolled(cause.enrolled);
        const reason = cause instanceof LoginOutcomeError ? cause.reason : undefined;
        setPasskeyPermission(reason === 'permission_required');
        setError(reason === 'permission_required' ? passkeyPermissionMessage
          : reason === 'foreground_required' ? 'Bring the app to the front, then try again.'
            : reason === 'cancelled' ? 'Windows Hello was cancelled.'
              : cause instanceof EnrollmentOutcomeError && cause.enrolled ? 'Passkey created. Sign in to continue.'
                : failureMessage(enroll));
      }
    } finally {
      if (ceremony.current === controller) ceremony.current = null;
      if (!controller.signal.aborted) setBusy(false);
      if (controller.signal.aborted) follower.abandon();
      else if (signedIn) follower.release('available');
      else follower.release();
    }
  };

  usePasskeyOpen(nativeRequired && nativePresentation && enrolled === true && !protectedView && !access
    && !busy && !checking && !readingStatus && !recoveringStatus && !sessionWasAuthenticated.current,
  () => { void authenticate(false, true); });

  if (protectedView) return <AuthorityRecoveryTask view={protectedView} act={action => void performRecovery(action)}
    savedDataAvailable={savedDataAvailable} />;
  // Do not flash a stale "expired" message after original restoration or
  // while the admitted native owner is still establishing whether it can help.
  const checkingStatus = checking || recoveringStatus || Boolean(hadProtected.current && desktop.connected && desktop.snapshot)
    || Boolean(recoveryApi && access === 'expired' && !desktop.connected && !desktop.error);
  return <OnboardingPasskeyTask taskRef={task} statusUnavailable={Boolean(api.state) && enrolled === null && !checkingStatus && access === null}
    busy={busy} checking={checkingStatus} readingStatus={readingStatus} enrolled={enrolled}
    error={error} access={access} sessionNotice={sessionNotice} authenticate={authenticate}
    nativeRequired={nativeRequired} nativePresentation={nativePresentation} passkeyPermission={passkeyPermission}
    savedDataAvailable={savedDataAvailable} />;
}
