import { Alert, Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, Stack, Typography, useMediaQuery } from '@mui/material';
import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import { formatMessageTime } from '../../analytics/formatAnalytics';
import { useInterrupted } from '../../hooks/useInterrupted';
import { useSavedResults } from '../../hooks/useStartupMessage';
import { contextRetry, contextUnavailable } from '../../services/questionApi';
import { startupCopy } from '../../services/startupCopy';

import type { FindingsState, FindingsStore } from '../../store/findingsStore';
import { StatusLine } from '../ui/ReservedRegion';
import { ResultSlot } from '../ui/ResultSlot';
import { StartupStatus, WaitingWords } from '../ui/StartupStatus';
import { StoredVersionNote } from '../ui/StoredVersionNote';

function showCitation(view: HTMLElement, row: HTMLElement, jump = false) {
  if (jump) row.focus({ preventScroll: true });
  else view.scrollTop = 0;
  const tall = row.getBoundingClientRect().height > view.getBoundingClientRect().height;
  row.scrollIntoView?.({ block: tall ? 'start' : jump ? 'center' : 'nearest' });
  const mark = row.querySelector('mark');
  if (tall && mark && mark.getBoundingClientRect().bottom > view.getBoundingClientRect().bottom) {
    mark.scrollIntoView?.({ block: 'center' });
  }
}

function historyNotice(earlier: boolean, later: boolean) {
  const hidden = earlier && later ? 'Earlier and later messages aren’t shown'
    : earlier ? 'Earlier messages aren’t shown' : later ? 'Later messages aren’t shown' : null;
  return hidden ? `${hidden}, and some in between may be missing.` : 'Some messages may be missing.';
}

function jumpToMessage(row: HTMLDivElement | null) {
  const view = row?.closest<HTMLElement>('[tabindex="0"]');
  if (row && view) showCitation(view, row, true);
}

export const quoteDialogSlots = {
  container: { sx: { alignItems: 'flex-start' } },
  paper: { sx: { minHeight: 'min(31rem, calc(100% - 64px))', '@media (min-width: 600px)': { minHeight: 'min(21rem, calc(100% - 64px))' }, maxHeight: 'calc(100% - 64px)' } },
} as const;

