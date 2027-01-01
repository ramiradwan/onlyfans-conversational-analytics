import { Box, IconButton, Popover, Typography, type Theme } from '@mui/material';
import type { SystemStyleObject } from '@mui/system';
import { createContext, useContext, useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type ReactNode } from 'react';

import { FailureDetails } from './FailureDetails';
import { VisuallyHidden } from './VisuallyHidden';
import { useOutOfReach } from '../../hooks/useInterrupted';
import { failureWords, partName, quitAndOpen, type Failure } from '../../services/startupCopy';

type Problem = Failure | null | undefined;

/** The timer reflects the scheduled attempt. Only the store can start a read. */
function useReadPhase(failure: Problem) {
  const next = failure?.recovery === 'repeats' ? failure.next : null;
  const [due, setDue] = useState<number>();
  useEffect(() => {
    if (!next) return;
    const timer = setTimeout(() => setDue(next), Math.max(0, next - Date.now()));
    return () => clearTimeout(timer);
  }, [next]);
  if (!failure || failure.recovery === 'none') return undefined;
  return !next ? 'closed' : due === next || next <= Date.now() ? 'trying' : 'waiting';
}

export function useReadLight(failure: Problem) {
  const phase = useReadPhase(failure);
  return phase && phase !== 'trying' ? 'resting' : 'lit';
}

export function Unavailable({ children }: { children: ReactNode }) {
  return <Typography variant="body2" role="status" sx={{ overflowWrap: 'anywhere', color: 'text.secondary' }}>{children}</Typography>;
}

// A page that gives the instruction once covers its other missing parts too.
export const RestartExplained = createContext(false);

export function RestartAdvice({ failure }: { failure: Problem }) {
  return !useContext(RestartExplained) && failure?.recovery === 'restart' ? <Typography variant="body2">{quitAndOpen}</Typography> : null;
}

/** A refusal replaces the content. All other failures keep its shapes. */
export function Missing({ failure, sx, children }: {
  failure: Problem;
  sx?: SystemStyleObject<Theme>;
  children: ReactNode;
}) {
  const light = useReadLight(failure);
  if (failure?.recovery === 'none') return <Box sx={sx}>
    <Unavailable>{failureWords(failure).title}</Unavailable>
  </Box>;
  return <Box data-read={light} sx={{ position: 'relative', minWidth: 0, ...sx }}>
    <RestartAdvice failure={failure} />
    {children}
  </Box>;
}

/** The title always reserves the hit area, including before the first failure. */
export function ReadSign({ failure, retained = false }: { failure: Problem; retained?: boolean }) {
  const phase = useReadPhase(failure);
  const away = useOutOfReach();
  return <Box component="span" sx={{ display: 'inline-flex', flex: '0 0 44px', width: 44, height: 44, my: '-12px', alignSelf: 'center', verticalAlign: 'middle' }}>
    {failure && phase && !away && <Sign failure={failure} title={failureWords(failure, retained).title} phase={phase} />}
  </Box>;
}

function Sign({ failure, title, phase }: { failure: Failure; title: string; phase: 'waiting' | 'closed' | 'trying' }) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const trying = phase === 'trying';
  const [noticed] = useState(Date.now);
  const mark = useRef<HTMLButtonElement>(null);
  const dialog = useRef<HTMLDivElement>(null);
  // The dialog releases its modal focus trap and unhides the page during passive cleanup.
  const restore = useRef<(() => void) | null>(null);
  useEffect(() => () => {
    if (restore.current) queueMicrotask(restore.current);
  }, []);
  useLayoutEffect(() => {
    const button = mark.current!;
    return () => {
      if (document.activeElement !== button && !dialog.current?.contains(document.activeElement)) return;
      // The title can be replaced along with the sign. Find the nearest surviving part after the commit.
      const parents: HTMLElement[] = [];
      for (let node = button.parentElement?.parentElement; node && node !== document.body; node = node.parentElement) {
        parents.push(node);
      }
      restore.current = () => {
        if (document.activeElement !== document.body) return;
        const part = parents.find(node => node.isConnected && !node.closest('[inert], [aria-hidden="true"]'));
        if (!part) return;
        if (!part.hasAttribute('tabindex')) part.tabIndex = -1;
        part.focus({ preventScroll: true });
      };
    };
  }, []);
  return <>
    <VisuallyHidden role="status">{title}</VisuallyHidden>
    <IconButton ref={mark} aria-label={title + ' Show details'} aria-haspopup="dialog" aria-expanded={Boolean(anchor)}
      data-phase={phase} onClick={event => setAnchor(event.currentTarget)}
      sx={{ width: 44, height: 44, color: 'text.primary', '&.Mui-focusVisible': { outlineOffset: '-4px' } }}>
      <svg width="28" height="28" viewBox="0 0 28 28" fill="none" aria-hidden="true">
        <circle cx="14" cy="14" r="12" stroke="var(--bridge-palette-communication-outgoingBorder)" strokeWidth="2" />
        <g><Ring next={phase === 'closed' ? null : failure.next} key={failure.next} trying={trying} /></g>
        {!trying && <path d="M14 8.6v6.6M14 19v.1" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" />}
      </svg>
    </IconButton>
    <Popover open={Boolean(anchor)} anchorEl={anchor} onClose={() => setAnchor(null)} disableScrollLock
      anchorOrigin={{ horizontal: 'right', vertical: 'bottom' }} transformOrigin={{ horizontal: 'right', vertical: 'top' }}
      slotProps={{ paper: { ref: dialog, role: 'dialog', 'aria-label': title, sx: {
        width: 316, maxWidth: 'calc(100vw - 32px)', borderRadius: '16px', border: 1,
        borderColor: 'communication.incomingBorder', p: '16px 16px 4px', bgcolor: 'background.paper',
      } } }}>
      <FailureDetails title={title} missing={{ ...failure, since: failure.since ?? noticed, next: phase === 'closed' ? null : failure.next, part: partName(failure.missing) }} />
    </Popover>
  </>;
}

function Ring({ next, trying }: { next?: number | null; trying: boolean }) {
  const [pause] = useState(() => Math.max(0, (next ?? 0) - Date.now()));
  return <circle className="read-ring" cx="14" cy="14" r="12" pathLength="1" transform="rotate(-90 14 14)"
    stroke="var(--bridge-palette-measurement-main)" strokeWidth="2" strokeDasharray="1" strokeDashoffset={trying ? .72 : 0}
    style={{ '--pause': pause + 'ms' } as CSSProperties} />;
}
