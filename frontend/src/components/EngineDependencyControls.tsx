import MemoryOutlined from '@mui/icons-material/MemoryOutlined';
import { Alert, Button, Dialog, DialogActions, DialogContent, DialogTitle, Stack, Typography } from '@mui/material';
import { useEffect, useMemo, useRef, useState } from 'react';

import { Panel, SectionHeader, quietNoteSx, useReportedStatus, type SectionStatus } from './ui';
import { formatFileSize } from '../analytics/formatAnalytics';

import { engineAcquisitionApi, EngineAcquisitionError, type EngineAcquisitionApi, type EngineReview, type EngineSelection, type EngineStatus } from '../api/engineAcquisition';
import { useInterrupted } from '../hooks/useInterrupted';
import { watchEngine } from '../hooks/watchEngine';

const ENGINE_STATUS_LABELS = ['Unavailable', 'Needs attention', 'Installed', 'Installing…', 'Checking…', 'Cancelling…', 'Not installed'] as const;
const states: Record<EngineStatus['state'], string> = {
  not_requested: 'Installation hasn’t started.', checking: 'Checking installation…',
  acquiring: 'Windows is installing text analysis.', cancelling: 'Cancelling. This can take a moment.',
  installed: 'Installation complete.', failed: 'Installation didn’t finish.',
  recovery_pending: 'Waiting for Windows to finish setup.',
};
function installationFailure({ reason, hresult }: EngineStatus) {
  if (reason === 'optional_cancelled') return 'You cancelled the installation.';
  if (reason === 'optional_quote_stale') return 'The download size changed.';
  if (reason === 'optional_broker_timeout') return 'The installer took too long to respond.';
  if (reason === 'optional_broker_create_access_denied') return 'Windows blocked the installer.';
  if (reason?.startsWith('optional_broker_')) return 'The installer couldn’t start.';
  if (reason === 'optional_identity_mismatch' || reason === 'optional_not_registered') return 'Windows couldn’t find the installed files.';
  if (hresult === -2147024784) return 'There isn’t enough disk space.';
  return 'Windows couldn’t install the files.';
}

type ControlContext = { account: string | null; api: EngineAcquisitionApi; selection: EngineSelection };
type Fence = { kind: 'ownership'; recovery: { context: ControlContext; operationId: string } | null }
  | { kind: 'uncertain' } | null;
