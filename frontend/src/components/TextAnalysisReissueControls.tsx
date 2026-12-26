import SettingsBackupRestoreOutlined from '@mui/icons-material/SettingsBackupRestoreOutlined';
import { Button, Divider, Stack } from '@mui/material';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';

import { Panel, SectionHeader, useReportedStatus, useRevealHold, type SectionMenuItem, type SectionStatus } from './ui';
import { StatusLine } from './ui/ReservedRegion';
import { followAnalysis } from '../services/localAnalysis';
import { textAnalysisReissueApi, type ReissueStatusView, type TextAnalysisReissueApi } from '../services/textAnalysisReissueApi';
import { textAnalysisScopeKey, textAnalysisScopeReady } from '../store/textAnalysisExecutionStore';
import { bridgeTransportStore, type BridgeTransportStore } from '../store/transportStore';
import { useUserRole, useUserStore } from '../store/userStore';

export const RECOVER_LICENCE = 'Recover existing licence';
const RECOVERY_STATUS_LABELS = ['Needs attention', 'Checking…', 'Unavailable', 'Saved', 'Expired', 'In progress', 'Not recovered'] as const;

interface Props {
  creatorAccountId: string | null; api?: TextAnalysisReissueApi;
  transport?: Pick<BridgeTransportStore, 'getState' | 'subscribe'>;
  onStatus?: (status: SectionStatus | null) => void;
  /** Receives the menu item that starts a recovery, for the section that hosts it. */
  onMenu?: (items: readonly SectionMenuItem[] | null) => void;
}
export function TextAnalysisReissueControls(props: Props) {
  const { creatorAccountId, onMenu } = props;
  const transport = props.transport ?? bridgeTransportStore;
  const context = useSyncExternalStore(transport.subscribe, transport.getState, transport.getState);
  const role = useUserRole();
  // Recovery shows once one is under way or needs attention. That lasts through reconnects of the same account,
  // because each starts a new session below and must not hide and show the section again. Another account or role
  // starts hidden, including on the way back.
  const identity = JSON.stringify([creatorAccountId, context.creatorAccountId, role]);
  const [shownFor, setShownFor] = useState<string | null>(null);
  if (shownFor !== null && shownFor !== identity) setShownFor(null);
  const reveal = useCallback(() => setShownFor(identity), [identity]);
  useEffect(() => () => onMenu?.(null), [onMenu]);
  return <ReissueSession key={textAnalysisScopeKey(context, role, creatorAccountId)} {...props} transport={transport}
    shown={shownFor === identity} onUnderWay={reveal} />;
}
function ReissueSession({ creatorAccountId, api = textAnalysisReissueApi, transport = bridgeTransportStore, onStatus, onMenu, shown, onUnderWay }: Props & {
  shown: boolean; onUnderWay: () => void;
}) {
  const [view, setView] = useState<ReissueStatusView | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  // A failed automatic read can't tell whether a recovery is under way. It blocks starting one, but it doesn't
  // show recovery to someone who may never have started one.
  const [readFailed, setReadFailed] = useState(false);
  const [opened, setOpened] = useState<string | null>(null);
  const running = useRef<number | null>(null);
  const observer = useRef<ReturnType<typeof followAnalysis> | null>(null);
  const sequence = useRef(0);
  const lifetime = useRef<AbortController | null>(null);
  const binding = useMemo(() => textAnalysisScopeKey(transport.getState(), useUserStore.getState().role, creatorAccountId), [creatorAccountId, transport]);
  const active = useCallback(() => lifetime.current !== null && !lifetime.current.signal.aborted
    && binding === textAnalysisScopeKey(transport.getState(), useUserStore.getState().role, creatorAccountId)
    && textAnalysisScopeReady(transport.getState(), useUserStore.getState().role, creatorAccountId), [binding, creatorAccountId, transport]);
  useEffect(() => {
    const controller = new AbortController(); lifetime.current = controller;
    running.current = null;
    setView(null); setError(false); setReadFailed(false); setBusy(active()); setOpened(null);
    const watcher = observer.current = followAnalysis(async () => {
      if (!active()) return;
      const request = ++sequence.current;
      const current = () => active() && !controller.signal.aborted && sequence.current === request;
      try {
        const next = await api.status(controller.signal);
        if (current()) { setView(next); setReadFailed(false); setError(false); watcher.settled(); }
      } catch (reason) { if (current()) { setReadFailed(true); watcher.settled(reason); } }
      finally { if (current()) setBusy(false); }
    }, () => running.current !== null, transport);
    watcher.refresh();
    return () => { controller.abort(); watcher.stop(); };
  }, [api, active, transport]);
  async function action(kind: 'restart' | 'begin' | 'resume' | 'browser') {
    if (!active() || running.current !== null) return;
    const request = ++sequence.current, controller = lifetime.current!;
    const currentRequest = () => active() && lifetime.current === controller && !controller.signal.aborted && sequence.current === request;
    running.current = request; setBusy(true); setError(false); setReadFailed(false);
    try {
      const signal = controller.signal, current = view?.current;
      if (kind === 'browser' && current) {
        await api.openBrowser(current.flow_id, signal);
        if (currentRequest()) setOpened(current.flow_id);
      } else {
        if (kind !== 'begin' && !current) return;
        let next = kind === 'begin' ? await api.begin(signal) : await api.resume(current!.flow_id, signal);
        if (kind === 'restart' && currentRequest() && next.current?.state === 'expired'
          && next.current.flow_id === current?.flow_id) next = await api.begin(signal);
        if (currentRequest()) { setView(next); setOpened(null); }
      }
    } catch { if (currentRequest()) { setError(true); observer.current?.later(); } }
    finally {
      if (running.current === request) running.current = null;
      if (currentRequest()) {
        setBusy(false);
        if (kind !== 'browser') observer.current?.notify();
        void observer.current?.drain();
      }
    }
  }
  const ready = active(), current = ready ? view?.current : null;
  const failed = error || readFailed;
  // The first read holds the section, so a recovery already under way shows with it.
  useRevealHold(textAnalysisScopeReady(transport.getState(), useUserStore.getState().role, creatorAccountId) && view === null && !failed);
  const underWay = error || Boolean(current);
  const visible = shown || underWay;
  useLayoutEffect(() => { if (underWay) onUnderWay(); }, [underWay, onUnderWay]);

  // The menu keeps its item while a new session loads, so the menu button never comes and goes.
  const canBegin = ready && !busy && !failed && view?.current === null;
  const latestAction = useRef(action);
  useEffect(() => { latestAction.current = action; });
  useEffect(() => {
    onMenu?.([{ label: RECOVER_LICENCE, disabled: !canBegin, onSelect: () => { void latestAction.current('begin'); } }]);
  }, [canBegin, onMenu]);

  const navigate = current?.navigation_available && opened !== current.flow_id;
  const message = !ready ? 'Reconnecting…'
    : failed && !current ? 'Looking for your request…'
      : current?.state === 'adopted' ? 'Access is saved on this computer.'
        : current?.state === 'expired' ? 'Your request ran out.'
          : current ? navigate ? 'Continue in your account.' : 'Finish here after approving in your account.'
            : view ? 'No recovery is under way.' : 'Looking for your request…';
  const headerStatus: SectionStatus<(typeof RECOVERY_STATUS_LABELS)[number]> | null = !visible ? null
    : failed ? { label: 'Needs attention', tone: 'warning' }
      : busy ? { label: 'Checking…', tone: 'default' }
        : !ready ? { label: 'Unavailable', tone: 'default' }
          : current?.state === 'adopted' ? { label: 'Saved', tone: 'success' }
            : current?.state === 'expired' ? { label: 'Expired', tone: 'warning' }
              : current ? { label: 'In progress', tone: 'info' }
                : { label: 'Not recovered', tone: 'default' };
  useReportedStatus(onStatus, headerStatus);
  if (!visible) return null;
  return <>
    <Divider />
    <Panel component="section" aria-label="Recover text analysis access">
      <SectionHeader
        icon={<SettingsBackupRestoreOutlined />}
        title="Recover text analysis access"
        summary="Get your text analysis back on this computer."
        status={headerStatus}
        statusLabels={RECOVERY_STATUS_LABELS}
      />
      <Stack direction="row" spacing={1} sx={{ alignItems: 'center', minHeight: '2.5rem' }} data-journey-state="textanalysis.licence_recovery">
        <StatusLine id="reissue-feedback" essential size={{ xs: 20, sm: 20 }} text={message} summary={failed ? 'Needs attention' : 'Status'}
          quietSummary tone={failed ? 'error' : 'secondary'} />
        <Stack direction="row" sx={{ flexShrink: 0 }}>
          {current && current.state !== 'adopted' && <Button size="small" variant="contained" disabled={busy}
            onClick={() => void action(current.state === 'expired' ? 'restart' : navigate ? 'browser' : 'resume')}>
            {current.state === 'expired' ? 'Start again' : navigate ? 'Continue' : 'Finish recovery'}
          </Button>}
        </Stack>
      </Stack>
    </Panel>
  </>;
}
