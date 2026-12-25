import { keyframes } from '@emotion/react';
import ErrorOutlineOutlined from '@mui/icons-material/ErrorOutlineOutlined';
import { Alert, Box, Button, Dialog, DialogContent, DialogTitle, Popover, Typography, type SxProps, type Theme } from '@mui/material';
import { useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react';

import { RevealGroup } from './RevealGroup';
import { SettingsSectionSkeleton } from './Skeletons';
import { VisuallyHidden } from './VisuallyHidden';
import { isFailure, quitAndOpen } from '../../services/startupCopy';
import { componentTokens } from '../../theme';

const sizes = componentTokens.reserved;
const labelEnter = keyframes({ from: { opacity: 0 }, to: { opacity: 1 } });
type Size = { xs: number; sm?: number; md?: number };
// Region sizes are px at the default text size, or CSS lengths.
type RegionSize = { [Key in keyof Size]: Size[Key] | string };
export function ReservedRegion({ id, size, children, regionRole = 'fixed', grow = false, scrollLabel, sx }: {
  id: string; size: RegionSize; children: ReactNode; regionRole?: 'fixed' | 'scroll'; grow?: boolean; scrollLabel?: string; sx?: SxProps<Theme>;
}) {
  const dimensions = Object.fromEntries(Object.entries(size).map(([key, value]) => [key, typeof value === 'number' ? `${value / 16}rem` : value]));
  return <Box data-reserved-region={id} data-region-role={regionRole}
    role={scrollLabel ? 'region' : undefined} aria-label={scrollLabel} tabIndex={scrollLabel ? 0 : undefined} sx={[
    { blockSize: grow ? 'auto' : dimensions, minInlineSize: 0, minBlockSize: grow ? dimensions : 0, position: 'relative',
      '& [data-surface-emphasis]': { transform: 'none !important' },
      ...(regionRole === 'scroll' ? { overflowY: 'auto', scrollbarGutter: 'stable', overscrollBehavior: 'contain' } : {}) },
    ...(Array.isArray(sx) ? sx : [sx]),
  ]}>{children}</Box>;
}

function useContentFit(content: unknown) {
  const probe = useRef<HTMLDivElement>(null);
  const [overflow, setOverflow] = useState(false);
  useLayoutEffect(() => {
    const node = probe.current;
    if (!node) return;
    const measure = () => {
      const box = node.getBoundingClientRect();
      if (!box.width || !box.height) return;
      const labels = [...node.querySelectorAll<HTMLElement>('[data-fit-text]')];
      for (const label of labels) label.textContent = label.dataset.fitText ?? '';
      const outside = (rect: DOMRect) => rect.left < box.left || rect.right > box.right || rect.top < box.top || rect.bottom > box.bottom;
      const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
      let exceeded = false;
      while (walker.nextNode()) {
        const range = document.createRange();
        range.selectNodeContents(walker.currentNode);
        exceeded ||= [...range.getClientRects()].some(outside);
      }
      for (const label of labels) label.textContent = '';
      setOverflow(exceeded);
    };
    measure();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    observer?.observe(node);
    document.fonts?.addEventListener('loadingdone', measure);
    return () => { observer?.disconnect(); document.fonts?.removeEventListener('loadingdone', measure); };
  }, [content]);
  return { probe, overflow };
}
const probeStyle = { position: 'absolute', inset: 0, visibility: 'hidden', contain: 'strict', pointerEvents: 'none' } as const;
const detailStyle = { maxHeight: '60vh', overflow: 'auto', overflowWrap: 'anywhere' } as const;

export interface NoticeContent { title: string; body: string; severity: 'info' | 'warning' | 'error'; details?: string }
export function ReservedNotice({ id, label = 'Status', notice, essential = false, status, shortStatus }: {
  id: string; label?: string; notice: NoticeContent | null; essential?: boolean; status?: string | null; shortStatus?: string;
}) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const popover = useId();
  const failed = Boolean(status && isFailure(status));
  const unavailable = status?.endsWith(quitAndOpen);
  const title = unavailable && id === 'inbox-notice' ? 'Restart the app to open your inbox.'
    : status?.replace(' ' + quitAndOpen, '') || notice?.title;
  const body = unavailable ? quitAndOpen : notice?.body;
  const { probe, overflow } = useContentFit(title);
  const compact = unavailable || overflow;
  const details = Boolean(body || notice?.details || (title && overflow));
  const open = Boolean(details && anchor);
  const fallback = useRef<HTMLDivElement>(null);
  const triggerFocused = useRef(false);
  useLayoutEffect(() => {
    if (details) return;
    if (anchor || triggerFocused.current) {
      const area = fallback.current?.closest('section, [role="tabpanel"], main') ?? fallback.current?.parentElement?.parentElement;
      const control = area?.querySelector<HTMLElement>('button:not(:disabled), a[href], [tabindex="0"]');
      (control?.getClientRects().length ? control : fallback.current)?.focus({ preventScroll: true });
    }
    triggerFocused.current = false;
    setAnchor(null);
  }, [details, anchor]);
  const alertStyle = { height: '100%', p: '12px', '& .MuiAlert-message': { p: 0, minWidth: 0 }, '& p': { lineHeight: '1.25rem', overflowWrap: 'anywhere' } };
  const copy = <><Typography variant="subtitle2" component="p" sx={essential ? { minHeight: { xs: '2.5rem', sm: '1.25rem' } } : undefined}>{notice?.title}</Typography><Typography variant="body2">{notice?.body}</Typography></>;
  if (essential) return <Box data-reserved-region={id} sx={{ minHeight: { xs: `${sizes.essentialNotice.narrow / 16}rem`, sm: `${sizes.essentialNotice.wide / 16}rem` }, minWidth: 0 }}>
    {notice && <Alert data-region-content severity={notice.severity} sx={{ ...alertStyle, height: 'auto' }}>
      {copy}{notice?.details && <Typography variant="body2">{notice.details}</Typography>}
    </Alert>}
  </Box>;
  const summary = status ? shortStatus : undefined;
  const visibleTitle = <Typography variant="body2" aria-hidden={compact || undefined}
    sx={{ display: 'flex', alignItems: 'center', height: '100%', minWidth: 0, lineHeight: '1.25rem', overflowWrap: 'anywhere' }}>
    {overflow && title ? summary ?? <BoundedSummary text={title} maximum={title.length} /> : title}
  </Typography>;
  return <ReservedRegion id={id} size={{ xs: sizes.notice.narrow, sm: sizes.notice.wide }} grow sx={{ containerType: 'inline-size' }}>
    {/* Measure the text between the icon and the details action. */}
    <Box ref={probe} aria-hidden sx={{ ...probeStyle,
      insetInlineStart: failed || (notice && notice.severity !== 'info') ? 'calc(1rem + 4px)' : 0,
      insetInlineEnd: body || notice?.details ? '3.25rem' : 0,
    }}>
      <Typography variant="body2" data-fit-text={title} sx={{ lineHeight: '1.25rem', overflowWrap: 'anywhere' }} />
    </Box>
    {/* A narrow band reserves a second line even when empty. */}
    <Box data-region-content ref={fallback} tabIndex={-1} role="group" aria-label={label + ' updates'}
      sx={{ display: 'grid', gridTemplateColumns: unavailable && id === 'inbox-notice' ? 'minmax(0, max-content) auto' : 'minmax(0, 1fr) auto', justifyContent: 'start', gridTemplateRows: 'minmax(0, 1fr)',
        alignItems: 'center', columnGap: details ? 1 : 0, height: '1.25rem', '@container (max-width: 15rem)': { height: '2.5rem' } }}>
      <Box role="status" aria-live="polite" aria-atomic="true" sx={{ gridArea: '1 / 1', display: 'flex', height: '100%', alignItems: 'center', minWidth: 0, gap: 0.5 }}>
        {status ? <>
          {failed && <ErrorOutlineOutlined color="warning" aria-hidden sx={{ fontSize: '1rem' }} />}
          {compact && <VisuallyHidden>{status}</VisuallyHidden>}
          {visibleTitle}
        </> : notice?.severity === 'info' && <>
          {overflow && <VisuallyHidden>{title}</VisuallyHidden>}
          {visibleTitle}
          {body && body !== title && <VisuallyHidden>{body}</VisuallyHidden>}
        </>}
      </Box>
      {!status && notice && notice.severity !== 'info' && <Box role="alert" sx={{ gridArea: '1 / 1', display: 'flex', height: '100%', alignItems: 'center', gap: 0.5, minWidth: 0 }}>
        <ErrorOutlineOutlined color={notice.severity} aria-hidden sx={{ fontSize: '1rem' }} />
        {overflow && <VisuallyHidden>{title}</VisuallyHidden>}
        {visibleTitle}
        {body && body !== title && <VisuallyHidden>{body}</VisuallyHidden>}
      </Box>}
      {details && <Button size="small" aria-label={label === 'Status' ? 'Show details' : label + ' details'} aria-haspopup="dialog"
        onFocus={() => { triggerFocused.current = true; }} onBlur={() => { triggerFocused.current = false; }} aria-expanded={open}
        aria-controls={open ? popover : undefined} onClick={event => setAnchor(event.currentTarget)}
        sx={{ p: 0, color: 'text.primary', textDecoration: 'underline', textUnderlineOffset: '0.18em', minWidth: 0, flex: 'none', lineHeight: '1.25rem' }}>Details</Button>}
    </Box>
    <Popover id={popover} disableRestoreFocus={!details} open={open} anchorEl={anchor} onClose={() => setAnchor(null)} disableScrollLock
      anchorOrigin={{ vertical: 'bottom', horizontal: 'left' }}
      slotProps={{ paper: { role: 'dialog', 'aria-label': 'Details', sx: { ...detailStyle, p: 2, width: '22rem' } } }}>
      {(!body || (overflow && body !== title)) && <Typography variant="subtitle2">{title}</Typography>}
      {body && <Typography variant="body2">{body}</Typography>}
      {notice?.details && <Typography variant="body2">{notice.details}</Typography>}
      <Button size="small" onClick={() => setAnchor(null)}>Close</Button>
    </Popover>
  </ReservedRegion>;
}

