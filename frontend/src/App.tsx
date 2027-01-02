import { CssBaseline, GlobalStyles } from '@mui/material';
import { ThemeProvider } from '@mui/material/styles';
import { useEffect, useLayoutEffect, useState } from 'react';
import { BrowserRouter } from 'react-router-dom';

import { getConfig } from '@/config/fastapiConfig';
import { startReadiness, verifyBinding } from '@services/startupReadiness';
import { websocketService } from '@services/websocketService';
import { analyticsStoreActions } from '@store/analyticsStore';
import { bridgeTransportStore } from '@store/transportStore';
import { useUserStore } from '@store/userStore';

import { inboxSelection } from './components/inbox/inboxModel';
import { PageBoundary } from './components/ui/PageBoundary';
import type { ProtocolErrorPayload } from './protocol';
import { AppRouter } from './routing/AppRouter';
import { authorityRecoveryApi, reconnectDesktopOnboarding } from './services/desktopOnboarding';
import { colorSchemeProps, theme } from './theme';
import { protocolErrorText } from './utils/statusCopy';
import { SavedDataView } from './views/SavedDataView';
import { WebAuthnAccessView } from './views/WebAuthnAccessView';
import { passkeyWindow } from '../shared-setup/passkey-window.js';
import { followSavedEntry } from '../shared-setup/saved-data-entry';

const globalStyles = (
  <GlobalStyles
    styles={(theme) => ({
      'html, body, #root': {
        height: '100%',
        margin: 0,
        padding: 0,
        backgroundColor: theme.vars.palette.background.default,
        color: theme.vars.palette.text.primary,
      },
      body: {
        fontFamily: theme.typography.fontFamily,
      },
      '*': {
        boxSizing: 'border-box',
      },
    })}
  />
);

export function returnPath({ pathname, searchParams }: URL) {
  const { conversation, message } = inboxSelection(searchParams);
  if (!conversation || pathname !== '/inbox' && Array.from(conversation).length > 256) return pathname;
  return pathname + '?' + new URLSearchParams({ conversation, ...(message && pathname === '/inbox' ? { message } : {}) });
}

export function App() {
  const saved = new URLSearchParams(window.location.search).get('view') === 'saved-data';
  return <ThemeProvider theme={theme} {...colorSchemeProps} disableTransitionOnChange>
    <CssBaseline />{globalStyles}
    <PageBoundary>{saved ? <SavedDataView /> : <RuntimeApp />}</PageBoundary>
  </ThemeProvider>;
}

function LockedAccess({ nativePresentation, sessionNotice }: { nativePresentation: boolean; sessionNotice?: string }) {
  const [available, setAvailable] = useState<boolean>();
  useEffect(() => followSavedEntry(value => setAvailable(value === 'unknown' ? undefined : value !== 'unavailable')), []);
  return <WebAuthnAccessView recoveryApi={nativePresentation ? authorityRecoveryApi : undefined}
    sessionNotice={sessionNotice} savedDataAvailable={available} />;
}

function RuntimeApp() {
  const config = getConfig();
  const [departed, setDeparted] = useState(false);
  const [endedSession, setEndedSession] = useState<ProtocolErrorPayload | null>(null);
  const [reopening, setReopening] = useState(false);
  const userRole = config.BRIDGE_ROLE === 'creator'
    ? 'creator-ceo'
    : config.BRIDGE_ROLE === 'operator'
      ? 'operator'
      : null;
  const hasSessionIdentity = Boolean(
    config.CREATOR_ID && config.BRIDGE_AUTH_TICKET && userRole !== null,
  );
  useEffect(() => {
    if (hasSessionIdentity) void passkeyWindow('discard_passkey_unlock');
  }, [hasSessionIdentity]);
  useLayoutEffect(() => {
    const {
      BRIDGE_AUTH_TICKET,
      CREATOR_ID,
      FASTAPI_WS_URL,
    } = config;
    useUserStore.getState().actions.setUserRole(userRole);
    if (!FASTAPI_WS_URL || !CREATOR_ID || !BRIDGE_AUTH_TICKET || userRole === null) {
      console.error('[App] Missing required Brain URL, account, role, or Bridge binding');
      return;
    }
    const creatorAccountId = CREATOR_ID;
    const restore = () => window.location.replace(returnPath(new URL(window.location.href)));
    const lifetime = new AbortController();
    let active = true;
    let previous: number | undefined;
    const unsubscribe = bridgeTransportStore.subscribe(() => {
      const { protocolError: error, bindingRevision, session } = bridgeTransportStore.getState();
      if (bindingRevision && bindingRevision !== previous) {
        if (previous) reconnectDesktopOnboarding();
        previous = bindingRevision;
        sessionStorage.removeItem('bridge-replaced');
      }
      // An older program can reject this page's hello before it checks the ticket. Load the page
      // served by that program once if the sign-in is still valid. Never repeat the refused hello.
      const incompatible = previous && !session && (error?.code === 'validation_failed' || error?.code === 'unsupported_version');
      if (error?.fatal && (error.code === 'unauthorized' || incompatible)) {
        stopSession();
        const marker = config.BRIDGE_BINDING;
        const untried = marker && sessionStorage.getItem('bridge-replaced') !== marker;
        const signedOut = () => {
          if (lifetime.signal.aborted) return;
          useUserStore.getState().actions.setUserRole(null);
          setEndedSession(error);
        };
        if (untried && (error.retryable || incompatible)) {
          // After a restart of the program the sign-in can still be valid. The page is empty until that is known.
          bridgeTransportStore.reset();
          bridgeTransportStore.bindAccount(creatorAccountId);
          useUserStore.getState().actions.setUserRole(userRole);
          setReopening(true);
        } else signedOut();
        if (untried) {
          sessionStorage.setItem('bridge-replaced', marker);
          void fetch('/api/v1/startup/readiness', { method: 'HEAD', cache: 'no-store' }).then(response => {
            if (!response.ok) signedOut();
            else if (!lifetime.signal.aborted) restore();
          }).catch(signedOut);
        }
      }
    });
    const stopReadiness = startReadiness(() => bridgeTransportStore.setProtocolError({
      code: 'unauthorized', fatal: true, retryable: true, related_message_id: null, detail: 'Session ended',
    }), config.BRIDGE_BINDING);
    function stopSession() {
      if (!active) return;
      active = false;
      unsubscribe();
      websocketService.disconnect();
      analyticsStoreActions.deactivate();
      stopReadiness();
      useUserStore.getState().actions.setUserRole(null);
    }
    websocketService.connect(FASTAPI_WS_URL, creatorAccountId, BRIDGE_AUTH_TICKET);
    if (active) void analyticsStoreActions.activate();

    function depart() { stopSession(); bridgeTransportStore.reset(); setDeparted(true); }
    const options = { signal: lifetime.signal };
    window.addEventListener('pagehide', depart, options);
    window.addEventListener('pageshow', event => { if (event.persisted) restore(); }, options);
    window.addEventListener('focus', verifyBinding, options);
    return () => { lifetime.abort(); stopSession(); };
  }, []);

  if (departed) return null;
  let nativePresentation = false;
  try { nativePresentation = Boolean(sessionStorage.getItem('desktop-presentation')); } catch { /* No native presentation. */ }

  return (
    <>
      {hasSessionIdentity && !endedSession ? (
        <BrowserRouter>
          <AppRouter reopening={reopening} />
        </BrowserRouter>
      ) : <LockedAccess nativePresentation={nativePresentation}
        sessionNotice={endedSession ? protocolErrorText(endedSession) : undefined} />}
    </>
  );
}
