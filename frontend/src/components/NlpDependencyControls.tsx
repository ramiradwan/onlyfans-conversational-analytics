import ManageSearchOutlined from '@mui/icons-material/ManageSearchOutlined';
import { Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, Divider, Stack, Typography } from '@mui/material';
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';

import { EngineDependencyControls } from './EngineDependencyControls';
import { TextAnalysisExecutionControls } from './TextAnalysisExecutionControls';
import { TextAnalysisReissueControls } from './TextAnalysisReissueControls';
import { Panel, SectionHeader, SessionHold, useReportedStatus, useRevealHold, type SectionMenuItem, type SectionStatus } from './ui';
import { formatFileSize } from '../analytics/formatAnalytics';
import { StatusLine } from './ui/ReservedRegion';
import type { EngineAcquisitionApi } from '../api/engineAcquisition';
import { usePermissions } from '../hooks/usePermissions';
import { watchModel } from '../hooks/watchModel';
import {
  nlpDependenciesApi, NlpDependenciesHttpError, parseNlpDependencyPlan, pendingAcquisition, reportModelProgress, type ReportModelProgress,
  type NlpDependenciesApi, type NlpDependencyCommand,
  type NlpDependencyPlan, type NlpDependencyProfile, type NlpDependencyStatus,
} from '../services/nlpDependenciesApi';
import type { TextAnalysisClient } from '../services/textAnalysisClient';
import type { TextAnalysisReissueApi } from '../services/textAnalysisReissueApi';
import { bridgeTransportStore } from '../store/transportStore';

interface Props { api?: NlpDependenciesApi & { watch?: typeof watchModel }; engineApi?: EngineAcquisitionApi; client?: TextAnalysisClient; reissueApi?: TextAnalysisReissueApi; creatorAccountId: string | null }
const DEPENDENCY_STATUS_LABELS = ['Checking…', 'Needs attention', 'Unavailable', 'Ready', 'Downloaded', 'Not installed', 'Downloading', 'Paused'] as const;
const number = new Intl.NumberFormat();
const taskNames: Record<string, string> = { message_topics: 'Message topics', concept_mentions: 'Exact mentions' };
function hasProfileMetadata(profile: NlpDependencyProfile) {
  const resources = profile.resources;
  return profile.catalogued && !profile.withdrawn && profile.languages !== null && profile.languages.length > 0
    && new Set(profile.languages).size === profile.languages.length
    && profile.languages.every((language) => /^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$/.test(language))
    && profile.tasks !== null && profile.tasks.length >= 1 && profile.tasks.length <= 2
    && new Set(profile.tasks).size === profile.tasks.length
    && profile.tasks.every((task) => Object.hasOwn(taskNames, task))
    && resources !== null
    && ['download_bytes', 'installed_bytes', 'transition_peak_memory_bytes', 'inference_threads'].every((key) => Number.isSafeInteger(resources[key]) && Number(resources[key]) > 0)
    && ['rollback_bytes', 'temporary_bytes'].every((key) => Number.isSafeInteger(resources[key]) && Number(resources[key]) >= 0);
}
function matchesPlan(profile: NlpDependencyProfile, plan: NlpDependencyPlan) {
  const resources = profile.resources;
  return profile.catalogued && !profile.withdrawn && hasProfileMetadata(profile) && resources !== null
    && profile.profile_sha256 === plan.profile_sha256
    && resources.download_bytes === plan.declared_full_artifact_download_bytes
    && resources.installed_bytes === plan.installed_bytes && resources.rollback_bytes === plan.rollback_bytes
    && resources.transition_peak_memory_bytes === plan.transition_peak_memory_bytes
    && resources.inference_threads === plan.inference_threads
    && plan.profile_metadata_bytes > 0 && plan.data_download_bytes > 0
    && plan.incremental_data_download_bytes <= plan.data_download_bytes
    && plan.data_download_bytes <= plan.declared_full_artifact_download_bytes
    && plan.acquisition_temporary_bytes <= Number(resources.temporary_bytes)
    && (plan.required_free_space_bytes === undefined || plan.required_free_space_bytes >= plan.acquisition_temporary_bytes)
    && (plan.incremental_data_download_bytes !== 0 || plan.acquisition_temporary_bytes === 0);
}
function downloadName(profile: NlpDependencyProfile) {
  return hasProfileMetadata(profile) ? profile.tasks!.map(task => taskNames[task]).join(' and ') : 'Text analysis';
}
const languages = new Intl.DisplayNames(['en'], { type: 'language' });
type TextAnalysisPart = 'reissue' | 'engine' | 'dependencies' | 'processing';
const TEXT_ANALYSIS_PARTS: readonly TextAnalysisPart[] = ['reissue', 'engine', 'dependencies', 'processing'];