export function EngineDependencyControls({ account, api = engineAcquisitionApi, selection = 'module', onStatus }: {
  account: string | null; api?: EngineAcquisitionApi; selection?: EngineSelection;
  onStatus?: (status: SectionStatus | null) => void;
}) {
  const context = useMemo(() => ({ account, api, selection }), [account, api, selection]);
  const [status, setStatus] = useState<EngineStatus | null>(null);
  const [reviewed, setReviewed] = useState<{ context: typeof context; value: EngineReview } | null>(null);
  const quote = reviewed?.context === context ? reviewed.value : null;
  const setQuote = (value: EngineReview | null) => setReviewed(value === null ? null : { context, value });
  const [busy, setBusy] = useState(false);
  const waiting = useInterrupted() || busy;
  const [error, setError] = useState(false);
  const [fence, setFence] = useState<Fence>(null);
  const uncertainAfter = useRef<string | null>(null);
  const watch = useRef<ReturnType<typeof watchEngine> | null>(null);
  const lifetime = useRef<AbortController | null>(null);
  const currentContext = useRef(context); currentContext.current = context;
  const matches = (selection === 'module' || selection === 'preview') && api.selection === selection;
  const supported = matches && api.supported();
  const current = (signal: AbortSignal) => currentContext.current === context && !signal.aborted && api.selection === selection;
  const active = () => Boolean(account && supported && lifetime.current && current(lifetime.current.signal));
  const observe = (value: EngineStatus) => {
    setStatus(value);
    setFence((previous) => {
      if (value.state === 'recovery_pending') {
        if (previous?.kind === 'ownership') {
          return previous.recovery?.context === context && previous.recovery.operationId === value.operation_id
            ? previous : { kind: 'ownership', recovery: null };
        }
        const operationId = value.operation_id;
        return { kind: 'ownership', recovery: operationId && (previous?.kind !== 'uncertain' || operationId !== uncertainAfter.current)
          ? { context, operationId } : null };
      }
      if (previous?.kind === 'ownership') {
        const sameOperation = previous.recovery?.context === context && previous.recovery.operationId === value.operation_id;
        if (sameOperation && value.state === 'installed' && value.installed && !value.in_flight && value.reason === null && value.hresult === null) return null;
        return sameOperation && value.state !== 'failed' ? previous : { kind: 'ownership', recovery: null };
      }
      // A real recorded terminal outcome may resolve an uncertain command response.
      if (previous?.kind === 'uncertain' && value.operation_id && value.operation_id !== uncertainAfter.current
        && !value.in_flight && ['installed', 'failed'].includes(value.state)) return null;
      return previous;
    });
  };
  useEffect(() => {
    const controller = new AbortController(); lifetime.current = controller;
    setStatus(null); setQuote(null); setError(false); setBusy(false);
    if (account && supported) watch.current = watchEngine(api, value => {
      if (!current(controller.signal)) return;
      setError(!value);
      if (value) observe(value);
    });
    return () => { controller.abort(); watch.current?.stop(); watch.current = null; };
  }, [account, api, selection, supported]);
  const blocked = fence !== null || status?.in_flight || status?.state === 'recovery_pending' || status?.state === 'checking';
  const review = async () => {
    if (!active() || busy || blocked || !status) return;
    const signal = lifetime.current!.signal;
    setBusy(true); setError(false); setQuote(null);
    try {
      const value = await api.review(signal);
      if (current(signal)) {
        if (value.availability === 'available' && value.explicit_selection !== selection) throw new EngineAcquisitionError('unavailable');
        setQuote(value);
      }
    }
    catch (cause) { if (current(signal)) { setError(true); if (cause instanceof EngineAcquisitionError && cause.kind === 'ownership') setFence({ kind: 'ownership', recovery: null }); } }
    finally { if (current(signal)) setBusy(false); }
  };
  const start = async () => {
    if (!active() || busy || blocked || quote?.availability !== 'available' || quote.explicit_selection !== selection) return;
    const signal = lifetime.current!.signal; const digest = quote.review_digest;
    setBusy(true); setError(false); setQuote(null);
    uncertainAfter.current = status?.operation_id ?? null;
    setFence({ kind: 'uncertain' });
    const owner = watch.current;
    owner?.begin();
    let result: EngineStatus | undefined;
    try { result = await api.start(digest, signal); }
    catch (cause) { if (current(signal)) { setError(true); if (cause instanceof EngineAcquisitionError && cause.kind === 'stale_review') setFence(null);
    else {
      setFence(cause instanceof EngineAcquisitionError && cause.kind === 'ownership' ? { kind: 'ownership', recovery: null } : { kind: 'uncertain' });
    } } }
    finally { owner?.settle(result); if (current(signal)) setBusy(false); }
  };
  const cancel = async () => {
    if (!active() || busy || !status?.operation_id || !status.in_flight || status.cancel_requested) return;
    const signal = lifetime.current!.signal; const id = status.operation_id;
    setBusy(true); setError(false); setQuote(null);
    const owner = watch.current;
    owner?.begin();
    let result: EngineStatus | undefined;
    try { result = await api.cancel(id, signal); }
    catch { if (current(signal)) { setError(true); setFence({ kind: 'ownership', recovery: null }); } }
    finally { owner?.settle(result); if (current(signal)) setBusy(false); }
  };
  const phase = status?.cancel_requested && status.in_flight ? 'cancelling' : status?.state;
  const headerStatus: SectionStatus<(typeof ENGINE_STATUS_LABELS)[number]> = !matches
    ? { label: 'Unavailable', tone: 'error' }
    : !supported || !account
      ? { label: 'Unavailable', tone: 'default' }
      : error
        ? { label: 'Unavailable', tone: 'default' }
        : phase === 'cancelling' ? { label: 'Cancelling…', tone: 'info' }
          : phase === 'acquiring' ? { label: 'Installing…', tone: 'info' }
            : phase === 'checking' || busy ? { label: 'Checking…', tone: 'info' }
              : phase === 'installed' ? { label: 'Installed', tone: 'success' }
                : phase === 'failed' || phase === 'recovery_pending' || fence !== null
                  ? { label: 'Needs attention', tone: 'warning' }
                  : { label: 'Not installed', tone: 'default' };
  useReportedStatus(onStatus, headerStatus);
  return <Panel component="section" aria-label="Text analysis setup" data-journey-state="textanalysis.engine_controls">
    <SectionHeader
      icon={<MemoryOutlined />}
      title="Text analysis setup"
      summary="Runs text analysis on this computer."
      status={headerStatus}
      statusLabels={ENGINE_STATUS_LABELS}
    />
    {!matches ? <Alert severity="error">Setup couldn’t start.</Alert> : !supported ? <Alert severity="info" sx={quietNoteSx}>Use the Windows desktop app to set up text analysis.</Alert> : !account ? <Alert severity="info" sx={quietNoteSx}>Choose an account to review the installation.</Alert> : <Stack direction="row" spacing={1} sx={{ alignItems: 'center', minHeight: '2.5rem' }}>
      <Typography variant="body2" sx={{ lineHeight: '1.25rem', flex: 1 }}>
        {!error && phase === 'acquiring' ? states.acquiring : fence || phase === 'recovery_pending' ? states.recovery_pending
          : error ? 'Waiting for setup details…' : quote?.availability === 'unavailable'
            ? 'Installation isn’t available right now.' : status?.state === 'failed' ? installationFailure(status)
              : status?.deadline_reached
              ? 'Windows may still be finishing setup.' : busy || !phase ? 'Checking setup…' : states[phase]}
      </Typography>
      <Stack direction="row">
        {status?.in_flight && !fence && phase !== 'checking'
          ? <Button size="small" color="error" disabled={waiting || status.cancel_requested || !status.operation_id} onClick={() => { void cancel(); }}>Cancel installation</Button>
          : status && !blocked && !error && phase !== 'installed' &&
            <Button size="small" variant="contained" disabled={waiting} onClick={() => { void review(); }}>{phase === 'failed' ? 'Install again' : 'Install'}</Button>}
      </Stack>
    </Stack>}
    <Dialog open={matches && quote?.availability === 'available' && quote.explicit_selection === selection} onClose={() => setQuote(null)} aria-labelledby="engine-install-review-title">
      <DialogTitle id="engine-install-review-title">Review installation</DialogTitle>
      <DialogContent data-journey-state="textanalysis.engine_review">{quote?.availability === 'available' && <Stack spacing={1}>
        <Typography variant="body2">Full download size: {formatFileSize(quote.expected_complete_package_bytes)}</Typography>
        <Typography variant="body2">Free space required: {formatFileSize(quote.declared_disk.required_free_space_bytes)}</Typography>
      </Stack>}</DialogContent>
      <DialogActions><Button size="small" onClick={() => setQuote(null)}>Back</Button><Button size="small" variant="contained" disabled={waiting || Boolean(blocked) || quote?.availability !== 'available'} onClick={() => { void start(); }}>Install text analysis</Button></DialogActions>
    </Dialog>
  </Panel>;
}
