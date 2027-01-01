import AutoModeOutlined from '@mui/icons-material/AutoModeOutlined';
import { Button, Dialog, DialogActions, DialogContent, DialogTitle, MenuItem, Stack, TextField, Typography } from '@mui/material';
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { useStore } from 'zustand';

import { Panel, ReservedText, SectionHeader, useReportedStatus, type SectionStatus } from './ui';
import { asFailure } from '../services/startupCopy';
import { Missing } from './ui/Missing';
import { ReadShape } from './ui/ReadShape';
import { useStartupMessage } from '../hooks/useStartupMessage';
import { StartupStatus } from './ui/StartupStatus';
import type { EnrollmentCommand } from '../analytics/textAnalysisContract';
import { watchModel } from '../hooks/watchModel';
import type { BridgeSessionPayload } from '../protocol';
import { StatusLine } from './ui/ReservedRegion';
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
  earlier: 'Earlier changes are still pending.',
  blocked: 'Resume processing is unavailable right now.',
  resume: 'Processing is paused. Select Resume processing to continue.',
};
const reportCopy = {
  enabled: 'Keeps your report up to date as new messages arrive.',
  download: 'To start, finish the download card above.',
  setup: 'Keep your report up to date as new messages arrive.',
};
const accountSummary = 'Analyze this account’s new messages automatically.';
const analysisName = (profile: NlpDependencyProfile) => profile.tasks?.map(task =>
  task === 'message_topics' ? 'Topics' : 'Exact mentions').join(' and ');
const PROCESSING_STATUS_LABELS = ['Waiting', 'Needs attention', 'Checking…', 'Off', 'Enabled', 'Paused'] as const;
export const approvedTextAnalysisProfile =(profile: NlpDependencyProfile) => profile.catalogued && !profile.withdrawn
  && profile.languages?.includes('en') && profile.tasks !== null && profile.tasks.length > 0
  && profile.tasks.every((task) => ['message_topics', 'concept_mentions'].includes(task));

