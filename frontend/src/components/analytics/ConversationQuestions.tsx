import { Alert, Box, Button, MenuItem, Stack, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, TextField, Typography } from '@mui/material';
import { useEffect, useMemo, useState } from 'react';
import { useStore } from 'zustand';

import { QuestionSourceDialog } from './QuestionSourceDialog';
import { activityWeekMs, type QuestionId } from '../../analytics/questionContract';
import { initialQuestionDates, localDate, localMinute, makeActivityPlan, makeQuestionPlan } from '../../analytics/questionWindow';
import { useStartupMessage } from '../../hooks/useStartupMessage';
import { createQuestionStore, type QuestionStore } from '../../store/questionStore';
import { bridgeTransportStore, type BridgeTransportStore } from '../../store/transportStore';
import { Panel } from '../ui';
import { LoadingCaption } from '../ui/Skeletons';
import { StartupText } from '../ui/StartupStatus';

const labels: Record<QuestionId, string> = {
  'no_later_creator_reply.v1': 'No later reply from you',
  'participant_activity_decline.v1': 'Conversations going quiet',
  'pricing_discussions.v1': 'Pricing discussions',
};
const pricingNotice = 'Pricing discussions are not available yet.';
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
  const { creatorAccountId, coverage } = transport.getState();
  const coverageTime = coverage.as_of ? new Date(coverage.as_of) : openedAt;
  const through = chosenTime && chosenTime.account === creatorAccountId
    ? chosenTime.value : localMinute(coverageTime);
  const activity = question === 'participant_activity_decline.v1';
  useEffect(() => {
    const sync = () => questions.actions.setContext(transport.getState());
    const unsubscribe = transport.subscribe(sync);
    sync();
    return () => { unsubscribe(); questions.actions.dispose(); };
  }, [questions, transport]);
  const enabled = state.catalog?.questions.find((item) => item.question === question)?.enabled === true;
  const busy = state.status === 'running' || state.status === 'loading';
  const pricingUnavailable = state.catalog?.questions.some((item) => item.question === 'pricing_discussions.v1' && !item.enabled);
  const startup = useStartupMessage('analytics');
  const feedback = startup ?? validation ?? (busy
    ? state.status === 'running' ? 'Checking saved conversations…' : 'Loading available questions…'
    : state.message);
  const feedbackError = !startup && (Boolean(validation) || state.status === 'error');
  const result = state.result;
  const activityResult = result?.question.plan.question === 'participant_activity_decline.v1';
  const undetermined = result?.page.undetermined_conversation_count ?? 0;
  function submit(event: React.FormEvent) {
    event.preventDefault();
    try {
      const plan = activity ? makeActivityPlan(through) : makeQuestionPlan(question, dates.start, dates.end);
      setValidation(null);
      void questions.actions.run(plan);
    } catch (error) { setValidation(error instanceof Error ? error.message : 'Choose a valid date range.'); }
  }
  function changeDates(field: 'start' | 'end', value: string) {
    setDates((previous) => ({ ...previous, [field]: value }));
    setValidation(null);
    questions.actions.invalidate('Dates changed. Run the question again.');
  }
  return (
    <Panel component="section" aria-labelledby="conversation-questions-title" sx={{ p: { xs: 2, sm: 3 }, minWidth: 0 }}
      data-journey-state="questions.controls">
      <Stack spacing={2}>
        <Box>
          <Typography id="conversation-questions-title" component="h2" variant="h6">Conversation questions</Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mt: 0.25 }}>
            Find saved conversations and inspect the messages behind each result.
          </Typography>
        </Box>
        <Stack component="form" onSubmit={submit} spacing={2}>
          <TextField
            select
            size="small"
            label="Question"
            value={question}
            sx={{ maxWidth: 440 }}
            helperText={pricingUnavailable ? pricingNotice : undefined}
            onChange={(event) => {
              setQuestion(event.target.value as QuestionId);
              setValidation(null);
              questions.actions.invalidate('Question changed. Run it again.');
            }}
          >
            {Object.entries(labels).map(([id, label]) => <MenuItem key={id} value={id}
              disabled={state.catalog?.questions.find((item) => item.question === id)?.enabled !== true}>
              {label}{state.catalog?.questions.find((item) => item.question === id)?.enabled !== true ? ' — not available yet' : ''}
            </MenuItem>)}
          </TextField>
          {activity ? (
            <TextField size="small" type="datetime-local" label="Compare through" value={through} sx={{ maxWidth: 440 }}
              onChange={(event) => {
                setChosenTime({ account: creatorAccountId, value: event.target.value });
                setValidation(null);
                questions.actions.invalidate('Comparison time changed. Run the question again.');
              }}
              slotProps={{ inputLabel: { shrink: true }, htmlInput: { max: localMinute(new Date()) } }} />
          ) : (
            <Stack direction={{ xs: 'column', sm: 'row' }} spacing={1.5} sx={{ maxWidth: 440 }}>
              <TextField size="small" type="date" label="Start date" value={dates.start} onChange={(event) => changeDates('start', event.target.value)}
                slotProps={{ inputLabel: { shrink: true }, htmlInput: { max: localDate(new Date()) } }} fullWidth />
              <TextField size="small" type="date" label="End date" value={dates.end} onChange={(event) => changeDates('end', event.target.value)}
                slotProps={{ inputLabel: { shrink: true }, htmlInput: { max: localDate(new Date()) } }} fullWidth />
            </Stack>
          )}
          <Typography variant="caption" color="text.secondary">
            Dates use {Intl.DateTimeFormat().resolvedOptions().timeZone}. These filters apply only to conversation questions.
          </Typography>
          <Stack direction="row" spacing={1}>
            <Button size="small" type="submit" variant="contained" aria-busy={busy} disabled={!enabled || !state.canRun || busy}>Run question</Button>
            {!state.catalog && state.canRun && !busy && <Button size="small" variant="outlined" onClick={() => void questions.actions.catalog()}>Retry</Button>}
          </Stack>
          <Typography
            variant="body2"
            role={feedbackError ? 'alert' : 'status'}
            aria-live={feedbackError ? 'assertive' : 'polite'}
            color={feedbackError ? 'error.main' : 'text.secondary'}
            tabIndex={feedback ? 0 : undefined}
            data-question-status="feedback"
            sx={feedback ? { lineHeight: 1.5 } : { display: 'none' }}
          >
            {startup ? <StartupText message={startup} /> : state.message ? <span data-journey-state="questions.unavailable">{feedback}</span> : feedback}
          </Typography>
        </Stack>
        <Typography variant="caption" color="text.secondary">
          {activity
            ? 'Compares participant messages in two seven-day periods. The first week needs at least five messages across two UTC dates. A conversation appears when the second week has at least three fewer messages and the count falls by half or more.'
            : 'This checks saved messages only. A message without a later reply does not necessarily need one. Some messages do not include enough information to determine reply status.'}
        </Typography>
        {!startup && state.status === 'running' && (
          <Box
            role="status"
            aria-live="polite"
            sx={{
              bgcolor: 'surface.subtle',
              border: '1px solid',
              borderColor: 'divider',
              borderRadius: 1.5,
              px: 2,
              py: 1.75,
            }}
          >
            <LoadingCaption>Checking saved conversations…</LoadingCaption>
          </Box>
        )}
        {result && <Stack spacing={1.5} data-journey-state="questions.results" aria-live="polite">
          <Typography variant="caption" color="text.secondary">Checked {new Date(result.checked_at).toLocaleString()}. {activityResult ? 'Activity compared' : 'Follow-up checked'} through {new Date(result.question.cutoff).toLocaleString()}.</Typography>
          {result.question.selection_clipped_by_retention && <Alert severity="info">Only messages within the available 90-day analysis history were checked.</Alert>}
          {result.page.coverage.history !== 'complete' && <Alert severity="info">The saved history may be incomplete. These results describe only the messages checked.</Alert>}
          {undetermined > 0 && <Alert severity="warning" data-journey-state="questions.undetermined">
            {activityResult ? 'Activity' : result.question.plan.question === 'pricing_discussions.v1' ? 'Pricing status' : 'Reply status'} could not be determined for {undetermined} {undetermined === 1 ? 'conversation.' : 'conversations.'} Only confirmed matches are counted.
          </Alert>}
          {result.page.rows.length === 0 && <Typography variant="body2" color="text.secondary">
            {activityResult && result.page.coverage.history !== 'complete' && result.page.evaluated_conversation_count === 0
              ? 'There is too little saved history to compare these weeks.'
              : undetermined > 0 ? 'No confirmed matches. Some conversations could not be assessed.' : 'No matches in the messages checked.'}
          </Typography>}
          {result.page.truncated && <Alert severity="warning">Only part of the data was checked. This is not a complete result.</Alert>}
          {result.page.rows.length > 0 && <>
            <Typography variant="subtitle2">{result.page.total_matching_conversations ?? result.page.rows.length} {result.page.total_matching_conversations == null ? 'matches on this page' : 'matching conversations'}</Typography>
            <TableContainer><Table size="small" aria-label="Conversation question results">
              <TableHead><TableRow><TableCell>Conversation</TableCell>{activityResult
                ? <><TableCell align="right">Earlier week</TableCell><TableCell align="right">Recent week</TableCell></>
                : <TableCell>Matching message</TableCell>}<TableCell>Source</TableCell></TableRow></TableHead>
              <TableBody>{result.page.rows.map((row, index) => <TableRow key={row.conversation_ref}>
                <TableCell>Conversation {index + 1}
                  {row.reason !== 'participant_activity_decline' && (
                    <Typography variant="caption" color="text.secondary" component="p">{row.reason === 'pricing_discussion' ? 'Pricing discussion' : 'No later reply in saved messages'}</Typography>
                  )}
                </TableCell>
                {row.reason === 'participant_activity_decline'
                  ? <><TableCell align="right">{row.earlier_messages}</TableCell><TableCell align="right">{row.recent_messages}</TableCell></>
                  : <TableCell>{new Date(row.latest_evidence_at).toLocaleString()}</TableCell>}
                <TableCell>{row.evidence.map((reference, n) => <Button key={reference.message_ref} size="small" variant="outlined"
                  aria-label={activityResult ? undefined : `View source ${n + 1} for conversation ${index + 1}`} onClick={() => void questions.actions.openSource(reference)}>
                  {activityResult
                    ? Date.parse(reference.sent_at) < Date.parse(result.question.cutoff) - activityWeekMs ? 'Earlier week message' : 'Recent week message'
                    : row.evidence.length > 1 ? `Message ${n + 1}` : 'View message'}
                </Button>)}{row.evidence_truncated && <Typography variant="caption" color="text.secondary">Some matching messages are not shown.</Typography>}</TableCell>
              </TableRow>)}</TableBody>
            </Table></TableContainer>
          </>}
          <Stack direction="row" spacing={1} sx={{ alignItems: 'center' }}>
            <Button size="small" variant="outlined" disabled={state.pageNumber <= 1} onClick={() => void questions.actions.previous()}>Previous page</Button>
            <Typography variant="body2" color="text.secondary">Page {state.pageNumber}</Typography>
            <Button size="small" variant="outlined" disabled={!result.next_cursor || state.pageNumber >= 50} onClick={() => void questions.actions.next()}>Next page</Button>
          </Stack>
        </Stack>}
      </Stack>
      <QuestionSourceDialog state={state} actions={questions.actions} />
    </Panel>
  );
}