// Error lines lead with an icon so the tone never rests on colour alone.
const errorIconStyle = { flex: 'none', fontSize: '1rem', mt: '0.125rem', color: 'error.main' } as const;
const errorIconSpace = 'calc(1rem + 4px)';

export function StatusLine({ id, text, tone = 'secondary', essential = false, size, summary, detailsOnly = false, quietSummary = false, reserveTexts }: { id: string; text: string | null; tone?: 'secondary' | 'error'; essential?: boolean; size?: Size; summary?: string; detailsOnly?: boolean; quietSummary?: boolean; reserveTexts?: readonly string[] }) {
  const [expandedText, setExpandedText] = useState<string | null>(null);
  const open = text !== null && expandedText === text;
  if (expandedText !== null && expandedText !== text) setExpandedText(null);
  const { probe, overflow } = useContentFit(text);
  const details = detailsOnly || overflow;
  const minimum = size ?? { xs: sizes.essentialStatusLine.narrow, sm: sizes.essentialStatusLine.wide };
  const essentialSx: SxProps<Theme> = {
    minHeight: Object.fromEntries(Object.entries(minimum).map(([key, value]) => [key, `${value / 16}rem`])) as Record<string, string>,
    minWidth: 0,
    ...(reserveTexts?.length ? { display: 'grid' } : {}),
  };
  if (essential) return <Box data-reserved-region={id} sx={essentialSx}>
    {reserveTexts?.map((copy) => (
      <Typography key={copy} component="span" aria-hidden="true" variant="body2"
        sx={{
          gridArea: '1 / 1', lineHeight: '1.25rem', overflowWrap: 'anywhere', visibility: 'hidden', pointerEvents: 'none',
          '&::before': { content: `${JSON.stringify(copy)} / ""` },
        }} />
    ))}
    <Typography data-region-content variant="body2" role={tone === 'error' ? 'alert' : 'status'}
      sx={{ ...(reserveTexts?.length ? { gridArea: '1 / 1' } : {}), lineHeight: '1.25rem', overflowWrap: 'anywhere', visibility: text ? 'visible' : 'hidden', color: tone === 'error' ? 'error.main' : 'text.secondary' }}>
      {tone === 'error' && text && <ErrorOutlineOutlined aria-hidden focusable="false"
        sx={{ ...errorIconStyle, mt: 0, mr: 0.5, verticalAlign: '-0.1875rem' }} />}
      {text || '\u00a0'}
    </Typography>
  </Box>;
  const summaryText = summary ?? 'Details available';
  // A quiet summary is announced but not shown, since the section's status chip already says it and carries its tone.
  const quiet = details && quietSummary;
  return <><ReservedRegion id={id} size={size ?? { xs: sizes.statusLine.narrow, sm: sizes.statusLine.wide }}>
    <Box ref={probe} aria-hidden sx={probeStyle}><Typography variant="body2" data-fit-text={text} sx={{ lineHeight: '1.25rem', overflowWrap: 'anywhere', paddingInlineStart: tone === 'error' ? errorIconSpace : 0 }} /></Box>
    <Box data-region-content sx={{ display: 'flex', columnGap: 1, rowGap: 0, alignItems: 'flex-start', visibility: text ? 'visible' : 'hidden' }}>
      {tone === 'error' && !quiet && <ErrorOutlineOutlined aria-hidden focusable="false" sx={{ ...errorIconStyle, mr: -0.5 }} />}
      <Box sx={{ display: 'flex', columnGap: 1, rowGap: 0, flexWrap: 'wrap', alignItems: 'flex-start', minWidth: 0 }}>
        {quiet ? <VisuallyHidden role={tone === 'error' && detailsOnly ? 'alert' : 'status'}>{summaryText}</VisuallyHidden>
          : <Typography variant="body2" role={tone === 'error' && (!details || detailsOnly) ? 'alert' : 'status'}
            sx={{ lineHeight: '1.25rem', overflowWrap: 'anywhere', color: tone === 'error' ? 'error.main' : 'text.secondary' }}>
            {details ? summaryText : text || '\u00a0'}
          </Typography>}
        {details && <Button onClick={() => setExpandedText(text)} size="small" sx={{ p: 0, minWidth: 0, lineHeight: '1.25rem', flex: 'none' }}>Show details</Button>}
      </Box>
    </Box>
  </ReservedRegion><Dialog open={open} onClose={() => setExpandedText(null)}><DialogTitle>Details</DialogTitle><DialogContent sx={detailStyle}><Typography role={tone === 'error' ? 'alert' : undefined}>{text}</Typography></DialogContent><Button onClick={() => setExpandedText(null)}>Close</Button></Dialog></>;
}

