import { Alert, Box, Button, MenuItem, Stack, TableBody, TableCell, TableContainer, TableRow, TextField, Typography } from '@mui/material';
import { useEffect, useMemo, useState, useSyncExternalStore, type ReactNode } from 'react';
import { useStore } from 'zustand';

import { MessageCard } from './MessageCard';
import { ReadingTable } from './ReadingTable';
import { formatMessageTime } from '../../analytics/formatAnalytics';
import { activityWeekMs, type QuestionId } from '../../analytics/questionContract';
import { initialQuestionDates, localDate, localMinute, makeActivityPlan, makeQuestionPlan } from '../../analytics/questionWindow';
import { useInterrupted } from '../../hooks/useInterrupted';
import { quiet, usePageStatus } from '../../hooks/usePageStatus';
import { useQuietReturn, useSavedResults } from '../../hooks/useStartupMessage';
import { appError, asFailure } from '../../services/startupCopy';
import { createQuestionStore, type QuestionStore } from '../../store/questionStore';
import { bridgeTransportStore, type BridgeTransportStore, type TransportListener } from '../../store/transportStore';
import { Panel, VisuallyHidden } from '../ui';
import { Covered, useOpenUncovered } from '../ui/Covered';
import { Missing, ReadSign } from '../ui/Missing';
import { ReadShape } from '../ui/ReadShape';
import { ResultSlot } from '../ui/ResultSlot';
import { WaitingWords } from '../ui/StartupStatus';

const labels: Record<QuestionId, string> = {
  'no_later_creator_reply.v1': 'No later reply from you',
  'participant_activity_decline.v1': 'Conversations going quiet',
  'pricing_discussions.v1': 'Pricing discussions',
};

