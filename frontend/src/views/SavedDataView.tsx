import { Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, Link, List,
  ListItem, ListItemText, Paper, Stack, Typography } from '@mui/material';
import { useCallback, useEffect, useRef, useState } from 'react';

import { nativePasskeyPresentation, openPasskeySettings, passkeyPermissionMessage, passkeyWindow } from '../../shared-setup/passkey-window.js';
import { followSavedEntry } from '../../shared-setup/saved-data-entry';
import { requestLocalAssertion, webauthnApi, windowsHelloHeaders, type LoginOptions } from '../../shared-setup/webauthn';
import { formatMessageTime } from '../analytics/formatAnalytics';
import { OnboardingWorkspace } from '../components/OnboardingWorkspace';
import { Missing, ReadSign } from '../components/ui/Missing';
import { ReadShape } from '../components/ui/ReadShape';
import { StoredVersionNote } from '../components/ui/StoredVersionNote';
import { exportSavedJson } from '../services/savedDataExport';
import { asFailure, startingLine, type Startup } from '../services/startupCopy';
import { inboxCommand, InboxCommandRefused, storeFailure } from '../services/startupReadiness';
import { usePasskeyOpen } from '../services/usePasskeyOpen';

interface Archive {
  revision?: string;
  messages: { id: string; text: string | null; sent_at: string; stored_version_kept?: boolean }[];
  next: string | null;
  deletion_pending: boolean;
}

interface ResultRef { contribution_id: string; kind: 'Full' | 'Preview' }
interface ResultPage { items: ResultRef[]; next: string | null }

class Locked extends Error {}
class HelloRefused extends Error {
  constructor(message: string, readonly permissionRequired = false) { super(message); }
}
class NoSavedMetrics extends Error {}

interface SavedMetrics {
  creator_metrics: { conversation_count: number; message_count: number; inbound_message_count: number; outbound_message_count: number };
}

async function post(path: string, signal: AbortSignal, csrf?: string, body?: object, read = false, send = fetch) {
  const native = path === 'login/windows-hello' ? await windowsHelloHeaders(signal) : {};
  const response = await send(`/api/v1/saved-data/${path}`, {
    method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal,
    headers: { ...native, ...(csrf && { 'X-CSRF-Token': csrf }), ...(body && { 'Content-Type': 'application/json' }) },
    body: body && JSON.stringify(body),
  });
  if (path === 'login/windows-hello' && response.status === 409) {
    const { detail } = await response.json();
    const message = detail === 'permission_required' ? passkeyPermissionMessage
      : detail === 'foreground_required' ? 'Bring the app to the front, then try again.'
        : detail === 'cancelled' ? 'Windows Hello was cancelled.' : 'Windows Hello could not open your saved data.';
    throw new HelloRefused(message, detail === 'permission_required');
  }
  if (read && response.status === 503) return response;
  if ([401, 403, 503].includes(response.status)) throw new Locked();
  if (path === 'metrics' && response.status === 404) throw new NoSavedMetrics();
  if (!response.ok) throw new Error('Request failed');
  return response;
}

// The page's own stream sends `stores` when a store opens, fails or closes, and `access` at least every 15 seconds.
const frames = { stores: Promise.withResolvers<void>(), access: Promise.withResolvers<void>() };
function received({ type }: Event) {
  const kind = type as keyof typeof frames;
  frames[kind].resolve();
  frames[kind] = Promise.withResolvers();
}