export function ReservedValue({ id, value }: { id: string; value: number | null | undefined }) {
  const label = value == null ? '—' : value > 9_999_999 ? '10M+' : new Intl.NumberFormat('en-US').format(value);
  return <Box component="span" data-reserved-region={id} sx={{ color: value === undefined ? 'text.disabled' : undefined, display: 'inline-block', inlineSize: `${sizes.value.chars}ch`, fontVariantNumeric: 'tabular-nums', textAlign: 'end', whiteSpace: 'nowrap' }}>
    <Box component="span" data-region-content>{label}</Box>
  </Box>;
}

export function LoadingFrame({ label, title }: { label: string; title?: string }) {
  const [visible, setVisible] = useState(false);
  useEffect(() => { const timer = setTimeout(() => setVisible(true), sizes.loadingLabelDelayMs); return () => clearTimeout(timer); }, []);
  return (
    <Box data-region-content sx={{ animation: `${labelEnter} 200ms ease-out both`, '@media (prefers-reduced-motion: reduce)': { animation: 'none' } }}>
      <SettingsSectionSkeleton title={title} statusLabel={visible ? label : undefined} />
    </Box>
  );
}

export function ReservedSection({ id, size, loading, label, title, children, grow = false }: { id: string; size: Size; loading?: boolean; label: string; title?: string; children: ReactNode; grow?: boolean }) {
  return <ReservedRegion id={id} size={size} grow={grow}><RevealGroup fallback={<LoadingFrame label={label} title={title} />}>
    {loading ? <LoadingFrame label={label} title={title} /> : <Box data-region-content>{children}</Box>}
  </RevealGroup></ReservedRegion>;
}

