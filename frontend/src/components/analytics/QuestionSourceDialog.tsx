import { Alert, Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, Stack, Typography } from '@mui/material';

import { quoteDialogSlots } from './MentionEvidenceDialog';
import { formatMessageTime } from '../../analytics/formatAnalytics';
import { useInterrupted } from '../../hooks/useInterrupted';
import { useSavedResults, useStartupMessage } from '../../hooks/useStartupMessage';
import type { QuestionState, QuestionStore } from '../../store/questionStore';
import { ResultSlot } from '../ui/ResultSlot';
import { StartupStatus, WaitingWords } from '../ui/StartupStatus';
import { StoredVersionNote } from '../ui/StoredVersionNote';

export function QuestionSourceDialog({ state, actions }: { state: QuestionState; actions: QuestionStore['actions'] }) {
  const { startup: analytics, renewing } = useSavedResults('analytics', Boolean(state.source), state.sourceLoading);
  const inbox = useStartupMessage('inbox');
  const interrupted = useInterrupted();
  const { source, thread, threadPhase } = state;
  // The quote and its copy in the open page can be checked at different times.
  const matching = thread?.items.find(item => item.message_id === source?.location.message_id);
  const quoteKept = source?.stored_version_kept || matching?.stored_version_kept;
  const phaseMessage = !state.canRun ? analytics ?? state.message : threadPhase === 'messages' ? inbox ?? 'Loading saved messages…' : analytics ?? 'Opening message…';
  return (
    <Dialog open={state.sourceLoading || source !== null || state.sourceError !== null} onClose={actions.closeSource} fullWidth maxWidth="md"
      slotProps={{ ...quoteDialogSlots, paper: { sx: { ...quoteDialogSlots.paper.sx, height: 'calc(100% - 64px)' } } }}
      aria-labelledby="question-source-title" data-journey-state="questions.source">
      <DialogTitle id="question-source-title">Saved message</DialogTitle>
      <DialogContent dividers sx={{ scrollbarGutter: 'stable' }}>
        <WaitingWords renewing={renewing}>Opening message…</WaitingWords>
        <ResultSlot empty={renewing}>
        {state.sourceLoading && <StartupStatus message={phaseMessage} />}
        {state.sourceError && <Alert severity="warning">{state.sourceError}</Alert>}
        {source && <Stack spacing={2}>
          <Typography variant="subtitle2">Matching message · {source.direction === 'inbound' ? 'Received' : 'Sent'} · {formatMessageTime(source.reference.sent_at)}</Typography>
          <Box component="blockquote" sx={{ m: 0, p: 2, borderLeft: 3, borderColor: 'divider', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
            {source.text || 'This message has no text.'}
          </Box>
          {quoteKept && <StoredVersionNote />}
          <Button variant="outlined" onClick={() => void actions.openConversation()} disabled={interrupted || threadPhase !== null} sx={{ alignSelf: 'flex-start' }}>
            <Box component="span" sx={{ display: 'grid' }}>
              <Box component="span" aria-hidden={Boolean(thread)} sx={{ gridArea: '1 / 1', visibility: thread ? 'hidden' : 'visible' }}>Open conversation</Box>
              <Box component="span" aria-hidden={!thread} sx={{ gridArea: '1 / 1', visibility: thread ? 'visible' : 'hidden' }}>Show latest messages</Box>
            </Box>
          </Button>
          <StartupStatus variant="body2" data-question-status="history"
            sx={{ minHeight: '1.5em', lineHeight: 1.5 }} message={threadPhase ? phaseMessage : null} />
          {thread && <>
            <Typography component="h3" variant="h6">Saved messages</Typography>
            {thread.conversation_coverage.status !== 'complete' && <Alert severity="info">Only messages saved so far are shown. This may not be the full conversation.</Alert>}
            <Stack component="ol" spacing={1.5} sx={{ pl: 2 }} aria-label="Saved messages">
              {thread.items.map((message) => <Box component="li" key={message.message_id} sx={{ overflowWrap: 'anywhere' }}>
                <Typography variant="caption" color="text.secondary">
                  {message.direction === 'inbound' ? 'Received' : 'Sent'} · {formatMessageTime(message.sent_at)}
                </Typography>
                <Typography sx={{ whiteSpace: 'pre-wrap' }}>{message.text || 'This message has no text.'}</Typography>
                {(message === matching ? quoteKept : message.stored_version_kept) && <StoredVersionNote />}
              </Box>)}
            </Stack>
            {thread.items.length === 0 && <Typography>No messages are available on this page.</Typography>}
            {thread.older_cursor && <Button disabled={interrupted} onClick={() => void actions.openConversation(true)}>Show older messages</Button>}
          </>}
        </Stack>}
        </ResultSlot>
      </DialogContent>
      <DialogActions>
        {state.sourceError && state.retrySource && <Button disabled={interrupted} onClick={state.retrySource}>Try again</Button>}
        <Button onClick={actions.closeSource}>Close</Button></DialogActions>
    </Dialog>
  );
}