export function TextAnalysisExecutionControls(props: TextAnalysisControlProps) {
  const transport = props.transport ?? bridgeTransportStore;
  const context = useSyncExternalStore(transport.subscribe, transport.getState, transport.getState);
  const role = useUserRole();
  return <ExecutionSession key={textAnalysisScopeKey(context, role, props.creatorAccountId)} {...props} transport={transport}
    session={context.session} ready={textAnalysisScopeReady(context, role, props.creatorAccountId)} />;
}
function ExecutionSession({ creatorAccountId, client, dependenciesApi = nlpDependenciesApi, transport = bridgeTransportStore, onStatus, preferredProfile, modelPrepared,
  onEnrollmentChange, session, ready }: TextAnalysisControlProps & { session: BridgeSessionPayload | null; ready: boolean }) {
  const store = useMemo(() => createTextAnalysisExecutionStore(client), [client]);
  const state = useStore(store);
  const analytics = useStartupMessage('analytics');
  const startup = preferredProfile ? null : analytics;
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
    if (active() && creatorAccountId && dependenciesApi === nlpDependenciesApi) {
      return watchModel(creatorAccountId, value => {
        if (active()) setProfiles(value.configured ? value.profiles.filter(approvedTextAnalysisProfile) : []);
      }, () => setProfiles([]));
    }
    if (active()) void dependenciesApi.get(controller.signal).then((value) => {
      if (active()) setProfiles(value.configured ? value.profiles.filter(approvedTextAnalysisProfile) : []);
    }).catch(() => { if (active()) setProfiles([]); });
    return () => controller.abort();
  }, [creatorAccountId, dependenciesApi, transport, modelPrepared, session]);
  const current = state.view?.current;
  const enrollment = current ? JSON.stringify([current.enrollment_id, current.state]) : null;
  const seen = useRef(enrollment);
  useEffect(() => {
    if (enrollment === null) return;
    if (seen.current !== null && seen.current !== enrollment) onEnrollmentChange?.();
    seen.current = enrollment;
  }, [enrollment, onEnrollmentChange]);
  const selection = preferredProfile ?? (profiles.length === 1 ? profiles[0].profile_sha256 : profile);
  const selected = profiles.find((entry) => entry.profile_sha256 === selection
    && (!preferredProfile || entry.installed && entry.prepared && entry.tasks?.length === 1 && entry.tasks[0] === 'concept_mentions'));
  const blocked = state.busy || !current || Boolean(state.message) || state.nextAfter !== null || state.recoveryOverflow || state.recoveryConflict
    || state.observations.some((item) => item.state !== 'resolved');
  const feedback = [
    state.busy && !startup ? 'Checking account processing…' : null,
    state.message,
    state.recoveryOverflow ? 'Too many changes are waiting. Analysis can’t change yet.' : null,
    state.recoveryConflict ? 'An earlier change doesn’t match. Analysis can’t change yet.' : null,
  ].filter(Boolean).join(' ');
  const failure = asFailure(startup) ?? state.readFailure;
  const headerStatus: SectionStatus<(typeof PROCESSING_STATUS_LABELS)[number]> | null = startup || failure && !state.recoveryConflict && !state.recoveryOverflow ? null : state.status === 'error' || state.recoveryOverflow || state.recoveryConflict
    ? { label: 'Needs attention', tone: 'warning' }
    : state.busy
      ? { label: 'Checking…', tone: 'default' }
      : !current
        ? null
        : current.enrollment_id === null
          ? { label: 'Off', tone: 'default' }
          : current.state === 'enabled'
            ? { label: 'Enabled', tone: 'success' }
            : current.state === 'paused'
              ? { label: current.capsule_available && !blocked ? 'Paused' : 'Needs attention', tone: 'default' }
              : { label: 'Off', tone: 'default' };
  useReportedStatus(onStatus, headerStatus);
  const pending = state.observations.find(item => item.state !== 'resolved');
  useEffect(() => {
    if (state.nextAfter && !state.busy && !state.message) void store.actions.refresh(state.nextAfter);
  }, [store, state.nextAfter, state.busy, state.message]);
  function open(action: EnrollmentCommand['action'], choice = selected) {
    setReview(store.actions.buildCommand(action, choice?.profile_sha256));
  }
  const enrolled = Boolean(current?.enrollment_id);
  const choices = preferredProfile ? profiles.filter(item => item === selected) : profiles;
  const name = (item: NlpDependencyProfile) => {
    const matches = choices.filter(entry => analysisName(entry) === analysisName(item));
    return analysisName(item) + (matches.length > 1 ? ' ' + (matches.indexOf(item) + 1) : '');
  };
  const options = enrolled && !blocked ? [
    ...choices.filter(item => item.profile_sha256 !== state.view?.profile?.profile_sha256)
      .map(item => ({ label: 'Switch to ' + name(item), disabled: !ready, onSelect: () => open('replace', item) })),
    { label: 'Turn off analysis', destructive: true, disabled: !ready, onSelect: () => open('retire') },
  ] : [];
  const reviewPending = pending && (pending.state === 'absent' || pending.state === 'unretained')
    && pending.intent?.kind === 'enrollment_command' && !state.recoveryConflict && !state.recoveryOverflow && current;
  const summary = reviewPending ? 'Your last change still needs your approval.'
    : current?.state === 'paused'
      ? !current.capsule_available ? pauseCopy.files : state.nextAfter ? pauseCopy.earlier : blocked ? pauseCopy.blocked : pauseCopy.resume
      : current?.state === 'enabled' ? preferredProfile ? reportCopy.enabled : 'New messages are analyzed automatically.'
        : !preferredProfile ? accountSummary
          : reportCopy.setup;
  const summaries = [...Object.values(pauseCopy), ...Object.values(reportCopy), accountSummary];
  return <Panel component="section" aria-label="Account text processing">
    <SectionHeader
      failure={failure} icon={<AutoModeOutlined />}
      title={preferredProfile ? 'Full report processing' : 'Account text processing'}
      summary={<ReservedText reserve={summaries} text={summary} />}
      status={headerStatus ?? (failure || startup ? null : { label: 'Waiting', tone: 'default' })}
      menu={options} reserveMenu
      statusLabels={PROCESSING_STATUS_LABELS}
    />
    <Stack spacing={1.75} data-journey-state="textanalysis.processing_controls">
      {failure && <Missing failure={failure}><ReadShape kind="text" width="65%" /></Missing>}
      {startup ? typeof startup === 'string' && <StartupStatus message={startup} /> : <StatusLine id="processing-feedback" size={{ xs: 20, sm: 20 }} text={feedback || null}
        summary={state.status === 'error' || state.recoveryOverflow || state.recoveryConflict ? 'Needs attention' : state.busy ? 'Checking…' : 'Status'} detailsOnly quietSummary
        tone={state.status === 'error' || state.recoveryOverflow || state.recoveryConflict ? 'error' : 'secondary'} />}
      <Stack direction="row" spacing={1} useFlexGap sx={{ alignItems: 'center', flexWrap: 'wrap', minHeight: '2.5rem' }}>
        {pending ? <Typography component="span" variant="body2" data-journey-state="textanalysis.processing_recovery">
          {reviewPending ? <Button size="small" variant="outlined" disabled={state.busy || !ready} onClick={() => {
              if (pending.intent?.kind === 'enrollment_command') setReview(pending.intent.body);
            }}>Review change</Button> : 'Waiting for your last change.'}
        </Typography> : !current ? !failure && <Typography variant="body2">Waiting for account details.</Typography> : (enrolled
          ? current.state === 'paused'
            ? <Button size="small" variant="outlined" disabled={blocked || !ready || !current.capsule_available} onClick={() => open('resume')}>Resume processing</Button>
            : <Button size="small" variant="outlined" disabled={blocked || !ready} onClick={() => open('pause')}>Pause processing</Button>
          : <>
            {!preferredProfile && profiles.length > 1 && <TextField select size="small" label="Analysis" value={selected?.profile_sha256 ?? ''}
              onChange={event => { setProfile(event.target.value); setReview(null); }} sx={{ minWidth: 150 }}>
              {profiles.map(item => <MenuItem key={item.profile_sha256} value={item.profile_sha256}>{name(item)}</MenuItem>)}
            </TextField>}
            {choices.length > 0
              ? <Button size="small" variant="outlined" disabled={blocked || !ready || !selected} onClick={() => open('enable')}>Turn on analysis</Button>
              : <Typography variant="body2">{preferredProfile ? modelPrepared ? 'Waiting for setup details…' : reportCopy.download : 'Analysis needs a download first.'}</Typography>}
          </>)}
      </Stack>
    </Stack>
    <Dialog open={review !== null} onClose={() => setReview(null)} aria-labelledby="processing-command-title">
      <DialogTitle id="processing-command-title">Review processing change</DialogTitle>
      <DialogContent data-journey-state="textanalysis.processing_review">{review && <Stack spacing={1}>
        <Typography variant="body2">{({ enable: 'Turn on analysis', replace: 'Change analysis', pause: 'Pause processing', resume: 'Resume processing', retire: 'Turn off analysis' })[review.action]}.</Typography>
        {choices.filter(item => item.profile_sha256 === review.expected_profile_sha256).map(item =>
          <Typography key={item.profile_sha256} variant="body2">{name(item)}</Typography>)}
        {review.action === 'retire' && <Typography variant="caption" sx={{ color: 'text.secondary' }}>Processing stops for this account. Saved results stay.</Typography>}
      </Stack>}</DialogContent>
      <DialogActions><Button size="small" onClick={() => setReview(null)}>Back</Button><Button size="small" variant="contained" disabled={state.busy || !ready || !review} onClick={() => {
        if (review) { const command = review; setReview(null); if (pending?.locator.key === command.command_key) void store.actions.retry(pending);
          else void store.actions.submit(command); }
      }}>Confirm processing change</Button></DialogActions>
    </Dialog>
  </Panel>;
}