export function summarize(text: string, maximum: number): string {
  const normalized = text.replace(/\s+/gu, ' ').trim();
  const segments = [...new Intl.Segmenter(undefined, { granularity: 'grapheme' }).segment(normalized)].map((part) => part.segment);
  if (segments.length <= maximum) return normalized;
  let cut = segments.slice(0, maximum - 1).join('');
  const boundary = cut.lastIndexOf(' ');
  if (boundary > maximum * 0.6) cut = cut.slice(0, boundary);
  return `${cut}…`;
}

export function BoundedSummary({ text, maximum }: { text: string; maximum: number }) {
  const node = useRef<HTMLSpanElement>(null);
  const summary = summarize(text, maximum);
  const [fitted, setFitted] = useState(summary);
  useLayoutEffect(() => {
    const element = node.current;
    const parent = element?.parentElement;
    if (!element || !parent) return;
    const measure = () => {
      const box = parent.getBoundingClientRect();
      if (!box.width || !box.height) { setFitted(summary); return; }
      const previous = element.textContent;
      const range = document.createRange();
      const fits = (value: string) => {
        element.textContent = value;
        range.selectNodeContents(element);
        return [...range.getClientRects()].every((rect) => rect.left >= box.left && rect.right <= box.right && rect.top >= box.top && rect.bottom <= box.bottom);
      };
      let value = summary;
      if (!fits(summary)) {
        const parts = [...new Intl.Segmenter(undefined, { granularity: 'grapheme' }).segment(summary)].map((part) => part.segment);
        let low = 0, high = parts.length;
        while (low < high) {
          const middle = Math.ceil((low + high) / 2);
          if (fits(parts.slice(0, middle).join('').trimEnd() + '…')) low = middle;
          else high = middle - 1;
        }
        value = parts.slice(0, low).join('').trimEnd() + '…';
      }
      element.textContent = previous;
      setFitted(value);
    };
    measure();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    observer?.observe(parent);
    document.fonts?.addEventListener('loadingdone', measure);
    return () => { observer?.disconnect(); document.fonts?.removeEventListener('loadingdone', measure); };
  }, [summary]);
  return <span ref={node} data-region-content>{fitted}</span>;
}