/** Account-bound presentation. Changing accounts discards the prior account's view immediately. */
export function NlpDependencyControls({ api = nlpDependenciesApi, engineApi, client, reissueApi, creatorAccountId, onAttentionChange, onAvailabilityChange }: Props & {
  /** Reports whether any text analysis section needs attention, for the Settings index. */
  onAttentionChange?: (attention: boolean) => void;
  /** Reports whether this installation offers text analysis. Every part loads either way. */
  onAvailabilityChange?: (available: boolean) => void;
}) {
  const { isCreator } = usePermissions();
  const transport = useSyncExternalStore(bridgeTransportStore.subscribe, bridgeTransportStore.getState, bridgeTransportStore.getState);
  const [apiBinding, setApiBinding] = useState({ api, revision: 0 });
  if (apiBinding.api !== api) setApiBinding({ api, revision: apiBinding.revision + 1 });
  const [attention, setAttention] = useState<ReadonlySet<TextAnalysisPart>>(() => new Set());
  const reporters = useMemo(() => Object.fromEntries(TEXT_ANALYSIS_PARTS.map((part) => [part, (status: SectionStatus | null) => {
    setAttention((current) => {
      const needs = status?.label === 'Needs attention';
      if (needs === current.has(part)) return current;
      const next = new Set(current);
      if (needs) next.add(part); else next.delete(part);
      return next;
    });
  }])) as Record<TextAnalysisPart, (status: SectionStatus | null) => void>, []);
  const [available, setAvailable] = useState(false);
  useEffect(() => { onAttentionChange?.(available && attention.size > 0); }, [attention, available, onAttentionChange]);
  useEffect(() => () => onAttentionChange?.(false), [onAttentionChange]);
  useEffect(() => { onAvailabilityChange?.(available); }, [available, onAvailabilityChange]);
  useEffect(() => () => onAvailabilityChange?.(false), [onAvailabilityChange]);
  const account = isCreator ? creatorAccountId : null;
  const binding = `${creatorAccountId}:${isCreator}:${transport.session?.connection_id ?? ''}:${transport.session?.bridge_session_id ?? ''}`;
  const dependencyKey = `${binding}:${apiBinding.revision}`;
  const [recoveryMenu, setRecoveryMenu] = useState<readonly SectionMenuItem[] | null>(null);

  // A reconnect starts a new dependency session, which reads its status again. Until that read settles the
  // panel keeps its last settled height, so the parts below it never move.
  const [settledDependencies, setSettledDependencies] = useState<string | null>(null);
  const settle = useCallback(() => setSettledDependencies(dependencyKey), [dependencyKey]);

  // The view decides visibility. Recovery comes last and shows only while one is under way. It starts from the
  // text analysis menu, because only someone moving from another computer needs it.
  return <Stack spacing={0}>
    <Stack spacing={0} divider={<Divider />}>
      <EngineDependencyControls key={`engine:${binding}`} account={account} api={engineApi} onStatus={reporters.engine} />
      <SessionHold scope={dependencyKey} identity={`${creatorAccountId}:${isCreator}`} settled={settledDependencies === dependencyKey}>
        <ModelDownloadControls key={dependencyKey} api={api} account={account} onStatus={reporters.dependencies}
          onAvailability={setAvailable} onSettled={settle} menu={recoveryMenu} />
      </SessionHold>
      <TextAnalysisExecutionControls creatorAccountId={account} client={client} dependenciesApi={api} onStatus={reporters.processing} />
    </Stack>
    <TextAnalysisReissueControls creatorAccountId={account} api={reissueApi} onStatus={reporters.reissue} onMenu={setRecoveryMenu} />
  </Stack>;
}

