import { Alert, Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, Stack, Typography } from '@mui/material';
import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import { formatMessageTime } from '../../analytics/formatAnalytics';
import { useStartupMessage } from '../../hooks/useStartupMessage';
import { startupCopy } from '../../services/startupCopy';

import type { FindingsState, FindingsStore } from '../../store/findingsStore';
import { StatusLine } from '../ui/ReservedRegion';
import { StartupStatus } from '../ui/StartupStatus';

function showCitation(view: HTMLElement, row: HTMLElement) {
  view.scrollTop = 0;
  const tall = row.getBoundingClientRect().height > view.getBoundingClientRect().height;
  row.scrollIntoView?.({ block: tall ? 'start' : 'nearest' });
  const mark = row.querySelector('mark');
  if (tall && mark && mark.getBoundingClientRect().bottom > view.getBoundingClientRect().bottom) {
    mark.scrollIntoView?.({ block: 'center' });
  }
}

export const quoteDialogSlots = {
  container: { sx: { alignItems: 'flex-start' } },
  paper: { sx: { minHeight: 'min(31rem, calc(100% - 64px))', '@media (min-width: 600px)': { minHeight: 'min(21rem, calc(100% - 64px))' }, maxHeight: 'calc(100% - 64px)' } },
} as const;

export function MentionEvidenceDialog({ state, actions, onExited }: {
  state: Pick<FindingsState, 'source' | 'sourceLoading' | 'sourceError' | 'retrySource'> & Partial<Pick<FindingsState, 'sourceContext' | 'contextLoading' | 'contextError'>>;
  actions: Pick<FindingsStore['actions'], 'closeSource'> & Partial<Pick<FindingsStore['actions'], 'showContext'>>;
  onExited?: () => void;
}) {
  const readiness = useStartupMessage('report');
  const startup = readiness === startupCopy.report.starting ? 'Opening message…' : readiness;
  const source = state.source;
  const span = source?.browser_span;
  const canExpand = !startup && source && actions.showContext && !state.sourceContext;
  const [overflowing, setOverflowing] = useState(false);
  const measureQuote = useCallback((view: HTMLDivElement | null) => {
    if (!view || !source || state.sourceContext) return;
    const measure = () => setOverflowing(view.scrollHeight > view.clientHeight);
    measure();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(measure);
    observer.observe(view);
    if (view.firstElementChild) observer.observe(view.firstElementChild);
    return () => observer.disconnect();
  }, [source, state.sourceContext]);
  const actionFocused = useRef(false);
  const close = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    if (state.sourceError && actionFocused.current) {
      close.current?.focus({ preventScroll: true });
      actionFocused.current = false;
    }
  }, [state.sourceError]);
  const citation = useCallback((row: HTMLDivElement | null) => {
    const view = row?.closest<HTMLElement>('[tabindex="0"]');
    if (!row || !view) return;
    if (actionFocused.current) view.focus({ preventScroll: true });
    actionFocused.current = false;
    showCitation(view, row);
  }, []);
  return <Dialog open={state.sourceLoading || source !== null || state.sourceError !== null} onClose={actions.closeSource}
    onTransitionExited={onExited}
    slotProps={actions.showContext ? { ...quoteDialogSlots,
      paper: { sx: { ...quoteDialogSlots.paper.sx, height: 'min(28rem, calc(100% - 64px))' } },
    } : quoteDialogSlots}
    fullWidth maxWidth="md" aria-labelledby="finding-source-title" data-journey-state="findings.source">
    <DialogTitle id="finding-source-title">Saved message</DialogTitle>
    <DialogContent ref={measureQuote} dividers tabIndex={state.sourceContext || (source && overflowing) ? 0 : undefined} sx={theme => ({ scrollbarGutter: 'stable',
      ...(canExpand && { flexGrow: 0, borderBottom: 0, pb: 1 }),
      '& mark': { color: 'inherit', backgroundColor: `color-mix(in oklch, ${theme.vars.palette.chart.categorical7} 24%, transparent)` },
    })}>
      <Box sx={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)' }}>
        {startup && <StartupStatus message={startup} sx={{ gridArea: '1 / 1', alignSelf: 'start', position: 'sticky', top: 0 }} />}
        <Box sx={{ gridArea: '1 / 1', visibility: startup ? 'hidden' : undefined }}>
          {state.sourceLoading && <Typography role="status">Opening message…</Typography>}
          {state.sourceError && <Alert severity="warning">{state.sourceError}</Alert>}
          {source && <Stack spacing={2}>
            <Typography>{source.direction === 'inbound' ? 'Received' : 'Sent'}{' \u00b7 '}{formatMessageTime(source.reference.sent_at)}</Typography>
            {!state.sourceContext && <Box component="blockquote" sx={{ m: 0, p: 2, borderLeft: 3, borderColor: 'divider', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
              {span ? <>{source.text.slice(0, span.start)}<mark>{source.text.slice(span.start, span.end)}</mark>{source.text.slice(span.end)}</> : source.text || 'This message has no text.'}
            </Box>}
            {state.sourceContext && <Stack spacing={2} aria-label="Surrounding saved messages">
              <Typography variant="h6">Surrounding saved messages</Typography>
              <Typography variant="body2">Some messages may be missing.</Typography>
              {state.sourceContext.has_earlier_stored_items && <Typography>Earlier messages not shown.</Typography>}
              {state.sourceContext.items.map((item, index) => <Box key={item.reference.message_ref} ref={index === state.sourceContext!.anchor_index ? citation : undefined}
                aria-current={index === state.sourceContext!.anchor_index ? 'true' : undefined} sx={{ p: 2, border: 1, borderColor: index === state.sourceContext!.anchor_index ? 'primary.main' : 'divider' }}>
                <Typography variant="body2">{index === state.sourceContext!.anchor_index ? 'This quote · ' : ''}{item.direction === 'inbound' ? 'Received' : 'Sent'} · {formatMessageTime(item.reference.sent_at)}</Typography>
                <Typography sx={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{item.browser_span ? <>{item.text.slice(0, item.browser_span.start)}<mark>{item.text.slice(item.browser_span.start, item.browser_span.end)}</mark>{item.text.slice(item.browser_span.end)}</> : item.text || 'This message has no text.'}</Typography>
              </Box>)}
              {state.sourceContext.has_later_stored_items && <Typography>Later messages not shown.</Typography>}
            </Stack>}
          </Stack>}
        </Box>
      </Box>
    </DialogContent>
    {canExpand && <Box sx={{
      display: 'grid', gridTemplateColumns: { xs: 'minmax(0, 1fr)', md: 'auto minmax(0, 1fr)' },
      alignItems: 'center', flexShrink: 0, columnGap: 2, rowGap: 1.5, px: 3, py: 1,
    }}>
      <Button sx={{ justifySelf: 'start' }} onFocus={() => { actionFocused.current = true; }}
        onBlur={() => { actionFocused.current = false; }}
        onClick={state.contextLoading ? undefined : actions.showContext} aria-disabled={state.contextLoading}>
        Show surrounding messages
      </Button>
      <StatusLine id="quote-context-feedback" essential size={{ xs: 40, md: 20 }}
        text={state.contextLoading ? 'Opening nearby messages…' : state.contextError ?? null}
        tone={state.contextError ? 'error' : 'secondary'} />
    </Box>}
    <DialogActions sx={{ mt: 'auto' }}>
      {!startup && state.sourceError && state.retrySource && <Button onClick={state.retrySource}>Try again</Button>}
      <Button ref={close} onClick={actions.closeSource}>Close</Button></DialogActions>
  </Dialog>;
}
