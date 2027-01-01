import MenuIcon from '@mui/icons-material/Menu';
import { AppBar, Box, IconButton, Toolbar } from '@mui/material';
import { useRef, useSyncExternalStore } from 'react';
import { useStore } from 'zustand';

import { ThemeToggle } from '@/components/ThemeToggle';
import { FreshnessStatus } from '@/components/ui/FreshnessStatus';
import { useShownPageStatus } from '@/hooks/usePageStatus';
import { readiness, subscribeReadiness } from '@/services/startupReadiness';
import { componentTokens } from '@/theme';
import { connectionGrace, nextConnection } from '@/utils/connectionGrace';
import { coverageProgressLabel, messagesCurrent } from '@/utils/dataReadiness';
import { collectionRestriction, freshnessRows, missingStatus, noStatus, presentFreshness, viewerTimeZone, type FreshnessInput, type FreshnessPresentation } from '@/utils/freshnessPresentation';
import { extensionConnection, preparationRecovery, protocolErrorText } from '@/utils/statusCopy';
import { bridgeTransportStore, type BridgeTransportState } from '@store/transportStore';

import { BRAND_INSET, BrandMark } from './BrandMark';
import { DesktopWindowControls, hasDesktopWindowControls } from './DesktopWindowControls';

// The pill's padding and glyph gutter inset its glyph, so the narrow row pulls the pill back to the content edge.
const { dotSize, iconGutter, paddingInline } = componentTokens.FreshnessStatus;
const STATUS_GLYPH_INSET = paddingInline + (iconGutter - dotSize) / 2;

const inboxReady = () => (readiness()?.inbox ?? 'ready') === 'ready';
/** The app or only the extension has been away for longer than the grace. */
const interrupted = () => connectionGrace.getSnapshot() === 'interrupted';

/** `updated` is when the messages were last up to date. */
function appBarFreshness(state: Readonly<BridgeTransportState>, updated: number | null = null): FreshnessPresentation {
  const check = state.catchupFreshness;
  const first = state.viewRevision === null;
  const preparation: ReturnType<typeof preparationRecovery> = readiness()?.inbox === 'unavailable' ? 'restart' : preparationRecovery(state.system);
  const input: FreshnessInput = { freshness: check?.status === 'current' && !messagesCurrent(state) || check?.reason === 'extension_offline'
    ? null : check, bridge: state.connection, interrupted: inboxReady() && interrupted(), first,
    preparation: preparation === 'repeats' ? null : preparation,
    snapshotUsable: inboxReady() && state.viewRevision !== null && state.readModelState === 'realtime',
    now: new Date(), timeZone: viewerTimeZone() };
  if (state.protocolError?.fatal) return { label: 'Action needed', title: 'Action needed', sentence: protocolErrorText(state.protocolError),
    icon: 'dot', tone: 'error' };
  if (state.connection !== 'connected' && interrupted()) return missingStatus({
    answer: 'no_connection', since: connectionGrace.since() ?? undefined, next: nextConnection.getState(),
    ...(!first && { shown: updated }),
  }, input.now, input.timeZone);
  // A saved catch-up result describes past observation. Current, account-
  // matched collection restrictions take precedence over a settled result.
  const agent = state.agent;
  const browser = input.bridge === 'connected' && input.snapshotUsable && state.creatorAccountId
    && agent?.creator_account_id === state.creatorAccountId && extensionConnection(agent) === 'connected' ? agent.browser : null;
  if (browser) {
    if (browser.legal_review_required) return {
      label: 'Collection consent needed', title: 'Consent needed', sentence: 'Review the updated terms to resume collection.',
      icon: 'dot', tone: 'attention', action: { label: 'Open settings', destination: 'settings' },
    };
    if (browser.site_access !== 'granted') return {
      label: 'Needs attention', title: 'Site access', sentence: 'Site access needs attention.',
      icon: 'dot', tone: 'attention', action: { label: 'Open settings', destination: 'settings' },
    };
    const reason = browser.capture === 'off' ? 'capture_off' : browser.capture === 'paused' ? 'user_paused' : null;
    if (reason) return collectionRestriction(reason);
  }
  return presentFreshness(input);
}

