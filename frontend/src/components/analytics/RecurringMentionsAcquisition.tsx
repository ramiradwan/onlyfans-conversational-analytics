import { Alert, Button, Stack, Typography } from '@mui/material';
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';

import { analysisFailure, followAnalysis } from '../../services/localAnalysis';
import {
  textAnalysisAcquisitionApi, type AcquisitionFlow, type AcquisitionKind,
  type AcquisitionStatus, type TextAnalysisAcquisitionApi,
} from '../../services/textAnalysisAcquisitionApi';
import { textAnalysisScopeReady } from '../../store/textAnalysisExecutionStore';
import { bridgeTransportStore, type BridgeTransportStore } from '../../store/transportStore';
import { useUserStore } from '../../store/userStore';
import { Panel, SectionHeader } from '../ui';
import { Missing } from '../ui/Missing';
import { ReadShape } from '../ui/ReadShape';

type Props = {
  kind: AcquisitionKind; account: string; scope: string; canAcquire: boolean; acquired: boolean;
  needsDownload?: boolean; onAdopt: () => void; api?: TextAnalysisAcquisitionApi; transport?: Pick<BridgeTransportStore, 'getState' | 'subscribe'>;
};
type Action = 'status' | 'begin' | 'browser' | 'read' | 'submit';

/** Mounted only in the selected package and keyed to its current ordinary desktop session. */
export function RecurringMentionsAcquisition({ kind, account, scope, canAcquire, acquired, onAdopt,
  needsDownload, api = textAnalysisAcquisitionApi, transport = bridgeTransportStore }: Props) {
  const paid = kind === 'paid';
  const [status, setStatus] = useState<AcquisitionStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<ReturnType<typeof analysisFailure> | 'action' | null>(null);
  const failed = failure !== null;
  const readFailure = failure === 'action' ? null : failure;
  const life = useRef<AbortController | null>(null);
  const running = useRef(false);
  const observer = useRef<ReturnType<typeof followAnalysis> | null>(null);
  const sequence = useRef(0);
  const admitted = useCallback(() => textAnalysisScopeReady(transport.getState(), useUserStore.getState().role, account), [account, transport]);
  const ready = useSyncExternalStore(transport.subscribe, admitted, admitted);
  const active = useCallback(() => Boolean(life.current && !life.current.signal.aborted && admitted()), [admitted]);
  // What is shown stays without a connection. Its return reads again, also after an action that got no answer.
  useEffect(() => {
    if (!ready) return;
    const controller = new AbortController(); life.current = controller;
    running.current = false; setBusy(false);
    const observe = async () => {
      if (!active()) return;
      const request = ++sequence.current;
      try {
        const saved = await api.status(kind, controller.signal);
        if (!controller.signal.aborted && active() && sequence.current === request) { setStatus(saved); setFailure(null); watcher.settled(); }
      } catch (reason) { if (!controller.signal.aborted && active() && sequence.current === request) { setFailure(analysisFailure('report', watcher.settled(reason))); } }
    };
    const watcher = observer.current = followAnalysis(observe, () => running.current, transport);
    watcher.refresh();
    return () => { controller.abort(); watcher.stop(); };
  }, [active, api, kind, ready, scope, transport]);
  const flow = status?.current;
  const terminal = flow?.state === 'expired' || flow?.state === 'cancelled';
  async function act(action: Action) {
    if (!active() || running.current || !life.current) return;
    const signal = life.current.signal, current = status?.current;
    const valid = () => active() && !signal.aborted;
    const adopt = (next: AcquisitionFlow) => {
      if (!valid()) return;
      setStatus((previous) => previous && { ...previous, current: next });
      if (next.state === 'adopted') onAdopt();
    };
    running.current = true; sequence.current += 1; setBusy(true); setFailure(null);
    try {
      if (action === 'status') {
        const next = await api.status(kind, signal);
        if (valid()) {
          setStatus(next);
          if (next.reason === 'already_acquired') onAdopt();
          else if (current && next.current?.flow_id === current.flow_id && !['expired', 'cancelled', 'adopted'].includes(next.current.state)) {
            adopt(await api.read(kind, current.flow_id, signal));
          }
        }
      } else if (action === 'begin') {
        if (!status?.eligible || !canAcquire || !api.supported() || acquired) return;
        const next = await api.prepare(kind, signal); adopt(next);
        if (valid() && next.navigation_available) await api.openBrowser(kind, next.flow_id, signal, valid);
      } else if (current) {
        if (action === 'read') adopt(await api.read(kind, current.flow_id, signal));
        if (action === 'browser' && current.navigation_available && api.supported()) {
          await api.openBrowser(kind, current.flow_id, signal, valid);
        }
        if (action === 'submit' && canAcquire && status.eligible && current.review && current.state === 'confirmation_required') {
          adopt(await api.submit(kind, current.flow_id, current.review.review_id, signal));
        }
      }
    } catch { if (valid()) { setFailure('action'); observer.current?.later(); } }
    finally {
      running.current = false;
      if (valid()) { setBusy(false); observer.current?.notify(); void observer.current?.drain(); }
    }
  }
  const visible = Boolean(canAcquire || flow || acquired);
  useEffect(() => {
    if (!paid || !visible) return;
    function focusUnlock() {
      if (window.location.hash !== '#unlock') return;
      const card = document.getElementById('unlock');
      if (!card) return;
      card.focus();
      window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search);
    }
    focusUnlock();
    window.addEventListener('hashchange', focusUnlock);
    return () => window.removeEventListener('hashchange', focusUnlock);
  }, [paid, visible]);
  if (!visible) return null;
  const available = acquired && (!status || status.reason === 'already_acquired' || flow?.state === 'adopted');
  const eligible = Boolean(canAcquire && status?.eligible && !acquired && api.supported());
  const checkLabel = paid ? 'Check payment' : 'Check preview access';
  const initialLabel = paid ? 'Start test checkout' : 'Request free preview';
  const openLabel = paid ? 'Open test checkout' : 'Sign in';
  const state = flow?.state;
  return <Panel component="section" id={paid ? 'unlock' : undefined} tabIndex={paid ? -1 : undefined} aria-label={paid ? 'Full report purchase' : 'Preview access'}>
    <SectionHeader failure={readFailure} title={paid ? 'Full report on recurring mentions' : 'One free preview'} />
    <Stack spacing={1.5}>
      {readFailure && !status && <Missing failure={readFailure}><ReadShape kind="text" width="70%" /></Missing>}
      {available ? <Typography role="status">{paid ? 'Full report unlocked.' : 'One preview is available on this computer.'}</Typography> : <>
        {(!flow || terminal || state === 'prepared') && (paid ? <>
          <Typography>This one-time €9.99 test purchase covers version 1 of the text analysis module, including updates to that version. Use test payment details in Stripe. No real money is charged.</Typography>
          <Typography variant="body2">{needsDownload ? 'After checkout, come back here to turn on your full report. It needs a download first.'
            : 'After checkout, come back here to turn on your full report.'}</Typography>
        </> : <Typography>Sign in, then confirm in the app to allow one preview on this computer. Your preview counts the first time the app shows you a usable result. If there’s nothing to show, you keep your preview.</Typography>)}
        {state === 'awaiting_browser' && <Typography role="status">{paid ? 'Finish the test checkout in your browser. Then return here and choose Check payment.' : 'Complete sign-in in your browser, then check preview access here.'}</Typography>}
        {state === 'confirmation_required' && flow?.review && <Typography role="status">
          {paid ? eligible && !failed ? 'Test payment confirmed. Select Activate on this computer to finish.'
            : 'Test payment confirmed.' : 'Confirm to allow one preview on this computer.'}
        </Typography>}
        {(state === 'confirming' || state === 'authorized') && <Typography role="status">Select {checkLabel} to continue.</Typography>}
        {state === 'adopted' && <Typography role="status">{failed ? 'Access was saved on this computer.' : 'Done.'}</Typography>}
        {terminal && <Typography role="status">{paid ? 'The checkout request' : 'The preview request'} {state === 'expired' ? 'expired.' : 'was cancelled.'}</Typography>}
        {(failure === 'action' || state === 'unavailable') && <Alert severity="warning">The app couldn’t verify access. On the original request, choose {checkLabel}.</Alert>}
        <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
          {!failed && eligible && (!flow || terminal || state === 'prepared' || state === 'awaiting_browser' && !flow.navigation_available) &&
            <Button variant="contained" disabled={busy || !ready} onClick={() => void act('begin')}>{initialLabel}</Button>}
          {!failed && flow?.navigation_available && api.supported() &&
            <Button variant="outlined" disabled={busy || !ready} onClick={() => void act('browser')}>{openLabel}</Button>}
          {!failed && eligible && state === 'confirmation_required' && flow?.review &&
            <Button variant="contained" disabled={busy || !ready} onClick={() => void act('submit')}>{paid ? 'Activate on this computer' : 'Allow one preview'}</Button>}
          {!failed && flow && !terminal && state !== 'adopted' &&
            <Button variant="outlined" disabled={busy || !ready} onClick={() => void act('read')}>{checkLabel}</Button>}
          {(failure === 'action' || !failed && state === 'adopted') && <Button variant="outlined" disabled={busy || !ready} onClick={() => void act('status')}>{checkLabel}</Button>}
        </Stack>
      </>}
    </Stack>
  </Panel>;
}
