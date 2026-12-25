import { keyframes } from '@emotion/react';
import { Box, Button, ButtonBase, Popover, Stack, Typography } from '@mui/material';
import { useEffect, useId, useRef, useState, useSyncExternalStore } from 'react';
import { StartupStatus } from './StartupStatus';

import type { CatchupFreshness } from '../../protocol';
import { browserControlApi } from '../../services/browserControlApi';
import { desktopInteractionFailure, desktopOnboardingApi, type DesktopOnboardingApi } from '../../services/desktopOnboarding';
import { InboxCommandRefused } from '../../services/startupReadiness';
import type { BridgeConnectionState } from '../../store/transportStore';
import { componentTokens, effectTokens } from '../../theme';
import { connectionGrace, connectionNote } from '../../utils/connectionGrace';
import { freshnessRows, presentFreshness, viewerTimeZone, type FreshnessPresentation } from '../../utils/freshnessPresentation';

const tokens = componentTokens.FreshnessStatus;
const breathe = keyframes({ from: { opacity: 0.45 }, to: { opacity: 1 } });
const fade = keyframes({ from: { opacity: 0 }, to: { opacity: 1 } });

export function FreshnessStatus({ freshness, bridge, snapshotUsable, now = new Date(), timeZone = viewerTimeZone(), override, messages, onboarding = desktopOnboardingApi }: {
  freshness: CatchupFreshness | null | undefined; bridge: BridgeConnectionState; snapshotUsable: boolean;
  now?: Date; timeZone?: string; override?: FreshnessPresentation;
  /** The status of the messages while the status of a page stands in its place. */
  messages?: string;
  onboarding?: DesktopOnboardingApi;
}) {
  useSyncExternalStore(onboarding.subscribe, onboarding.getState, onboarding.getState);
  const current = override ?? presentFreshness({ freshness, bridge, snapshotUsable, now, timeZone });
  const [held, setHeld] = useState<{ value: FreshnessPresentation; since: number }>(() => ({ value: current, since: performance.now() }));
  const latest = useRef(current);
  latest.current = current;
  const key = `${current.label}:${current.icon}:${current.sentence}`;
  const hold = held.value.icon === 'ring-active' && current.tone === 'settled' && current.icon === 'dot'
    && performance.now() - held.since < tokens.minCheckingMs;
  const shown = hold ? held.value : current;
  useEffect(() => {
    if (`${held.value.label}:${held.value.icon}:${held.value.sentence}` === key) return;
    if (hold) {
      const timer = setTimeout(() => setHeld({ value: latest.current, since: performance.now() }), Math.max(0, tokens.minCheckingMs - (performance.now() - held.since)));
      return () => clearTimeout(timer);
    }
    setHeld({ value: latest.current, since: performance.now() });
  }, [key, hold, held]);
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  if (anchor && !shown.label) setAnchor(null);
  const id = useId();
  const phase = useSyncExternalStore(connectionGrace.subscribe, connectionGrace.getSnapshot);
  const note = connectionNote(phase);
  const [navigationError, setNavigationError] = useState<boolean | InboxCommandRefused>(false);
  const [opening, setOpening] = useState(false);
  const navigation = useRef<AbortController | null>(null);
  useEffect(() => () => navigation.current?.abort(), []);
  const open = async (destination: 'creator' | 'setup') => {
    navigation.current?.abort();
    const controller = new AbortController(); navigation.current = controller;
    setNavigationError(false);
    setOpening(true);
    try {
      if (destination === 'setup') {
        const result = await onboarding.begin('browser.access');
        if (!controller.signal.aborted && desktopInteractionFailure(result)) setNavigationError(true);
        return;
      }
      const result = await browserControlApi.open(destination, controller.signal);
      if (!controller.signal.aborted) setNavigationError(result === 'unreachable');
    } catch (error) {
      if (!controller.signal.aborted) setNavigationError(error instanceof InboxCommandRefused ? error : true);
    } finally {
      if (!controller.signal.aborted) setOpening(false);
    }
  };
  const rows = snapshotUsable ? freshnessRows(freshness, now, timeZone) : [];
  const color = shown.icon === 'ring-active' ? 'brand.main' : ({ settled: 'success.main', checking: 'brand.main', unknown: 'text.disabled', attention: 'warning.main', user: 'text.secondary', error: 'error.main' })[shown.tone];
  return <>
    <ButtonBase data-reserved-region="freshness-status" data-region-role="fixed" aria-haspopup="dialog" aria-expanded={Boolean(anchor)} aria-controls={anchor ? id : undefined}
      aria-label={`Status: ${shown.label}. Show details`} onClick={(event) => setAnchor(event.currentTarget)}
      sx={{ visibility: shown.label ? undefined : 'hidden', inlineSize: tokens.inlineSize, blockSize: tokens.blockSize, flex: 'none', fontSize: tokens.fontSize, lineHeight: `${tokens.blockSize}px`, px: `${tokens.paddingInline}px`,
        display: 'grid', gridTemplateColumns: `${tokens.iconGutter}px minmax(0,1fr)`, columnGap: `${tokens.gap}px`, whiteSpace: 'nowrap', textAlign: 'start', fontVariantNumeric: 'tabular-nums',
        borderRadius: '999px', color: shown.tone === 'settled' ? 'text.secondary' : 'text.primary', transition: 'background-color 120ms', '&:hover': { bgcolor: 'action.hover' },
        '&:focus-visible': { outline: `${effectTokens.focus.width} solid`, outlineColor: 'primary.main', outlineOffset: effectTokens.focus.offset } }}>
      <Box key={shown.icon} aria-hidden sx={{ display: 'grid', placeItems: 'center', width: tokens.iconGutter, animation: `${fade} 200ms ease-out both`, '@media (prefers-reduced-motion: reduce)': { animation: 'none' } }}><Box data-freshness-glyph={shown.icon} sx={{ width: tokens.dotSize, height: tokens.dotSize, color,
        ...(shown.icon === 'pause' ? { borderLeft: '2.5px solid', borderRight: '2.5px solid' } : { borderRadius: '50%', ...(shown.icon === 'dot' ? { bgcolor: color } : { border: '1.5px solid' }) }),
        ...(shown.icon === 'ring-active' ? { animation: `${breathe} 320ms ease-in-out infinite alternate` } : {}), '@media (prefers-reduced-motion: reduce)': { animation: 'none' } }} /></Box>
      <Box component="span" data-region-content key={`${shown.label}:${shown.icon}`} sx={{ animation: `${fade} 200ms ease-out both`, '@media (prefers-reduced-motion: reduce)': { animation: 'none' } }}>{shown.label}</Box>
    </ButtonBase>
    <Box aria-live="polite" sx={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clipPath: 'inset(50%)' }}>{shown.label}</Box>
    <Popover id={id} open={Boolean(anchor)} anchorEl={anchor} onClose={() => setAnchor(null)} disableScrollLock anchorOrigin={{ horizontal: 'right', vertical: 'bottom' }} transformOrigin={{ horizontal: 'right', vertical: 'top' }}
      slotProps={{ paper: { role: 'dialog', 'aria-label': 'Status details', sx: { width: tokens.detailInlineSize, maxWidth: 'calc(100vw - 32px)' } } }}>
      <Stack spacing={1.5} sx={{ p: 2 }}>
        <Box><Typography variant="subtitle2">{current.title}</Typography><Typography variant="body2">{current.sentence}</Typography></Box>
        {navigationError instanceof InboxCommandRefused ? <StartupStatus message={navigationError.message} />
          : navigationError && <Typography data-journey-state="desktop.browser_action_unavailable" role="alert" variant="body2">The browser action could not be opened. Open Chrome and try again.</Typography>}
        <Box component="dl" sx={{ display: 'grid', gap: 1, m: 0 }}>{[...(messages ? [{ label: 'Messages', value: messages }] : []), ...(note ? [{ label: 'Connection', value: note }] : []), ...rows].slice(0, 3).map((row) => <Box key={row.label}><Typography component="dt" variant="caption">{row.label}</Typography><Typography component="dd" variant="body2" sx={{ m: 0, fontVariantNumeric: 'tabular-nums' }}>{row.value}</Typography></Box>)}</Box>
        {current.action && <Button disabled={opening} size="small" variant="outlined" component={current.action.destination === 'settings' ? 'a' : 'button'} href={current.action.destination === 'settings' ? '/settings#browser-extension' : undefined}
          onClick={() => { const destination = current.action?.destination; if (destination === 'creator' || destination === 'setup') void open(destination); }} sx={{ alignSelf: 'flex-start' }}>{current.action.label}</Button>}
      </Stack>
    </Popover>
  </>;
}