export function getStatusPresentation(state: Readonly<BridgeTransportState>) {
  const presentation = appBarFreshness(state);
  return { label: presentation.label, detail: presentation.sentence, color: presentation.tone === 'error' ? 'error' as const : presentation.tone === 'settled' ? 'success' as const : 'warning' as const };
}

export function getStatusRows(state: Readonly<BridgeTransportState>) {
  return [...freshnessRows(state.catchupFreshness, new Date(), viewerTimeZone()), { label: 'Message history', value: coverageProgressLabel(state.coverage) }];
}

/** The words of the header. They stay for the first seconds without a connection. */
function useFreshness(state: Readonly<BridgeTransportState>) {
  const account = state.creatorAccountId;
  const last = useRef({ account, words: noStatus, updated: null as number | null });
  if (last.current.account !== account) last.current = { account, words: noStatus, updated: null };
  const { words } = last.current;
  const away = state.connection !== 'connected' && !state.protocolError?.fatal;
  if (away && !interrupted()) return words;
  const current = words.tone === 'settled';
  if (away) return appBarFreshness(state, current ? connectionGrace.since() : last.current.updated);
  if (current) last.current.updated = Date.now();
  const next = appBarFreshness(state, last.current.updated);
  last.current.words = next;
  return next;
}

export function AppAppBar({ headerHeight = componentTokens.shell.headerHeight, onDrawerToggle }: { headerHeight?: number; onDrawerToggle: () => void }) {
  const statusBreakpoint = hasDesktopWindowControls() ? 'md' : 'sm';
  const state = useSyncExternalStore(bridgeTransportStore.subscribe, bridgeTransportStore.getState);
  useSyncExternalStore(subscribeReadiness, readiness);
  useSyncExternalStore(connectionGrace.subscribe, connectionGrace.getSnapshot);
  useStore(nextConnection);
  const message = useFreshness(state);
  const status = useShownPageStatus();
  // An error of the whole app and a lost connection, also of the extension alone, come before what concerns the open page.
  const lost = state.connection !== 'connected' || inboxReady() && interrupted();
  const own = status && { ...status, action: message.action };
  const page = state.protocolError?.fatal || (lost && message.label) ? null : own;
  const slot = <FreshnessStatus freshness={state.catchupFreshness} bridge={state.connection} snapshotUsable={state.viewRevision !== null && state.readModelState === 'realtime'}
    override={page ?? message} messages={page ? message.label : undefined} />;
  return <AppBar component="header" position="fixed" color="inherit" elevation={0} sx={(theme) => ({ ...theme.effects.headerBorder(theme), bgcolor: 'background.default', color: 'text.primary',
      height: { xs: headerHeight + componentTokens.FreshnessStatus.narrowRowHeight, [statusBreakpoint]: headerHeight } })}>
      <Toolbar data-desktop-drag-region disableGutters sx={{ gap: 1.5, minHeight: `${headerHeight}px !important`, pl: { xs: 2, sm: `${BRAND_INSET}px` }, pr: { xs: 2, sm: 3, lg: 4 } }}>
        <IconButton aria-label="Open navigation" aria-controls="mobile-navigation" edge="start" onClick={onDrawerToggle} sx={{ display: { sm: 'none' } }}><MenuIcon /></IconButton>
        <Box sx={{ flex: 1, minWidth: 0 }}><BrandMark /></Box>
        <Box sx={{ display: { xs: 'none', [statusBreakpoint]: 'block' } }}>{slot}</Box><ThemeToggle />
        <DesktopWindowControls />
      </Toolbar>
      <Box data-reserved-region="freshness-row" sx={{ display: { xs: 'flex', [statusBreakpoint]: 'none' }, height: componentTokens.FreshnessStatus.narrowRowHeight, alignItems: 'center', px: 2,
        '& [data-reserved-region="freshness-status"]': { ml: `-${STATUS_GLYPH_INSET}px` } }}>{slot}</Box>
    </AppBar>;
}
