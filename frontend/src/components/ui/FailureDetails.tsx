import ContentCopyRounded from '@mui/icons-material/ContentCopyRounded';
import { Box, Button, Typography } from '@mui/material';
import { useEffect, useState } from 'react';

import { VisuallyHidden } from './VisuallyHidden';
import { desktopDetails } from '../../services/desktopWindow';
import { causeOf } from '../../services/startupCopy';
import type { MissingPart } from '../../utils/failure';
import { formatTimestamp } from '../inbox/inboxModel';

// Only these names reach the details, never what a page shows in its title.
const pages: Partial<Record<string, string>> = { '': 'Dashboard', inbox: 'Inbox', analytics: 'Analytics', 'graph-explorer': 'Analytics', settings: 'Settings', account: 'Account' };
const utc = (time: number) => `${new Date(time).toISOString().slice(0, 16).replace('T', ' ')} UTC`;

/** What is known about something that isn't here: for the creator to read, and to copy for a search or a report. */
export function FailureDetails({ title, missing }: { title?: string; missing: MissingPart }) {
  const { next, answer, part, raised } = missing;
  const [opened] = useState(Date.now);
  const since = missing.since != null && Number.isFinite(missing.since) ? missing.since : opened;
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!next) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [next]);
  // The version that Windows shows, and the last failures of the app. Only its own window has them.
  const [app, setApp] = useState<Awaited<ReturnType<typeof desktopDetails>>>(null);
  useEffect(() => {
    let shown = true;
    void desktopDetails().then(details => { if (shown) setApp(details); });
    return () => { shown = false; };
  }, []);
  const entries = app?.entries ?? [];
  const { code, cause } = causeOf(answer);
  const where = [...new Set([pages[location.pathname.split('/')[1]!], part])].filter(Boolean).join(', ');
  const seconds = next ? Math.ceil((next - now) / 1000) : 0;
  const when = formatTimestamp(new Date(since).toISOString(), new Date(now));
  const due = seconds > 0 ? ' Next try in ' + seconds + ' s.' : '';
  const [copied, setCopied] = useState<'done' | { refused: string } | null>(null);
  useEffect(() => {
    if (copied !== 'done') return;
    const timer = setTimeout(() => setCopied(null), 2000);
    return () => clearTimeout(timer);
  }, [copied]);
  const copy = async () => {
    const text = [`Conversation Analytics: ${[code, raised].filter(Boolean).join(' ')}`, cause, where && `Where: ${where}`, `Since: ${utc(since)}`,
      `Copied: ${utc(Date.now())}`, app && `Version: ${app.version}`, ...(entries.length ? ['Last entries:', ...entries] : [])].filter(Boolean).join('\n');
    try {
      await navigator.clipboard.writeText(text);
      setCopied('done');
    } catch { setCopied({ refused: text }); }
  };

  return <>
    <Box>
      {title && <Typography variant="subtitle2">{title}</Typography>}
      <Typography variant="body2" sx={{ color: 'text.secondary' }}>{cause}{due}</Typography>
    </Box>
    <Box sx={{ display: 'flex', alignItems: 'center', gap: .5, mt: 1.5, pt: 0.5, borderTop: 1, borderColor: 'divider' }}>
      <Typography variant="caption" sx={{ flex: 1, color: 'text.secondary', overflowWrap: 'anywhere' }}>
        {[code, when, ...(app ? ['version ' + app.version] : [])].join(' · ')}
      </Typography>
      {(!copied || copied === 'done') && <Button aria-label={copied ? 'Copied' : 'Copy details'} size="small"
        sx={{ display: 'inline-grid', minHeight: 44, minWidth: 56, px: 0, '& > span': { gridArea: '1 / 1' } }} onClick={() => void copy()}>
        <Box component="span" sx={{ display: 'flex', alignItems: 'center', gap: .75, visibility: copied ? 'hidden' : undefined }}>
          <ContentCopyRounded sx={{ fontSize: 14 }} />Copy
        </Box>
        <Box component="span" sx={{ visibility: copied ? undefined : 'hidden' }}>Copied</Box>
      </Button>}
    </Box>
    {entries.length > 0 && <Typography component="pre" variant="caption" tabIndex={0}
      sx={{ m: 0, mb: 1.5, maxHeight: 120, overflowY: 'auto', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', color: 'text.secondary' }}>{entries.join('\n')}</Typography>}
    {copied && copied !== 'done' &&
      <Typography component="pre" variant="body2" tabIndex={0} ref={selectText}
        sx={{ m: 0, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{copied.refused}</Typography>}
    <VisuallyHidden role="status">{copied === 'done' ? 'Copied' : null}</VisuallyHidden>
  </>;
}

function selectText(node: HTMLElement | null) {
  if (node) getSelection()?.selectAllChildren(node);
}
