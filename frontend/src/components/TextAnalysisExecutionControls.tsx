import AutoModeOutlined from '@mui/icons-material/AutoModeOutlined';
import { Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, MenuItem, Stack, TextField, Typography } from '@mui/material';
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { useStore } from 'zustand';

import { Panel, ReservedText, SectionHeader, SessionHold, useReportedStatus, type SectionStatus } from './ui';
import { useStartupMessage } from '../hooks/useStartupMessage';
import { StatusLine } from './ui/ReservedRegion';
import { StartupStatus } from './ui/StartupStatus';
import type { EnrollmentCommand } from '../analytics/textAnalysisContract';
import { nlpDependenciesApi, type NlpDependenciesApi, type NlpDependencyProfile } from '../services/nlpDependenciesApi';
import type { TextAnalysisClient } from '../services/textAnalysisClient';
import { createTextAnalysisExecutionStore, textAnalysisScopeKey, textAnalysisScopeReady } from '../store/textAnalysisExecutionStore';
import { bridgeTransportStore, type BridgeTransportStore } from '../store/transportStore';
import { useUserRole, useUserStore } from '../store/userStore';

export interface TextAnalysisControlProps {
  creatorAccountId: string | null;
  client?: TextAnalysisClient;
  dependenciesApi?: NlpDependenciesApi;
  transport?: Pick<BridgeTransportStore, 'getState' | 'subscribe'>;
  onStatus?: (status: SectionStatus | null) => void;
  preferredProfile?: string;
  modelPrepared?: boolean;
  /** Called when a later verified view in this session shows another enrollment or state. */
  onEnrollmentChange?: () => void;
}
const pauseCopy = {
  files: 'To continue, the report needs the files it started with.',
  earlier: 'Earlier changes still need checking. Select Check next.',
  blocked: 'Resume processing is unavailable right now.',
  resume: 'Processing is paused. Select Resume processing to continue.',
};
const reportCopy = {
  enabled: 'Keeps your report up to date as new messages arrive.',
  download: 'To start, finish the download card above.',
  setup: 'Keep your report up to date by analyzing new messages on this computer.',
};
const accountSummary = 'Analyze this account’s new messages automatically.';
const reviewLabels = ['Review enablement', 'Review profile replacement'] as const;
const PROCESSING_STATUS_LABELS = ['Needs attention', 'Checking…', 'Not enrolled', 'Enabled', 'Paused', 'Retired'] as const;
export const approvedTextAnalysisProfile =(profile: NlpDependencyProfile) => profile.catalogued && !profile.withdrawn
  && profile.languages?.includes('en') && profile.tasks !== null && profile.tasks.length > 0
  && profile.tasks.every((task) => ['message_topics', 'concept_mentions'].includes(task));

