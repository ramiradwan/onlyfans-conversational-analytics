import { Alert, Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, Stack, Typography } from '@mui/material';
import { formatMessageTime } from '../../analytics/formatAnalytics';
import { useStartupMessage } from '../../hooks/useStartupMessage';
import { startupCopy } from '../../services/startupCopy';

import type { FindingsState, FindingsStore } from '../../store/findingsStore';
import { StartupStatus } from '../ui/StartupStatus';

function showCitation(row: HTMLDivElement | null) {
  row?.scrollIntoView?.({ block: 'center' });
}

export const quoteDialogSlots = {
  container: { sx: { alignItems: 'flex-start' } },
  paper: { sx: { minHeight: 'min(31rem, calc(100% - 64px))', '@media (min-width: 600px)': { minHeight: 'min(21rem, calc(100% - 64px))' }, maxHeight: 'calc(100% - 64px)' } },
} as const;

export function MentionEvidenceDialog({ state, actions }: {
  state: Pick<FindingsState, 'source' | 'sourceLoading' | 'sourceError' | 'retrySource'> & Partial<Pick<FindingsState, 'sourceContext' | 'contextLoading' | 'contextError'>>;
  actions: Pick<FindingsStore['actions'], 'closeSource'> & Partial<Pick<FindingsStore['actions'], 'showContext'>>;
}) {
  const readiness = useStartupMessage('report');
  const startup = readiness === startupCopy.report.starting ? 'Opening message…' : readiness;
  const source = state.source;
  const span = source?.browser_span;
  return <Dialog open={state.sourceLoading || source !== null || state.sourceError !== null} onClose={actions.closeSource}
    slotProps={quoteDialogSlots}
    fullWidth maxWidth="md" aria-labelledby="finding-source-title" data-journey-state="findings.source">
    <DialogTitle id="finding-source-title">Saved message</DialogTitle>
    <DialogContent dividers tabIndex={state.sourceContext ? 0 : undefined} sx={theme => ({ scrollbarGutter: 'stable',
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
            <Typography variant="body2">Checked against the saved message when opened.{span && ' The highlight shows the exact phrase.'}</Typography>
            {actions.showContext && !state.sourceContext && <Button onClick={actions.showContext} disabled={state.contextLoading}>Show surrounding messages</Button>}
            {state.contextLoading && <Typography role="status">Opening nearby messages…</Typography>}
            {state.contextError && <Alert severity="warning">{state.contextError}</Alert>}
            {state.sourceContext && <Stack spacing={2} aria-label="Surrounding saved messages">
              <Typography variant="h6">Surrounding saved messages</Typography>
              <Typography variant="body2">Some messages may be missing.</Typography>
              <Typography>{state.sourceContext.has_earlier_stored_items ? 'More saved messages before this.' : 'No more saved messages before this.'}</Typography>
              {state.sourceContext.items.map((item, index) => <Box key={item.reference.message_ref} ref={index === state.sourceContext!.anchor_index ? showCitation : undefined}
                aria-current={index === state.sourceContext!.anchor_index ? 'true' : undefined} sx={{ p: 2, border: 1, borderColor: index === state.sourceContext!.anchor_index ? 'primary.main' : 'divider' }}>
                <Typography variant="body2">{index === state.sourceContext!.anchor_index ? 'This quote · ' : ''}{item.direction === 'inbound' ? 'Received' : 'Sent'} · {formatMessageTime(item.reference.sent_at)}</Typography>
                <Typography sx={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{item.browser_span ? <>{item.text.slice(0, item.browser_span.start)}<mark>{item.text.slice(item.browser_span.start, item.browser_span.end)}</mark>{item.text.slice(item.browser_span.end)}</> : item.text || 'This message has no text.'}</Typography>
              </Box>)}
              <Typography>{state.sourceContext.has_later_stored_items ? 'More saved messages after this.' : 'No more saved messages after this.'}</Typography>
            </Stack>}
          </Stack>}
        </Box>
      </Box>
    </DialogContent>
    <DialogActions>
      {!startup && state.sourceError && state.retrySource && <Button onClick={state.retrySource}>Try again</Button>}
      <Button onClick={actions.closeSource}>Close</Button></DialogActions>
  </Dialog>;
}