export function ModelDownloadControls({ api = nlpDependenciesApi, account, onStatus, onAvailability, onSettled, menu,
  preferredProfile, onReadinessChange, onReportProgress }: {
  api?: NlpDependenciesApi & { watch?: typeof watchModel }; account: string | null; onStatus?: (status: SectionStatus | null) => void;
  preferredProfile?: string; onReadinessChange?: (prepared: boolean) => void;
  onReportProgress?: (progress: ReportModelProgress) => void;
  /** True once a read shows that this installation has text analysis configured. */
  onAvailability?: (available: boolean) => void;
  /** Called once this session's first read has settled. */
  onSettled?: () => void;
  menu?: readonly SectionMenuItem[] | null;
}) {
  const [status, setStatus] = useState<NlpDependencyStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const [readFailure, setReadFailure] = useState<'authentication' | 'authorization' | 'unavailable' | null>(null);
  const [review, setReview] = useState<{ profile: NlpDependencyProfile; plan: NlpDependencyPlan } | null>(null);
  const [removal, setRemoval] = useState<NlpDependencyProfile | null>(null);
  const session = useSyncExternalStore(bridgeTransportStore.subscribe, bridgeTransportStore.getState).session;
  useRevealHold(Boolean(account && !status && !error));
  const lifetime = useRef<AbortController | null>(null);
  const requestVersion = useRef(0);
  const active = (signal: AbortSignal, version: number) => Boolean(account && !signal.aborted
    && version === requestVersion.current && bridgeTransportStore.getState().creatorAccountId === account);
  const failRead = (cause: unknown) => {
    if (cause instanceof NlpDependenciesHttpError && [401, 403].includes(cause.status)) {
      setStatus(null);
    }
    setError(true);
    setReadFailure(cause instanceof NlpDependenciesHttpError && cause.status === 401 ? 'authentication'
      : cause instanceof NlpDependenciesHttpError && cause.status === 403 ? 'authorization' : 'unavailable');
    setReview(null);
    setRemoval(null);
  };

  useEffect(() => {
    const controller = new AbortController(); lifetime.current = controller;
    requestVersion.current++;
    const stop = account && (api.watch ?? watchModel)(account, value => {
      setStatus(value);
      setError(false);
      setReadFailure(null);
    }, failRead);
    return () => { controller.abort(); if (stop) stop(); };
  }, [account, api, session]);

  const run = async (command: NlpDependencyCommand, profile?: NlpDependencyProfile) => {
    const signal = lifetime.current?.signal;
    if (!signal || !active(signal, requestVersion.current) || busy || readFailure !== null) return;
    const version = ++requestVersion.current;
    setBusy(true); setError(false);
    setReview(null);
    try {
      const response = await api.command(command, signal);
      if (!active(signal, version)) return;
      if (command.action === 'plan' && profile) {
        const quote = parseNlpDependencyPlan(response.operation);
        const matching = response.status.profiles.filter((item) => item.profile_sha256 === quote.profile_sha256);
        if (!response.status.configured || quote.profile_sha256 !== profile.profile_sha256 || matching.length !== 1
          || matching[0].profile_id !== profile.profile_id || matching[0].revision !== profile.revision
          || !matchesPlan(matching[0], quote)) throw new Error('Profile changed');
        setReview({ profile: matching[0], plan: quote });
      }
    } catch (cause) { if (active(signal, version)) failRead(cause); }
    finally { if (active(signal, version)) setBusy(false); }
  };
  const unavailable = !account || !status?.configured || readFailure !== null;
  const loading = Boolean(account && !status && !error);
  const configured = Boolean(account && status?.configured);
  const profiles = status?.profiles.filter((profile) => !preferredProfile || profile.profile_sha256 === preferredProfile) ?? [];
  const ready = profiles.some((profile) => profile.prepared && profile.installed && !profile.withdrawn);
  useEffect(() => {
    if (!preferredProfile || !onReportProgress) return;
    onReportProgress(readFailure ? { phase: 'unavailable', operation: null }
      : reportModelProgress(status, preferredProfile));
  }, [onReportProgress, preferredProfile, readFailure, status]);
  useEffect(() => { if (!loading) onReadinessChange?.(ready && !unavailable); }, [loading, onReadinessChange, ready, unavailable]);
  // Only a completed read decides availability. A reload or a failed read keeps the last answer, so a reconnect
  // neither hides and shows the section nor hides its failure and any recovery under way.
  const decided = !account || (status !== null && readFailure === null);
  useEffect(() => {
    if (loading) return;
    if (decided) onAvailability?.(configured);
    onSettled?.();
  }, [configured, decided, loading, onAvailability, onSettled]);
  const feedback = [
    busy ? 'Updating text analysis settings…' : null,
    readFailure === 'authentication' ? 'Sign in again to see your downloads.' : null,
    readFailure === 'authorization' ? 'Text analysis isn’t enabled for this account.' : null,
    readFailure === 'unavailable' ? 'Waiting for download details…' : null,
    loading ? 'Checking text analysis availability…' : null,
    !loading && unavailable && readFailure === null ? account ? 'Text analysis isn’t set up on this computer.'
      : 'Text analysis needs compatible files and setup on this computer.' : null,
  ].filter(Boolean).join(' ');
  const reviewMatchesStatus = Boolean(review && status?.configured
    && status.profiles.filter((profile) => profile.profile_sha256 === review.profile.profile_sha256).length === 1
    && status.profiles.filter((profile) =>
    profile.profile_id === review.profile.profile_id && profile.revision === review.profile.revision
    && profile.profile_sha256 === review.profile.profile_sha256 && matchesPlan(profile, review.plan)
    && JSON.stringify(profile.languages) === JSON.stringify(review.profile.languages)
    && JSON.stringify(profile.tasks) === JSON.stringify(review.profile.tasks)
    && profile.resources?.temporary_bytes === review.profile.resources?.temporary_bytes).length === 1);
  const pending = status && pendingAcquisition(status, preferredProfile);
  const downloadLabel = (profile: NlpDependencyProfile) => {
    const name = downloadName(profile);
    const matches = profiles.filter(item => downloadName(item) === name).sort((a, b) => a.profile_sha256.localeCompare(b.profile_sha256));
    return matches.length === 1 ? name : name + ' ' + (matches.indexOf(profile) + 1);
  };
  const phases = new Set(profiles.map(item => reportModelProgress(status, item.profile_sha256).phase));
  const headerStatus: SectionStatus<(typeof DEPENDENCY_STATUS_LABELS)[number]> | null = loading || busy
    ? { label: 'Checking…', tone: 'default' }
    : readFailure === 'unavailable' ? { label: 'Unavailable', tone: 'default' }
    : error || pending?.state === 'interrupted' ? { label: 'Needs attention', tone: 'warning' }
    : unavailable ? { label: 'Unavailable', tone: 'default' }
    : phases.size > 1 ? null
    : pending ? { label: pending.state === 'paused' ? 'Paused' : 'Downloading', tone: 'info' }
    : ready ? { label: 'Ready', tone: 'success' }
    : profiles.some(item => item.installed) ? { label: 'Downloaded', tone: 'info' }
    : { label: 'Not installed', tone: 'default' };
  const options = [...menu ?? []];
  if (status && !unavailable) {
    const installed = profiles.filter(profile => reportModelProgress(status, profile.profile_sha256).phase === 'installed');
    for (const profile of installed) {
      options.push({ label: installed.length === 1 ? 'Remove download' : 'Remove ' + downloadLabel(profile),
        destructive: true, disabled: busy, onSelect: () => setRemoval(profile) });
    }
    const downloads = profiles.flatMap(profile => {
      const op = pendingAcquisition(status, profile.profile_sha256);
      return op ? [{ profile, op }] : [];
    });
    for (const { profile, op } of downloads) {
      options.push({ label: downloads.length === 1 ? 'Cancel download' : 'Cancel ' + downloadLabel(profile),
        destructive: true, disabled: busy, onSelect: () => { void run({ action: 'cancel', operation_id: op.id }); } });
    }
  }
  useReportedStatus(onStatus, headerStatus);
  const feedbackLine = <StatusLine id="dependency-feedback" size={{ xs: 20, sm: 20 }} text={feedback || null}
    summary={error ? 'Needs attention' : loading || busy ? 'Checking…' : unavailable ? 'Unavailable' : 'Status'}
    detailsOnly quietSummary tone={error ? 'error' : 'secondary'} />;
  const notice = <>
    {profiles.length > 0 && (!readFailure || readFailure === 'unavailable') ? null : feedbackLine}
    {readFailure === 'authentication' && <Button component="a" href="/">Sign in again</Button>}
  </>;
  return (
    <Panel component="section" aria-label={preferredProfile ? 'Download for your report' : 'Optional text analysis'}>
      <SectionHeader
        icon={<ManageSearchOutlined />}
        title={preferredProfile ? 'Download for your report' : 'Optional text analysis'}
        summary={preferredProfile ? 'Your report uses this download.' : 'Find topics and mentions in your messages.'}
        status={headerStatus}
        statusLabels={DEPENDENCY_STATUS_LABELS}
        menu={options} reserveMenu
      />
      {!loading && unavailable
        ? <Box data-journey-state="textanalysis.unavailable">{notice}</Box>
        : <Box>{notice}</Box>}
      {status?.configured && (
        <Stack spacing={1.5} data-journey-state="textanalysis.controls">
          {profiles.length === 0 && <Typography variant="body2">No downloads available.</Typography>}
          {profiles.map(profile => {
            const { phase, operation: op } = reportModelProgress(status, profile.profile_sha256);
            const description = unavailable ? 'Waiting for download details…'
              : phase === 'acquiring' ? 'Downloading.' : phase === 'paused' ? 'Download paused.'
              : phase === 'interrupted' && !op?.in_flight && !op?.retry_scheduled
                ? op?.transfer_issue ? 'Approval expired.' : 'Approval needed.'
              : phase === 'interrupted' ? op?.transfer_issue === 'disk_space' ? 'Free space to continue.'
                : op?.retry_scheduled ? 'Waiting for a connection…' : 'Download interrupted.'
              : phase === 'ready' ? 'Ready.' : phase === 'installed' ? 'Download complete.'
              : op?.state === 'cancelled' ? 'Download cancelled.'
              : phase === 'missing' ? 'Not installed.' : 'Unavailable.';
            return <Stack key={profile.profile_sha256} direction="row" spacing={1}
              sx={{ alignItems: 'center', bgcolor: 'surface.subtle', border: '1px solid', borderColor: 'divider', borderRadius: 1.5, p: 2 }}>
              <Box sx={{ flex: 1, minWidth: 0 }}>
                <Typography component="h3" variant="subtitle2">{preferredProfile ? 'Report download' : downloadLabel(profile)}</Typography>
                <Typography variant="body2" color="text.secondary">{description}</Typography>
              </Box>
              {!unavailable && (phase === 'acquiring' && op
                ? <Button disabled={busy} onClick={() => void run({ action: 'pause', operation_id: op.id })}>Pause</Button>
                : phase === 'interrupted' && op && !op.in_flight && !op.retry_scheduled
                  ? <Button aria-label="Approve download" disabled={busy} onClick={() => void run({ action: 'resume', operation_id: op.id })}>Approve</Button>
                : phase === 'paused' && op ? !op.in_flight && !op.retry_scheduled &&
                  <Button disabled={busy} onClick={() => void run({ action: 'resume', operation_id: op.id })}>Resume</Button>
                : phase === 'installed' ? <Button disabled={busy} onClick={() => void run({ action: 'prepare', profile_sha256: profile.profile_sha256 })}>
                  {preferredProfile ? 'Set up report' : 'Set up analysis'}</Button>
                : profile.installed ? <Button color="error" disabled={busy} onClick={() => setRemoval(profile)}>Remove</Button>
                : phase === 'missing' && <Button disabled={busy} onClick={() => void run({ action: 'plan', profile_id: profile.profile_id, revision: profile.revision }, profile)}>Download</Button>)}
            </Stack>;
          })}
        </Stack>
      )}
      <Dialog open={review !== null} onClose={() => setReview(null)} aria-labelledby="text-analysis-cost-title">
        <DialogTitle id="text-analysis-cost-title">Review download costs</DialogTitle>
        <DialogContent data-journey-state="textanalysis.cost_review">
          {review && <Stack spacing={1}>
            <Typography>{downloadName(review.profile)}</Typography>
            <Typography>{review.profile.languages!.map(code => languages.of(code) ?? code).join(', ')}</Typography>
            {([
              ['Download now', review.plan.incremental_data_download_bytes], ['Complete data download', review.plan.data_download_bytes],
              ['Maximum download', review.plan.declared_full_artifact_download_bytes], ['Already downloaded', review.plan.profile_metadata_bytes],
              ['Installed size', review.plan.installed_bytes],
              ['Minimum free space to start', review.plan.required_free_space_bytes],
              ['Rollback space', review.plan.rollback_bytes], ['Peak memory during transition', review.plan.transition_peak_memory_bytes],
            ] as const).map(([label, value]) => value !== undefined && <Typography key={label}>{label}: {formatFileSize(value)}</Typography>)}
            <Typography>Processing threads: {number.format(review.plan.inference_threads)}</Typography>
            <Typography>After the download, finish setup to use text analysis.</Typography>
          </Stack>}
        </DialogContent>
        <DialogActions><Button onClick={() => setReview(null)}>Back</Button><Button disabled={busy || unavailable || !reviewMatchesStatus} onClick={() => { if (review && reviewMatchesStatus) void run({ action: 'acquire', profile_id: review.profile.profile_id, revision: review.profile.revision, operation_id: review.plan.operation_id }); }}>Download reviewed files</Button></DialogActions>
      </Dialog>
      <Dialog open={removal !== null} onClose={() => setRemoval(null)} aria-labelledby="text-analysis-remove-title">
        <DialogTitle id="text-analysis-remove-title">Remove this download?</DialogTitle>
        <DialogActions><Button onClick={() => setRemoval(null)}>Keep download</Button><Button disabled={busy || unavailable} onClick={() => { if (removal) void run({ action: 'remove', profile_id: removal.profile_id, revision: removal.revision }); setRemoval(null); }}>Remove download</Button></DialogActions>
      </Dialog>
    </Panel>
  );
}