export function TextAnalysisExecutionControls(props: TextAnalysisControlProps) {
  const transport = props.transport ?? bridgeTransportStore;
  const context = useSyncExternalStore(transport.subscribe, transport.getState, transport.getState);
  const role = useUserRole();
  const binding = textAnalysisScopeKey(context, role, props.creatorAccountId);
  // A reconnect starts a new session for the same account. The panel keeps its height until that session has
  // read its state.
  const identity = JSON.stringify([props.creatorAccountId, context.creatorAccountId, role]);
  const [settledScope, setSettledScope] = useState<string | null>(null);
  const settle = useCallback(() => setSettledScope(binding), [binding]);
  return <SessionHold scope={binding} identity={identity} settled={settledScope === binding}>
    <ExecutionSession key={binding} {...props} transport={transport} onSettled={settle} />
  </SessionHold>;
}
function ExecutionSession({ creatorAccountId, client, dependenciesApi = nlpDependenciesApi, transport = bridgeTransportStore, onStatus, onSettled, preferredProfile, modelPrepared,
  onEnrollmentChange }: TextAnalysisControlProps & { onSettled?: () => void }) {
  const store = useMemo(() => createTextAnalysisExecutionStore(client), [client]);
  const state = useStore(store);
  const analytics = useStartupMessage('analytics');
  const startup = preferredProfile ? null : analytics;
  const settled = Boolean(startup) || (!state.busy && (state.view !== null || state.status === 'error'));
  useEffect(() => { if (settled) onSettled?.(); }, [settled, onSettled]);
  const [profiles, setProfiles] = useState<NlpDependencyProfile[]>([]);
  const [profile, setProfile] = useState('');
  const [review, setReview] = useState<EnrollmentCommand | null>(null);
  useEffect(() => {
    const sync = () => store.actions.setContext(transport.getState(), useUserStore.getState().role, creatorAccountId);
    const unsubscribe = transport.subscribe(sync), unsubscribeRole = useUserStore.subscribe(sync); sync();
    return () => { unsubscribe(); unsubscribeRole(); store.actions.dispose(); };
  }, [creatorAccountId, store, transport]);
  useEffect(() => {
    const controller = new AbortController();
    const binding = textAnalysisScopeKey(transport.getState(), useUserStore.getState().role, creatorAccountId);
    const active = () => !controller.signal.aborted && binding === textAnalysisScopeKey(transport.getState(), useUserStore.getState().role, creatorAccountId)
      && textAnalysisScopeReady(transport.getState(), useUserStore.getState().role, creatorAccountId);
    if (active()) void dependenciesApi.get(controller.signal).then((value) => {
      if (active()) setProfiles(value.configured ? value.profiles.filter(approvedTextAnalysisProfile) : []);
    }).catch(() => { if (active()) setProfiles([]); });
    return () => controller.abort();
  }, [creatorAccountId, dependenciesApi, transport, modelPrepared]);
  const current = state.view?.current;
  const enrollment = current ? JSON.stringify([current.enrollment_id, current.state]) : null;
  const seen = useRef(enrollment);
  useEffect(() => {
    if (enrollment === null) return;
    if (seen.current !== null && seen.current !== enrollment) onEnrollmentChange?.();
    seen.current = enrollment;
  }, [enrollment, onEnrollmentChange]);
  const selected = profiles.find((entry) => entry.profile_sha256 === (preferredProfile ?? profile)
    && (!preferredProfile || entry.installed && entry.prepared && entry.tasks?.length === 1 && entry.tasks[0] === 'concept_mentions'));
  const blocked = state.busy || !current || Boolean(state.message) || state.nextAfter !== null || state.recoveryOverflow || state.recoveryConflict
    || state.observations.some((item) => item.state !== 'resolved');
  const feedback = [
    state.busy ? 'Checking account processing…' : null,
    state.message,
    state.recoveryOverflow ? 'Retained request recovery reached its limit. New processing changes are unavailable.' : null,
    state.recoveryConflict ? 'The original request meaning could not be verified. New processing changes are unavailable.' : null,
  ].filter(Boolean).join(' ');
  const headerStatus: SectionStatus<(typeof PROCESSING_STATUS_LABELS)[number]> | null = startup ? null : state.status === 'error' || state.recoveryOverflow || state.recoveryConflict
    ? { label: 'Needs attention', tone: 'warning' }
    : state.busy
      ? { label: 'Checking…', tone: 'default' }
      : !current
        ? null
        : current.enrollment_id === null
          ? { label: 'Not enrolled', tone: 'default' }
          : current.state === 'enabled'
            ? { label: 'Enabled', tone: 'success' }
            : current.state === 'paused'
              ? { label: current.capsule_available && !blocked ? 'Paused' : 'Needs attention', tone: 'default' }
              : { label: 'Retired', tone: 'default' };
  useReportedStatus(onStatus, headerStatus);
  function open(action: EnrollmentCommand['action']) { setReview(store.actions.buildCommand(action, selected?.profile_sha256)); }
  const summary = current?.state === 'paused'
    ? !current.capsule_available ? pauseCopy.files : state.nextAfter ? pauseCopy.earlier : blocked ? pauseCopy.blocked : pauseCopy.resume
    : !preferredProfile ? accountSummary
      : current?.state === 'enabled' ? reportCopy.enabled
        : current?.enrollment_id === null && !selected && !modelPrepared ? reportCopy.download : reportCopy.setup;
  const summaries = [...Object.values(pauseCopy), ...preferredProfile ? Object.values(reportCopy) : [accountSummary]];
  return <Panel component="section" aria-label="Account text processing">
    <SectionHeader
      icon={<AutoModeOutlined />}
      title={preferredProfile ? 'Full report processing' : 'Account text processing'}
      summary={<ReservedText reserve={summaries} text={summary} />}
      status={headerStatus}
      statusLabels={PROCESSING_STATUS_LABELS}
    />
    <Stack spacing={1.75} data-journey-state="textanalysis.processing_controls">
      <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
        <Button size="small" variant="outlined" disabled={state.busy} onClick={() => void store.actions.refresh()}>Check processing status</Button>
      </Stack>
        {startup ? <StartupStatus message={startup} /> : <StatusLine id="processing-feedback" text={feedback || null}
          summary={state.status === 'error' || state.recoveryOverflow || state.recoveryConflict ? 'Needs attention' : state.busy ? 'Checking…' : 'Status'} detailsOnly quietSummary
          tone={state.status === 'error' || state.recoveryOverflow || state.recoveryConflict ? 'error' : 'secondary'} />}
      {current && <>
        <Box
          sx={{
            bgcolor: 'surface.subtle',
            border: '1px solid',
            borderColor: 'divider',
            borderRadius: 1.5,
            display: 'grid',
            gap: 1.5,
            gridTemplateColumns: { xs: 'minmax(0, 1fr)', sm: 'repeat(2, minmax(0, 1fr))' },
            p: 2,
          }}
        >
          <Box>
            <Typography variant="caption" sx={{ color: 'text.secondary', display: 'block' }}>Retained profile</Typography>
            <Typography variant="body2" sx={{ fontWeight: 500 }}>
              {state.view?.profile ? `${state.view.profile.profile_id} · ${state.view.profile.revision}` : 'Unavailable'}
            </Typography>
          </Box>
          {state.view?.profile && <Box>
            <Typography variant="caption" sx={{ color: 'text.secondary', display: 'block' }}>Supported language & tasks</Typography>
            <Typography variant="body2">
              {`English · ${state.view.profile.tasks.map((task) => task.task === 'message_topics' ? 'Topics' : 'Exact mentions').join(', ')}`}
            </Typography>
          </Box>}
        </Box>
        {!preferredProfile && <TextField
          select
          size="small"
          label="Profile"
          value={profile}
          sx={{ maxWidth: 360 }}
          onChange={(event) => { setProfile(event.target.value); setReview(null); }}
        >
          <MenuItem value="">Choose a profile</MenuItem>
          {profiles.map((entry) => <MenuItem key={entry.profile_sha256} value={entry.profile_sha256}>{entry.profile_id} · {entry.revision}</MenuItem>)}
        </TextField>}
        {!preferredProfile && profiles.length === 0 && (
          <Typography variant="body2" sx={{ color: 'text.secondary' }}>
            No approved profiles are available.
          </Typography>
        )}
        <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
          <Button size="small" variant="outlined" disabled={blocked || !selected} onClick={() => open(current.enrollment_id === null ? 'enable' : 'replace')}>
            <ReservedText reserve={reviewLabels} text={current.enrollment_id === null ? reviewLabels[0] : reviewLabels[1]} />
          </Button>
          <Button size="small" variant="outlined" disabled={blocked || !current.enrollment_id || current.state !== 'enabled'} onClick={() => open('pause')}>Pause processing</Button>
          <Button size="small" variant="outlined" disabled={blocked || current.state !== 'paused' || !current.capsule_available} onClick={() => open('resume')}>Resume processing</Button>
          <Button size="small" color="error" disabled={blocked || !current.enrollment_id || current.state === 'retired'} onClick={() => open('retire')}>Retire processing</Button>
        </Stack>
      </>}
      {state.observations.map((item, index) => (
        <Stack
          key={`${item.locator.kind}:${item.locator.key}`}
          spacing={1}
          data-journey-state="textanalysis.processing_recovery"
          sx={{
            bgcolor: 'surface.subtle',
            border: '1px solid',
            borderColor: 'divider',
            borderRadius: 1.5,
            p: 2,
          }}
        >
          <Typography variant="body2">Earlier change {index + 1} · {item.state === 'resolved' ? 'checked' : item.state === 'absent' ? 'no result' : 'needs checking'}</Typography>
          <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
            <Button size="small" variant="outlined" disabled={state.busy} onClick={() => void store.actions.recover(item.locator)}>Check original command</Button>
            {item.state !== 'resolved' && item.intent && <Button size="small" variant="outlined" disabled={state.busy} onClick={() => void store.actions.retry(item)}>Retry exact command</Button>}
          </Stack>
        </Stack>
      ))}
      {state.nextAfter && (
        <Button size="small" variant="outlined" sx={{ alignSelf: 'flex-start' }} disabled={state.busy} onClick={() => void store.actions.refresh(state.nextAfter!)}>
          Check next
        </Button>
      )}
    </Stack>
    <Dialog open={review !== null} onClose={() => setReview(null)} aria-labelledby="processing-command-title">
      <DialogTitle id="processing-command-title">Review processing change</DialogTitle>
      <DialogContent data-journey-state="textanalysis.processing_review">{review && <Stack spacing={1}>
        <Typography variant="body2">{({ enable: 'Enable processing', replace: 'Replace the processing profile', pause: 'Pause processing', resume: 'Resume processing', retire: 'Retire processing' })[review.action]}.</Typography>
        {review.expected_profile_sha256 && <Typography variant="body2">Approved profile: {profiles.find((entry) => entry.profile_sha256 === review.expected_profile_sha256)?.profile_id} · {profiles.find((entry) => entry.profile_sha256 === review.expected_profile_sha256)?.revision}.</Typography>}
        {review.action === 'retire' && <Typography variant="caption" sx={{ color: 'text.secondary' }}>Processing stops for this account. Saved results stay.</Typography>}
      </Stack>}</DialogContent>
      <DialogActions><Button size="small" onClick={() => setReview(null)}>Back</Button><Button size="small" variant="contained" disabled={state.busy || !review} onClick={() => {
        if (review) { const command = review; setReview(null); void store.actions.submit(command); }
      }}>Confirm processing change</Button></DialogActions>
    </Dialog>
  </Panel>;
}
