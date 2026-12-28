import { Box, Button, ButtonBase, Divider, LinearProgress, Paper, Stack, Typography } from '@mui/material';
import { useEffect, useRef, useState } from 'react';

import type { ReportProgress } from './reportProgressPresentation';
import { subjectKey } from '../../analytics/literalsContract';
import { readEarlier, type MentionEvidence, type RecurringMentionsClient, type RecurringReport, type RecurringRow } from '../../analytics/recurringMentions';
import { interaction } from '../../theme/createTheme';
import { markedPreview, messagePreview } from '../../utils/sanitizeMessageHtml';
import { StoredVersionNote } from '../ui/StoredVersionNote';

const n = new Intl.NumberFormat().format;
const day = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short' });
const time = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
const target = { '&.Mui-focusVisible': { outline: '2px solid currentColor', outlineOffset: '-3px' } };

export function ReportStatus({ progress, report, live }: { live: 'off' | 'polite'; progress?: ReportProgress; report: RecurringReport | null }) {
  const c = report?.coverage;
  const period = report?.requested_window;
  const read = c ? c.complete_messages + c.partial_messages : 0;
  const missed = c ? c.failed_messages + c.uncertain_messages + c.unsupported_messages : 0;
  const coverage = c && period && <>{n(read)} {read === 1 ? 'message' : 'messages'}, {day.format(new Date(period.start!))} to {day.format(new Date(period.end!))}</>;
  return <Stack role={progress ? 'status' : undefined} aria-live={progress ? live : undefined} spacing={0.75} sx={{ minWidth: 0, minHeight: 66, justifyContent: 'center', flex: 1 }}>
    {progress && <>
      <Typography sx={{ fontWeight: 600 }}>{progress.title}</Typography>
      {Boolean(progress.total) && <LinearProgress variant="determinate" aria-label="Report progress"
        value={100 * (progress.processed ?? 0) / progress.total!}
        sx={{ height: 6, borderRadius: 3, bgcolor: 'action.selected', '& .MuiLinearProgress-bar': { bgcolor: 'measurement.main' } }} />}
    </>}
    <Typography variant="body2" color="text.secondary">
      {!progress || progress.complete ? coverage : progress.detail ??
        [progress.total && n(progress.processed ?? 0) + ' of ' + n(progress.total), progress.estimate].filter(Boolean).join(' · ')}
    </Typography>
    {(!progress || progress.complete) && missed > 0 && <Typography variant="body2" color="text.secondary">{n(missed)} more couldn’t be read</Typography>}
  </Stack>;
}

export function Phrases({ report, shown, added, reveal, phone, searching, disabled, select }: {
  report: RecurringReport; shown: (string | null)[]; added: number; reveal(): void;
  phone: boolean; searching: boolean; disabled: boolean; select(row: RecurringRow): void;
}) {
  const latest = new Map(report.row_page.items.map(row => [subjectKey(row.literal_key), row]));
  return <Stack sx={{ minWidth: 0 }}>
    {shown.map((key, index) => {
      if (key === null) return <Button key="arrivals" variant="contained"
        sx={{ position: 'sticky', bottom: 16, alignSelf: 'center', my: 1 }} onClick={reveal}>
        Show {n(added)} new {added === 1 ? 'phrase' : 'phrases'}
      </Button>;
      const row = latest.get(key)!;
      const current = !phone && report.subject_id === row.subject_id;
      const tile = phone && index < 3 && !searching && !report.row_page.cursor;
      const strong = current || tile && !index;
      return <ButtonBase key={'phrase-' + key} data-result-key={key}
        disabled={disabled} aria-current={phone && report.subject_id === row.subject_id || undefined} aria-pressed={phone ? undefined : current} onClick={() => select(row)}
        sx={theme => ({ ...target, display: 'block', width: '100%', textAlign: 'left', px: 2,
          py: tile ? 2 : 1.5, minHeight: 56, borderRadius: strong || tile ? '16px' : 0,
          borderBottom: strong || tile ? 'none' : '1px solid', borderColor: 'divider', mb: tile ? 1 : 0,
          bgcolor: strong ? 'measurement.main' : tile ? 'color-mix(in oklch, ' + theme.vars.palette.measurement.main + (index === 1 ? ' 18%' : ' 9%') + ', transparent)' : undefined,
          color: strong ? 'measurement.contrastText' : 'text.primary',
          ...interaction({ backgroundColor: strong ? theme.vars.palette.measurement.dark : theme.vars.palette.action.hover }),
        })}>
        <Stack component="span" direction="row" spacing={1.5} sx={{ alignItems: 'baseline', justifyContent: 'space-between' }}>
          <Typography component="span" sx={{ fontWeight: 600, fontSize: tile ? [24, 20, 18][index] : 17, overflowWrap: 'anywhere' }}>{row.literal_key}</Typography>
          <Typography component="span" variant="body2" sx={{ whiteSpace: 'nowrap', color: strong ? 'inherit' : tile ? 'text.primary' : 'text.secondary' }}>{n(row.supporting_senders)} fans</Typography>
        </Stack>
        {phone && <Typography component="span" sx={{ mt: 0.5, display: '-webkit-box', WebkitLineClamp: tile ? 2 : 1,
          WebkitBoxOrient: 'vertical', overflow: 'hidden', overflowWrap: 'anywhere', color: strong ? 'inherit' : tile ? 'text.primary' : 'text.secondary' }}>
          {messagePreview(row.preview.text)}
        </Typography>}
      </ButtonBase>;
    })}
    {searching && !shown.some(Boolean) && <Typography>No matching phrases on this page.</Typography>}
  </Stack>;
}