// A read that a store refuses is asked again when the stores change after the question. A failed one does not wait for that.
async function readSaved(path: string, signal: AbortSignal, csrf: string, status: (text: Startup) => void,
  { body, beforeDelete }: { body?: object; beforeDelete?: boolean } = {}) {
  const analytics = path === 'metrics' || path.startsWith('results');
  for (;;) {
    signal.throwIfAborted();
    const next = { ...frames };
    const response = await post(path, signal, csrf, body, true);
    signal.throwIfAborted();
    if (response.status !== 503) {
      status('');
      return response;
    }
    const failure = await storeFailure(response, analytics ? 'savedAnalytics' : 'read', signal);
    signal.throwIfAborted();
    if (!failure) throw new Locked();
    void response.body?.cancel().catch(() => undefined);
    if (beforeDelete && failure === 'unavailable') throw new InboxCommandRefused(failure);
    const retrying = response.headers.has('Retry-After') && failure === 'unavailable';
    const missing = analytics ? 'analytics' : 'inbox';
    status(failure === 'starting' ? startingLine[missing] : { missing, recovery: analytics && retrying ? 'repeats' : 'restart', since: Date.now(), answer: '503' });
    await new Promise<void>(resolve => {
      void next.stores.promise.then(resolve);
      if (failure === 'unavailable') void next.access.promise.then(resolve);
      signal.addEventListener('abort', () => resolve(), { once: true });
    });
  }
}