export function MentionEvidenceDialog({ state, actions, conversations, onExited }: {
  state: Pick<FindingsState, 'source' | 'sourceLoading' | 'sourceError' | 'retrySource'> & Partial<Pick<FindingsState, 'sourceContext' | 'contextLoading' | 'contextError'>>;
  actions: Pick<FindingsStore['actions'], 'closeSource'> & Partial<Pick<FindingsStore['actions'], 'showContext'>>;
  /** The conversations of the fan whose report this quote is from. */
  conversations?: readonly string[];
  onExited?: () => void;
}) {
  const { startup: readiness, renewing } = useSavedResults('report', Boolean(state.source), state.sourceLoading, 'findings', conversations);
  const startup = readiness === startupCopy.report.starting ? 'Opening message…' : readiness;
  const source = state.source;
  const reply = state.sourceContext?.reply_to;
  const original = useRef<HTMLDivElement>(null);
  const citation = useRef<HTMLDivElement | null>(null);
  const narrow = useMediaQuery('(max-width: 599px)');
  const span = source?.browser_span;
  const [expandable, setExpandable] = useState(false);
  const hasAction = Boolean(source && actions.showContext && !state.sourceContext);
  if (!renewing && expandable !== hasAction) setExpandable(hasAction);
  const canExpand = !startup && expandable;
  const unavailable = state.contextError === contextUnavailable;
  const inactive = renewing || state.contextLoading || unavailable;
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
  const interrupted = useInterrupted();
  useLayoutEffect(() => {
    if (state.sourceError && actionFocused.current) {
      close.current?.focus({ preventScroll: true });
      actionFocused.current = false;
    }
  }, [state.sourceError]);
  const showAnchor = useCallback((row: HTMLDivElement | null) => {
    citation.current = row;
    const view = row?.closest<HTMLElement>('[tabindex="0"]');
    if (!row || !view) return;
    if (actionFocused.current) view.focus({ preventScroll: true });
    actionFocused.current = false;
    showCitation(view, row);
  }, []);
  return <Dialog open={state.sourceLoading || source !== null || state.sourceError !== null} onClose={actions.closeSource}
    onTransitionExited={onExited}
    slotProps={actions.showContext ? { ...quoteDialogSlots,
      paper: { sx: { maxHeight: quoteDialogSlots.paper.sx.maxHeight } },
    } : quoteDialogSlots}
    fullWidth maxWidth="md" aria-labelledby="finding-source-title" data-journey-state="findings.source">
    <DialogTitle id="finding-source-title" sx={actions.showContext ? { pr: 13 } : undefined}>Saved message</DialogTitle>
    <DialogContent ref={measureQuote} dividers tabIndex={state.sourceContext || (source && overflowing) ? 0 : undefined} sx={theme => ({ scrollbarGutter: 'stable',
      ...(canExpand && { flexGrow: 0, borderBottom: 0, pb: 1 }),
      '& mark': { color: 'inherit', backgroundColor: `color-mix(in oklch, ${theme.vars.palette.chart.categorical7} 24%, transparent)` },
    })}>
      <WaitingWords renewing={renewing}>Opening message…</WaitingWords>
      <Box sx={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)' }}>
        {startup && <StartupStatus message={startup} sx={{ gridArea: '1 / 1', alignSelf: 'start', position: 'sticky', top: 0 }} />}
        <Box sx={{ gridArea: '1 / 1', visibility: startup ? 'hidden' : undefined }}>
          <ResultSlot empty={renewing}>
          {state.sourceLoading && <Typography role="status">Opening message…</Typography>}
          {state.sourceError && <Alert severity="warning">{state.sourceError}</Alert>}
          {source && <Stack spacing={2}>
            {!state.sourceContext && <Typography>{source.direction === 'inbound' ? 'Received' : 'Sent'}{' \u00b7 '}{formatMessageTime(source.reference.sent_at)}</Typography>}
            {!state.sourceContext && <Box component="blockquote" sx={{ m: 0, p: 2, borderLeft: 3, borderColor: 'divider', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
              {span ? <>{source.text.slice(0, span.start)}<mark>{source.text.slice(span.start, span.end)}</mark>{source.text.slice(span.end)}</> : source.text || 'This message has no text.'}
            </Box>}
            {!state.sourceContext && source.stored_version_kept && <StoredVersionNote />}
            {state.sourceContext && <Stack spacing={2} aria-label="Surrounding saved messages">
              <Typography variant="h6">Surrounding saved messages</Typography>
              <Typography variant="body2">
                {historyNotice(state.sourceContext.has_earlier_stored_items, state.sourceContext.has_later_stored_items)}
              </Typography>
              {state.sourceContext.items.map((item, index) => <Box key={item.reference.message_ref}
                ref={index === state.sourceContext!.anchor_index ? showAnchor : index === reply ? original : undefined}
                tabIndex={index === state.sourceContext!.anchor_index || index === reply ? -1 : undefined}
                aria-current={index === state.sourceContext!.anchor_index ? 'true' : undefined} sx={{ p: 2, border: 1, borderColor: index === state.sourceContext!.anchor_index ? 'primary.main' : 'divider' }}>
                <Typography variant="body2">
                  {index === state.sourceContext!.anchor_index ? 'This quote · ' : index === reply ? 'Original message · ' : ''}{item.direction === 'inbound' ? 'Received' : 'Sent'} · {formatMessageTime(item.reference.sent_at)}
                </Typography>
                {index === state.sourceContext!.anchor_index && reply != null &&
                  <Button onClick={() => jumpToMessage(original.current)}>Go to original message</Button>}
                {index === reply && <Button onClick={() => jumpToMessage(citation.current)}>Back to reply</Button>}
                <Typography sx={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{item.browser_span ? <>{item.text.slice(0, item.browser_span.start)}<mark>{item.text.slice(item.browser_span.start, item.browser_span.end)}</mark>{item.text.slice(item.browser_span.end)}</> : item.text || 'This message has no text.'}</Typography>
                {item.stored_version_kept && <StoredVersionNote />}
              </Box>)}
              {reply != null && typeof reply === 'object' && <Box ref={original} tabIndex={-1}
                sx={{ p: 2, border: 1, borderColor: 'divider' }}>
                <Typography variant="subtitle2">The message this replied to</Typography>
                <Typography variant="body2">{reply.direction === 'inbound' ? 'Received' : 'Sent'} · {formatMessageTime(reply.reference.sent_at)}</Typography>
                <Typography sx={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{reply.text || 'This message has no text.'}</Typography>
                {reply.stored_version_kept && <StoredVersionNote />}
                <Button onClick={() => jumpToMessage(citation.current)}>Back to reply</Button>
              </Box>}
            </Stack>}
          </Stack>}
          </ResultSlot>
        </Box>
      </Box>
    </DialogContent>
    {canExpand && <Box sx={{
      display: 'grid', gridTemplateColumns: { xs: 'minmax(0, 1fr)', md: 'auto minmax(0, 1fr)' },
      alignItems: 'center', flexShrink: 0, columnGap: 2, px: 3, pt: 1, pb: narrow ? 3 : 1,
      '@media (max-width: 439px)': {
        '& [data-region-content]': { fontSize: '0.75rem' },
      },
    }}>
      <Button sx={{ justifySelf: 'start', ...(unavailable && { color: 'text.disabled', pointerEvents: 'none' }) }}
        onFocus={() => { actionFocused.current = true; }}
        onBlur={() => { actionFocused.current = false; }}
        onClick={inactive ? undefined : actions.showContext} aria-disabled={inactive} disabled={interrupted}>
        Show surrounding messages
      </Button>
      <StatusLine id="quote-context-feedback" essential size={{ xs: 20 }}
        text={state.contextLoading ? 'Opening surrounding messages…'
          : narrow && state.contextError === contextRetry ? "Couldn't open these messages. Try again." : state.contextError ?? null}
        tone={state.contextError ? 'error' : 'secondary'} />
    </Box>}
    <DialogActions sx={{ mt: 'auto', ...(actions.showContext && { p: 0 }) }}>
      {!startup && state.sourceError && state.retrySource && <Button disabled={interrupted} onClick={state.retrySource}>Try again</Button>}
      <Button ref={close} sx={actions.showContext ? { position: 'absolute', top: 12, right: 12 } : undefined}
        onClick={actions.closeSource}>Close</Button>
    </DialogActions>
  </Dialog>;
}