type FanProps = {
  report: RecurringReport; client: RecurringMentionsClient; disabled: boolean;
  expanded: RecurringReport[];
  onExpand(speaker: string, pages: RecurringReport[]): void;
  onOpen(message: MentionEvidence, page: RecurringReport): void;
};

function Message({ item, page, disabled, onOpen }: Pick<FanProps, 'onOpen' | 'disabled'> & { item: MentionEvidence; page: RecurringReport }) {
  const { before, phrase, after } = markedPreview(item.text, item.browser_span);
  const ref = item.reference;
  return <ButtonBase data-result-key={ref.message_ref}
    disabled={disabled} onClick={() => onOpen(item, page)}
    sx={theme => ({ ...target, display: 'block', width: '100%', px: 2.5, py: 2, textAlign: 'left',
      ...interaction({ backgroundColor: theme.vars.palette.action.hover }), '& mark': { bgcolor: theme.vars.palette.communication.mark, color: 'inherit',
        fontWeight: 600, px: '3px', borderRadius: '5px', boxDecorationBreak: 'clone' } })}>
    <Stack component="span" direction="row" spacing={1} sx={{ justifyContent: 'space-between', alignItems: 'baseline' }}>
      <Typography component="span" noWrap sx={{ fontWeight: 600 }}>{item.conversation_title}</Typography>{' '}
      <Typography component="time" dateTime={ref.sent_at} variant="body2" sx={{ flexShrink: 0, color: 'text.secondary', fontWeight: 400 }}>{time.format(new Date(ref.sent_at))}</Typography>
    </Stack>
    <Typography component="span" sx={{ display: 'block', mt: 0.5, overflowWrap: 'anywhere' }}>{before}{phrase && <mark>{phrase}</mark>}{after}</Typography>
    {item.stored_version_kept && <StoredVersionNote />}
  </ButtonBase>;
}

function Fan({ item, report, client, disabled, onOpen, expanded, onExpand }: FanProps & { item: MentionEvidence }) {
  const earlier = expanded.filter(page => page.speaker_ref === item.speaker_ref);
  const [status, setStatus] = useState<'idle' | 'loading' | 'error'>('idle');
  const controller = useRef<AbortController | null>(null);
  useEffect(() => () => controller.current?.abort(), []);
  async function expand() {
    const read = new AbortController();
    controller.current = read;
    setStatus('loading');
    try {
      const page = await readEarlier(client, report, item, read.signal, earlier.at(-1)?.evidence_page.next_cursor);
      onExpand(item.speaker_ref, [...earlier, page]);
      setStatus('idle');
    } catch { if (!read.signal.aborted) setStatus('error'); }
  }
  return <Box>
    <Message item={item} page={report} disabled={disabled} onOpen={onOpen} />
    {earlier.map(page => page.evidence_page.items.map(message =>
      <Message key={message.reference.message_ref} item={message} page={page} disabled={disabled} onOpen={onOpen} />))}
    {item.additional_messages > 0 && <Button size="small" sx={{ ml: 1.5, mb: 1, mt: -1 }} disabled={disabled || status === 'loading'}
      aria-expanded={Boolean(earlier.length)} onClick={() => earlier.length && !earlier.at(-1)?.evidence_page.has_more ? onExpand(item.speaker_ref, []) : void expand()}>
      {status === 'loading' ? 'Loading…' : status === 'error' ? 'Couldn’t load messages. Try again' : earlier.length
        ? earlier.at(-1)?.evidence_page.has_more ? 'Show more' : 'Show less' : n(item.additional_messages) + ' more from this fan'}
    </Button>}
  </Box>;
}

export function Fans(props: FanProps) {
  return <Stack component={Paper} divider={<Divider />} sx={{ borderRadius: '16px', overflow: 'hidden', minWidth: 0 }}>
    {props.report.evidence_page.items.map(item => <Fan key={item.speaker_ref} item={item} {...props} />)}
  </Stack>;
}