export function SavedDataView() {
  const content = useRef<string | undefined>(undefined);
  const [archive, setArchive] = useState<Archive | null>(null);
  const [session, setSession] = useState<{ csrf: string; deadline: number } | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState<'all' | { message: string } | null>(null);
  const [results, setResults] = useState<ResultPage | null>(null);
  const [shownResult, setShownResult] = useState<string | null>(null);
  const [metrics, setMetrics] = useState<SavedMetrics | null>(null);
  const [waiting, setWaiting] = useState<Startup>('');
  const failure = asFailure(waiting);
  const retained = failure?.missing === 'analytics' && Boolean(metrics || results?.items.length || shownResult);
  const [notice, setNotice] = useState('');
  const [permission, setPermission] = useState(false);
  const [nativeEntryReady, setNativeEntryReady] = useState(false);
  const nativePresentation = nativePasskeyPresentation();
  const pending = useRef<(() => void) | null>(null);
  const current = useRef<AbortController | null>(null);
  const nativeEntry = nativePresentation && !session;
  useEffect(() => {
    if (!nativeEntry) return;
    const watching = new AbortController();
    const stop = followSavedEntry(entry => setNativeEntryReady(entry === 'available' || entry === 'authorization-expired'));
    void webauthnApi.watch?.(watching.signal, () => undefined);
    return () => { stop(); watching.abort(); };
  }, [nativeEntry]);
  const lock = useCallback(() => {
    content.current = undefined;
    pending.current = null;
    current.current?.abort();
    current.current = null;
    setWaiting(''); setBusy(false); setConfirming(null); setArchive(null); setSession(null); setNotice(''); setPermission(false);
    setResults(null); setShownResult(null); setMetrics(null);
  }, []);
  useEffect(() => {
    window.addEventListener('pagehide', lock);
    return () => { window.removeEventListener('pagehide', lock); current.current?.abort(); };
  }, [lock]);
  useEffect(() => {
    if (!session) return undefined;
    const timer = window.setTimeout(lock, Math.max(0, session.deadline - Date.now()));
    let events: EventSource | undefined;
    let stale: number | undefined, revision: string | undefined;
    let retired = false;
    const refresh = () => {
      if (retired) return;
      if (current.current) { pending.current = refresh; return; }
      void act('refresh');
    };
    stale = window.setTimeout(lock, 10000);
    try {
      events = new EventSource('/api/v1/saved-data/session/events');
      events.onerror = () => { if (!retired) lock(); };
      events.addEventListener('stores', received);
      events.addEventListener('access', event => {
        if (retired) return;
        try {
          const frame = JSON.parse((event as MessageEvent<string>).data);
          if (frame.access !== 'available' || typeof frame.revision !== 'string'
            || !/^[a-f0-9]{64}$/u.test(frame.revision) || Object.keys(frame).length !== 2) return lock();
          window.clearTimeout(stale);
          stale = window.setTimeout(lock, 45000);
          received(event);
          if (frame.revision === revision) return;
          if (revision) {
            content.current = undefined;
            setArchive(null); setConfirming(null); setResults(null); setShownResult(null); setMetrics(null);
            current.current?.abort();
            current.current = null;
          }
          revision = frame.revision;
          refresh();
        } catch { lock(); }
      });
    } catch { lock(); }
    return () => {
      retired = true;
      window.clearTimeout(timer);
      window.clearTimeout(stale);
      events?.close();
    };
  }, [session, lock]);

  async function act(action: 'refresh' | 'unlock' | 'export' | 'delete' | 'lock' | 'more' | 'results' | 'open-result' | 'export-result' | 'metrics' | 'export-metrics',
    resultRef?: ResultRef, automatic = false) {
    if (current.current) return;
    const controller = new AbortController();
    current.current = controller;
    const { signal } = controller;
    let unavailable: Startup = '';
    setBusy(true); setWaiting(''); setNotice(''); setConfirming(null); setPermission(false);
    try {
      const csrf = session?.csrf;
      if (action === 'unlock') {
        if (nativePresentation && !automatic) await passkeyWindow('discard_passkey_unlock');
        if (signal.aborted) return;
        const options: LoginOptions | { windows_hello: true } = await (await post('login/begin', signal)).json();
        let issued;
        if ('windows_hello' in options && options.windows_hello === true) {
          if (!nativePresentation) throw new HelloRefused('Open saved data from the desktop app.');
          issued = await (await post('login/windows-hello', signal)).json();
        } else {
          if (automatic) return;
          const assertion = await requestLocalAssertion(options as LoginOptions, signal);
          issued = await (await post('login/finish', signal, undefined, assertion)).json();
        }
        if (signal.aborted) return;
        setSession({ csrf: issued.csrf_token, deadline: Date.now() + issued.expires_in * 1000 });
        return;
      }
      if (!csrf) throw new Locked();
      const key = csrf;
      const read = (path: string, body?: object) => readSaved(path, signal, key, setWaiting, { body });
      if (action === 'lock') {
        if (nativePresentation) await passkeyWindow('discard_passkey_unlock');
        await post('lock', signal, csrf);
        lock();
      } else if (action === 'export') {
        await exportSavedJson('creator-vault-export.json', () => read('export'), signal);
        if (!signal.aborted) setNotice('Saved messages exported.');
      } else if (action === 'more' && archive?.next) {
        const page: Archive = await (await read('view', { after: archive.next })).json();
        if (signal.aborted) return;
        if (page.revision !== archive.revision || page.deletion_pending) {
          setArchive(null); setResults(null); setShownResult(null); setMetrics(null);
          content.current = undefined;
          pending.current = () => { void act('refresh'); };
        } else setArchive({ ...page, messages: [...archive.messages, ...page.messages] });
      } else if (action === 'metrics') {
        const document: SavedMetrics = await (await read('metrics')).json();
        if (!signal.aborted) setMetrics(document);
      } else if (action === 'export-metrics') {
        await exportSavedJson('saved-analytics-metrics.json', () => read('metrics'), signal);
        if (!signal.aborted) setNotice('Saved metrics exported.');
      } else if (action === 'results') {
        const cursor = results?.next ? `?after=${encodeURIComponent(results.next)}` : '';
        const page: ResultPage = await (await read(`results${cursor}`)).json();
        if (!signal.aborted) setResults({ ...page, items: [...(results?.items ?? []), ...page.items] });
      } else if ((action === 'open-result' || action === 'export-result') && resultRef) {
        const path = `results/${resultRef.kind}/${encodeURIComponent(resultRef.contribution_id)}`;
        if (action === 'export-result') {
          await exportSavedJson(`saved-analysis-${resultRef.contribution_id}.json`, () => read(path), signal);
          if (!signal.aborted) setNotice('Saved result exported.');
        } else {
          const response = await read(path);
          const doc = await response.json();
          const content = resultRef.kind === 'Preview' ? doc.output.summaries
            : doc.members.map((member: { record_utf8: string }) => JSON.parse(member.record_utf8));
          if (!signal.aborted) setShownResult(JSON.stringify(content, null, 2));
        }
      } else {
        let result;
        if (action === 'delete' && confirming) {
          const path = confirming === 'all' ? 'delete' : 'messages/delete';
          const body = confirming === 'all' ? undefined : { message_id: confirming.message };
          const response = await inboxCommand(fetch, send => post(path, signal, key, body, false, send), signal, async () => {
            const probe = await readSaved('view', signal, key, setWaiting, { beforeDelete: true });
            void probe.body?.cancel().catch(() => undefined);
          });
          result = await response.json();
          if (signal.aborted) return;
          if (confirming === 'all') {
            setArchive({ messages: [], next: null, deletion_pending: result.status !== 'complete' });
          } else if (result.deleted) {
            setArchive(previous => previous && {
              ...previous, messages: previous.messages.filter(row => row.id !== confirming.message),
            });
          }
          setResults(null); setShownResult(null); setMetrics(null);
        }
        const saved: Archive = await (await read('view')).json();
        if (signal.aborted) return;
        if (action === 'refresh' && saved.revision && saved.revision === content.current && !saved.deletion_pending) return;
        content.current = saved.revision;
        setResults(null); setShownResult(null); setMetrics(null);
        if (saved.deletion_pending) setConfirming(null);
        setArchive(saved.deletion_pending ? { ...saved, messages: [], next: null } : saved);
        if (result?.status === 'complete') setNotice('Saved data deleted.');
        if (result?.deleted) setNotice('Message deleted.');
      }
    } catch (error) {
      if (signal.aborted) return;
      if ((action === 'export' || action === 'export-result' || action === 'export-metrics') && error instanceof DOMException && error.name === 'AbortError') return;
      if (error instanceof InboxCommandRefused) {
        setNotice(error.message);
        return;
      }
      if (action === 'refresh') { lock(); return; }
      if (error instanceof Locked || action === 'lock' || action === 'unlock') lock();
      if (!(error instanceof Locked || error instanceof NoSavedMetrics) && ['more', 'metrics', 'results', 'open-result'].includes(action)) {
        unavailable = { missing: action === 'more' ? 'earlierMessages' : 'analytics', recovery: 'invalid', since: Date.now() };
        return;
      }
      setShownResult(null);
      setMetrics(null);
      if (error instanceof NoSavedMetrics) {
        setNotice('No saved metrics are available for this account.');
        return;
      }
      setPermission(error instanceof HelloRefused && error.permissionRequired);
      setNotice(error instanceof HelloRefused ? error.message : action === 'unlock'
        ? 'Saved data is still locked. Try your passkey again.'
        : error instanceof Locked ? 'Unlock your saved data again.' : 'The request did not finish. Open your saved data again to check it.');
    } finally {
      if (current.current === controller) {
        current.current = null; setBusy(false); setWaiting(unavailable);
        const next = pending.current;
        pending.current = null;
        next?.();
      }
    }
  }

  usePasskeyOpen(nativeEntryReady && nativePresentation && !busy && !session,
    () => { void act('unlock', undefined, true); });

  const lockButton = <Button disabled={busy && !waiting} onClick={() => {
    current.current?.abort();
    current.current = null;
    setWaiting('');
    void act('lock');
  }}>Lock saved data</Button>;

  return <OnboardingWorkspace>
    <Paper variant="outlined" sx={{ p: { xs: 2, sm: 4 } }}>
      <Stack spacing={2}>
        <Stack direction="row" sx={{ alignItems: 'center' }}>
          <Typography component="h1" variant="h4">Saved data</Typography>
          <ReadSign failure={failure} retained={retained} />
        </Stack>
        <Box data-reserved-region="saved-data-status" sx={{ minHeight: 44 }}>
          {failure ? <Missing failure={failure}>{!retained && <ReadShape kind="text" width="75%" />}</Missing>
            : <Typography role="status">{typeof waiting === 'string' && waiting}</Typography>}
        </Box>
        {archive?.deletion_pending ? <>
          <Typography role="status">Deleting saved data…</Typography>
          {lockButton}
        </> : archive ? <>
          <Typography component="h2" variant="h6">Saved messages</Typography>
          {archive.messages.length ? <List aria-label="Saved messages">
            {archive.messages.map(message => <ListItem key={message.id} disableGutters sx={{ flexDirection: { xs: 'column', sm: 'row' }, alignItems: { xs: 'stretch', sm: 'center' } }}>
              <ListItemText primary={message.text || 'Message without text'}
                secondary={<>{formatMessageTime(message.sent_at)}{message.stored_version_kept === true && <StoredVersionNote />}</>}
                sx={{ overflowWrap: 'anywhere', whiteSpace: 'pre-wrap' }} />
              <Button color="error" disabled={busy} onClick={() => setConfirming({ message: message.id })}>Delete message</Button>
            </ListItem>)}
          </List> : <Typography>No saved messages.</Typography>}
          {archive.next && <Button disabled={busy} onClick={() => void act('more')}>Show more messages</Button>}
          <Typography component="h2" variant="h6">Saved analysis</Typography>
          <Stack direction={{ xs: 'column', sm: 'row' }} spacing={1}>
            <Button disabled={busy} onClick={() => void act('metrics')}>View saved metrics</Button>
            <Button disabled={busy} onClick={() => void act('export-metrics')}>Export saved metrics</Button>
          </Stack>
          {metrics && <Stack role="region" aria-label="Saved metrics">
            <Typography>Conversations: {metrics.creator_metrics.conversation_count}</Typography>
            <Typography>Messages: {metrics.creator_metrics.message_count}</Typography>
            <Typography>Received: {metrics.creator_metrics.inbound_message_count}</Typography>
            <Typography>Sent: {metrics.creator_metrics.outbound_message_count}</Typography>
          </Stack>}
          {results?.items.map(item => <Stack key={item.contribution_id} direction="row" spacing={1} sx={{ alignItems: 'center', flexWrap: 'wrap' }}>
            <Typography sx={{ overflowWrap: 'anywhere' }}>{item.kind} · {item.contribution_id}</Typography>
            <Button disabled={busy} onClick={() => void act('open-result', item)}>View result</Button>
            <Button disabled={busy} onClick={() => void act('export-result', item)}>Export result</Button>
          </Stack>)}
          {results && !results.items.length && <Typography>No saved text analysis results.</Typography>}
          {(!results || results.next) && <Button disabled={busy} onClick={() => void act('results')}>
            {results ? 'Show more results' : 'Show saved results'}</Button>}
          {shownResult && <Typography component="pre" aria-label="Saved analysis result"
            sx={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{shownResult}</Typography>}
          <Stack direction={{ xs: 'column', sm: 'row' }} useFlexGap sx={{ flexWrap: 'wrap', gap: 1 }}>
            <Button variant="outlined" disabled={busy} onClick={() => void act('export')}>Export saved data</Button>
            <Button color="error" disabled={busy}
              onClick={() => setConfirming('all')}>Delete saved data</Button>
            {lockButton}
          </Stack>
        </> : session ? <>
          <Typography role="status" sx={{ py: 1, visibility: waiting ? 'hidden' : undefined }}>Opening your saved data…</Typography>
        </> : <>
          <Typography>Use your passkey to open your saved messages and analysis on this computer.</Typography>
          <Button variant="contained" disabled={busy || Boolean(failure)} onClick={() => void act('unlock')}>
            {busy ? 'Waiting for your passkey…' : 'Unlock saved data'}
          </Button>
          {permission && nativePresentation && !busy && <Button onClick={() => void openPasskeySettings()}>Open Windows settings</Button>}
        </>}
        {notice && <Typography role="status">{notice}</Typography>}
        <Link href="/">Back to the dashboard</Link>
      </Stack>
    </Paper>
    <Dialog open={!!confirming} onClose={() => setConfirming(null)} aria-labelledby="saved-delete-title">
      <DialogTitle id="saved-delete-title">{confirming === 'all' ? 'Delete all saved data?' : 'Delete this message?'}</DialogTitle>
      <DialogContent>{confirming === 'all'
        ? 'This deletes all stored messages for this account on this computer and removes the analysis that uses them. This can’t be undone.'
        : 'This removes the message and the saved analysis that uses it. This can’t be undone.'}</DialogContent>
      <DialogActions>
        <Button onClick={() => setConfirming(null)}>Cancel</Button>
        <Button color="error" onClick={() => void act('delete')}>{confirming === 'all' ? 'Delete all' : 'Delete message'}</Button>
      </DialogActions>
    </Dialog>
  </OnboardingWorkspace>;
}