function QuestionField({ onChange, ...props }: { value: QuestionId; disabled: boolean; onChange: (id: QuestionId) => void; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const shown = useOpenUncovered(open);
  return <TextField select size="small" label="Question" sx={{ maxWidth: 440 }} {...props}
    onChange={(event) => { if (!props.disabled) onChange(event.target.value as QuestionId); }}
    slotProps={{ select: { open: shown, onOpen: () => setOpen(true), onClose: () => setOpen(false) } }} />;
}

export function ConversationQuestions({ controller, transport = bridgeTransportStore }: {
  controller?: QuestionStore;
  transport?: Pick<BridgeTransportStore, 'getState' | 'subscribe'>;
}) {
  const questions = useMemo(() => controller ?? createQuestionStore(), [controller]);
  const state = useStore(questions);
  const [question, setQuestion] = useState<QuestionId>('no_later_creator_reply.v1');
  const [dates, setDates] = useState(initialQuestionDates);
  const [openedAt] = useState(() => new Date());
  const [chosenTime, setChosenTime] = useState<{ account: string | null; value: string } | null>(null);
  const [validation, setValidation] = useState<string | null>(null);
  const { creatorAccountId } = transport.getState();
  const cutoff = useSyncExternalStore(transport.subscribe, () => {
    const { catchupFreshness, coverage } = transport.getState();
    return catchupFreshness?.proven_until ?? coverage.as_of;
  });
  const through = chosenTime && chosenTime.account === creatorAccountId
    ? chosenTime.value : localMinute(cutoff ? new Date(cutoff) : openedAt);
  const activity = question === 'participant_activity_decline.v1';
  useEffect(() => {
    const sync: TransportListener = changes => questions.actions.setContext(transport.getState(), changes);
    const unsubscribe = transport.subscribe(sync);
    sync();
    return () => { unsubscribe(); questions.actions.dispose(); };
  }, [questions, transport]);
  const enabled = state.catalog?.questions.find((item) => item.question === question)?.enabled === true;
  const listing = state.canRun && !state.catalog;
  const busy = state.status === 'running' || listing;
  const interrupted = useInterrupted(transport);
  const choices = (Object.keys(labels) as QuestionId[]).filter(id => id === question
    || state.catalog?.questions.some(item => item.question === id && item.enabled));
  const { startup, renewing } = useSavedResults('questions', Boolean(state.result), busy || !state.canRun);
  const failure = asFailure(startup) ?? (state.failure && { missing: 'questions' as const, ...state.failure });
  usePageStatus(typeof startup === 'string' ? { label: startup, sentence: 'You can run a question after that.', waiting: true } : failure ? quiet : null);
  const missing = state.answerFailure ? { missing: 'answer' as const, ...state.answerFailure } : failure;
  const feedback = renewing || startup ? null : (!state.canRun ? state.message : validation ?? (busy
    ? listing ? 'Loading available questions…' : 'Checking saved conversations…'
    : state.message));
  const feedbackError = state.canRun && !startup && Boolean(validation);
  const result = state.result;
  const resultsLive = useQuietReturn(renewing, result && String(state.pageNumber));
  const activityResult = result?.question.plan.question === 'participant_activity_decline.v1';
  const undetermined = result?.page.undetermined_conversation_count ?? 0;
  function submit(event: React.FormEvent) {
    event.preventDefault();
    if (busy || interrupted) return;
    try {
      const plan = activity ? makeActivityPlan(through) : makeQuestionPlan(question, dates.start, dates.end);
      if (activity) setChosenTime({ account: creatorAccountId, value: through });
      setValidation(null);
      void questions.actions.run(plan);
    } catch (error) { setValidation(error instanceof Error ? error.message : appError); }
  }
  function changeDates(field: 'start' | 'end', value: string) {
    setDates((previous) => ({ ...previous, [field]: value }));
    setValidation(null);
    questions.actions.invalidate('Dates changed. Run the question again.');
  }
  const blocked = interrupted || Boolean(failure);
  return <>
    <Panel component="section" aria-labelledby="conversation-questions-title" sx={{ p: { xs: 2, sm: 3 }, minWidth: 0 }}
      data-journey-state="questions.controls">
      <Stack spacing={2}>
        <Stack direction="row" sx={{ alignItems: 'center' }}>
          <VisuallyHidden as="h2" id="conversation-questions-title">Conversation questions</VisuallyHidden>
          <Typography variant="body2" color="text.secondary">
            Find saved conversations and inspect the messages behind each result.
          </Typography>
          <ReadSign failure={missing} />
        </Stack>
        <Covered cover={asFailure(startup) && <Missing failure={failure}><ReadShape kind="text" width="70%" /></Missing>}>
        <Stack component="form" onSubmit={submit} spacing={2}>
          <QuestionField
            value={question}
            disabled={blocked}
            onChange={(id) => {
              setQuestion(id);
              setValidation(null);
              questions.actions.invalidate('Question changed. Run it again.');
            }}
          >
            {choices.map(id => <MenuItem key={id} value={id}>
              {labels[id]}{state.catalog && id === question && !enabled ? ' — not available yet' : ''}
            </MenuItem>)}
          </QuestionField>
          {activity ? (
            <TextField size="small" type="datetime-local" label="Compare through" value={through} disabled={blocked} sx={{ maxWidth: 440 }}
              onChange={(event) => {
                setChosenTime({ account: creatorAccountId, value: event.target.value });
                setValidation(null);
                questions.actions.invalidate('Comparison time changed. Run the question again.');
              }}
              slotProps={{ inputLabel: { shrink: true }, htmlInput: { max: localMinute(new Date()) } }} />
          ) : (
            <Stack direction={{ xs: 'column', sm: 'row' }} spacing={1.5} sx={{ maxWidth: 440 }}>
              <TextField size="small" type="date" label="Start date" value={dates.start} disabled={blocked} onChange={(event) => changeDates('start', event.target.value)}
                slotProps={{ inputLabel: { shrink: true }, htmlInput: { max: localDate(new Date()) } }} fullWidth />
              <TextField size="small" type="date" label="End date" value={dates.end} disabled={blocked} onChange={(event) => changeDates('end', event.target.value)}
                slotProps={{ inputLabel: { shrink: true }, htmlInput: { max: localDate(new Date()) } }} fullWidth />
            </Stack>
          )}
          <Typography variant="caption" color="text.secondary">
            Dates use {Intl.DateTimeFormat().resolvedOptions().timeZone}.
          </Typography>
          <Box>
            <Button size="small" type="submit" variant="contained" aria-busy={busy} disabled={blocked || !enabled || !state.canRun || (busy && !renewing)} aria-disabled={renewing}>Run question</Button>
          </Box>
          <Box data-question-status="feedback" sx={{ height: { xs: '3.75rem', sm: '2.5rem' }, overflow: 'clip' }}>
            <Missing failure={asFailure(startup) ? null : missing}>
              <WaitingWords renewing={renewing} color="text.secondary">Checking saved conversations…</WaitingWords>
              <Typography
                variant="body2"
                role={feedbackError ? 'alert' : 'status'}
                aria-live={feedbackError ? 'assertive' : 'polite'}
                color={feedbackError ? 'error.main' : 'text.secondary'}
                tabIndex={feedback ? 0 : undefined}
                sx={{ lineHeight: '1.25rem' }}
              >
                {busy || missing ? <><ReadShape kind="text" width="min(90%, 320px)" />
                  {!missing && <VisuallyHidden>{feedback}</VisuallyHidden>}</> : state.message && feedback ? <span data-journey-state="questions.unavailable">{feedback}</span> : feedback}
              </Typography>
            </Missing>
          </Box>
        </Stack>
        <Typography variant="caption" color="text.secondary">
          {activity
            ? 'Compares participant messages in two seven-day periods. The first week needs at least five messages across two UTC dates. A conversation appears when the second week has at least three fewer messages and the count falls by half or more.'
            : 'This checks saved messages only. A message without a later reply does not necessarily need one. Some messages do not include enough information to determine reply status.'}
        </Typography>
        {(result || renewing) && <Box aria-live={resultsLive}><ResultSlot empty={renewing}>{result && <Stack spacing={1.5} data-journey-state="questions.results">
          <Typography variant="caption" color="text.secondary">Messages up to {formatMessageTime(result.question.cutoff)}.</Typography>
          {result.question.selection_clipped_by_retention && result.question.retention_cutoff_exclusive &&
            <Alert severity="info">Results only include messages sent after {formatMessageTime(result.question.retention_cutoff_exclusive)}.</Alert>}
          {result.page.coverage.history !== 'complete' && <Alert severity="info">The saved history may be incomplete. These results describe only the messages read.</Alert>}
          {undetermined > 0 && <Alert severity="warning" data-journey-state="questions.undetermined">
            {activityResult ? 'Activity' : result.question.plan.question === 'pricing_discussions.v1' ? 'Pricing status' : 'Reply status'} could not be determined for {undetermined} {undetermined === 1 ? 'conversation.' : 'conversations.'} Only confirmed matches are counted.
          </Alert>}
          {result.page.rows.length === 0 && <Typography variant="body2" color="text.secondary">
            {activityResult && result.page.coverage.history !== 'complete' && result.page.evaluated_conversation_count === 0
              ? 'There is too little saved history to compare these weeks.'
              : undetermined > 0 ? 'No confirmed matches.' : 'No matches in the messages read.'}
          </Typography>}
          {result.page.truncated && <Alert severity="warning">Only some messages were read. These results are not complete.</Alert>}
          {result.page.rows.length > 0 && <>
            <Typography variant="subtitle2">{result.page.total_matching_conversations ?? result.page.rows.length} {result.page.total_matching_conversations == null
              ? result.page.rows.length === 1 ? 'match on this page' : 'matches on this page'
              : result.page.total_matching_conversations === 1 ? 'matching conversation' : 'matching conversations'}</Typography>
            <TableContainer><ReadingTable title="Conversation question results" labels={activityResult
              ? ['Conversation', 'Earlier week', 'Recent week', 'Source'] : ['Conversation', 'Matching message', 'Source']}>
              <TableBody>{result.page.rows.map((row, index) => <TableRow key={row.conversation_ref}>
                <TableCell><span>Conversation {index + 1}</span>
                  {row.reason !== 'participant_activity_decline' && (
                    <Typography variant="caption" color="text.secondary" component="p">{row.reason === 'pricing_discussion' ? 'Pricing discussion' : 'No later reply'}</Typography>
                  )}
                </TableCell>
                {row.reason === 'participant_activity_decline'
                  ? <><TableCell align="right">{row.earlier_messages}</TableCell><TableCell align="right">{row.recent_messages}</TableCell></>
                  : <TableCell>{formatMessageTime(row.latest_evidence_at)}</TableCell>}
                <TableCell>{row.evidence.map((reference, n) => <Button key={reference.message_ref} size="small" variant="outlined" disabled={blocked}
                  data-result-key={JSON.stringify([reference.conversation_ref, reference.message_ref])} aria-label={activityResult ? undefined : `View source ${n + 1} for conversation ${index + 1}`} onClick={() => void questions.actions.openSource(reference)}>
                  {activityResult
                    ? Date.parse(reference.sent_at) < Date.parse(result.question.cutoff) - activityWeekMs ? 'Earlier week message' : 'Recent week message'
                    : row.evidence.length > 1 ? `Message ${n + 1}` : 'View message'}
                </Button>)}{row.evidence_truncated && <Typography variant="caption" color="text.secondary">Some matching messages are not shown.</Typography>}</TableCell>
              </TableRow>)}</TableBody>
            </ReadingTable></TableContainer>
          </>}
          <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap', alignItems: 'center' }}>
            <Button size="small" variant="outlined" disabled={interrupted || state.pageNumber <= 1} onClick={() => void questions.actions.previous()}>Previous page</Button>
            <Typography variant="body2" color="text.secondary">Page {state.pageNumber}</Typography>
            <Button size="small" variant="outlined" disabled={interrupted || !result.next_cursor || state.pageNumber >= 50} onClick={() => void questions.actions.next()}>Next page</Button>
          </Stack>
        </Stack>}</ResultSlot></Box>}
        </Covered>
      </Stack>
    </Panel>
    <MessageCard origin="questions" state={state} actions={questions.actions} />
  </>;
}
