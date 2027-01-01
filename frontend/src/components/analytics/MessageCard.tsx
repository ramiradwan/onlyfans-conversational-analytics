import CloseRounded from '@mui/icons-material/CloseRounded';
import { Box, Button, Dialog, DialogContent, type DialogProps, Divider, IconButton, Stack, Typography } from '@mui/material';
import { Fragment, useId, useLayoutEffect, useRef } from 'react';
import { Link, useInRouterContext } from 'react-router-dom';

import type { EvidenceContext } from '../../analytics/questionContract';
import { useInterrupted } from '../../hooks/useInterrupted';
import { useReportExpiry } from '../../hooks/useReportExpiry';
import { useSavedResults } from '../../hooks/useStartupMessage';
import { asFailure, startingLine, type Failure } from '../../services/startupCopy';
import { MessageBubble } from '../inbox/MessageBubble';
import { Missing, ReadSign } from '../ui/Missing';
import { ReadShape } from '../ui/ReadShape';
import { StartupStatus, WaitingWords } from '../ui/StartupStatus';

const opening = 'Opening message…';

function Messages({ source }: { source: EvidenceContext }) {
  const { items, anchor_index, reply_to, conversation_title } = source;
  const original = typeof reply_to === 'number' ? items[reply_to] : reply_to;
  const older = original && typeof reply_to !== 'number';
  const visible = older ? [original, ...items] : items;
  const day = new Intl.DateTimeFormat('en-GB', { weekday: 'long', day: 'numeric', month: 'long' });
  const now = new Date();
  const dates = visible.map(item => {
    const date = new Date(item.reference.sent_at);
    return day.format(date) + (date.getFullYear() === now.getFullYear() ? '' : ' ' + date.getFullYear());
  });
  const list = useRef<HTMLOListElement>(null);
  // Position only this scroll area. If the message is taller than the card, show the matching words.
  useLayoutEffect(() => {
    const pane = list.current?.parentElement;
    const row = list.current?.querySelector<HTMLElement>('[aria-current="true"]');
    if (!pane || !row) return;
    const tall = row.getBoundingClientRect().height > pane.clientHeight;
    const target = tall ? row.querySelector('mark') ?? row : row;
    const offset = Math.max(0, (pane.clientHeight - target.getBoundingClientRect().height) / 2);
    pane.scrollTop += target.getBoundingClientRect().top - pane.getBoundingClientRect().top - offset;
  }, [source.reference.message_ref]);

  return <Stack ref={list} component="ol" sx={{ listStyle: 'none', m: 'auto 0', p: 0, gap: 1.5 }}>
    {visible.map((item, index) => {
      const { reference, text, direction, browser_span: span, stored_version_kept } = item;
      const anchor = item === items[anchor_index];
      const messageId = reference.message_ref;
      return <Fragment key={messageId}>
        {older && index === 1 && <Typography component="li" aria-label="Gap in messages" align="center" color="text.secondary">•••</Typography>}
        {dates[index] !== dates[index - 1] && <Box component="li" sx={{ px: 1, py: 0.75 }}>
          <Divider sx={{ color: 'text.secondary', fontSize: '0.8125rem' }}>{dates[index]}</Divider>
        </Box>}
        <MessageBubble groupedByDay message={{ message_id: messageId, sent_at: reference.sent_at, direction,
          text: text || 'This message has no text.', stored_version_kept, sentiment: 'unknown' }}
          marked={anchor ? { messageId, span, words: span ? text.slice(span.start, span.end) : '' } : null}
          replyTo={anchor && original ? { author: original.direction === 'outbound' ? 'You' : conversation_title,
            text: original.text || 'This message has no text.' } : undefined} />
      </Fragment>;
    })}
    {items.length === 1 && <Typography component="li" color="text.secondary" align="center" variant="body2" sx={{ mt: 1 }}>
      The messages around this one aren’t available.
    </Typography>}
  </Stack>;
}

interface Props {
  state: { source: EvidenceContext | null; sourceLoading: boolean; sourceFailure: Failure | null; };
  actions: { closeSource(): void; restoreFocus?(): void };
  origin?: 'report' | 'topics' | 'questions' | 'preview';
}

export function MessageCard({ state, actions, origin = 'report' }: Props) {
  const id = useId();
  const { sourceLoading, sourceFailure } = state;
  const surface = origin === 'preview' ? 'analytics' : origin;
  const { startup, renewing } = useSavedResults(surface, Boolean(state.source), sourceLoading);
  const interrupted = useInterrupted();
  const routed = useInRouterContext();
  useReportExpiry(state.source?.expires_at, actions.closeSource);
  const expired = state.source && Date.parse(state.source.expires_at) <= Date.now();
  const source = startup || renewing || expired ? null : state.source;
  const href = source && '/inbox?' + new URLSearchParams({
    conversation: source.location.conversation_id, message: source.location.message_id,
  });

  const frame: DialogProps = {
    open: !expired && (sourceLoading || state.source !== null || Boolean(sourceFailure)),
    onClose: actions.closeSource,
    onTransitionExited: actions.restoreFocus,
    'aria-labelledby': id,
    slotProps: {
      container: { sx: { alignItems: { xs: 'end', sm: 'center' } } },
      paper: { sx: { m: 0, width: '100%', maxWidth: 600, height: 660, maxHeight: 'calc(100% - 56px)',
        borderRadius: '20px', '@media (max-width: 599px)': { height: 'calc(100% - 56px)', borderRadius: '20px 20px 0 0' } } },
    },
  };
  const missing = asFailure(startup) ?? sourceFailure;
  const content = <>
    <Stack direction="row" sx={{ alignItems: 'center', minHeight: 64, flexShrink: 0, pl: { xs: 2, sm: 3 }, pr: 1.5, gap: 1 }}>
      <Typography id={id} component="h2" aria-label={source ? undefined : 'Saved message'} noWrap sx={{ flex: 1, fontSize: '1.125rem', fontWeight: 600 }}>
        {source?.conversation_title ?? 'Saved message'}
      </Typography>
      <ReadSign failure={missing} />
      {href && (routed ? <Button component={Link} to={href} disabled={interrupted}>Open chat</Button>
        : <Button href={href} disabled={interrupted}>Open chat</Button>)}
      <IconButton onClick={actions.closeSource} aria-label="Close"><CloseRounded fontSize="small" /></IconButton>
    </Stack>
    <DialogContent dividers role={source ? 'region' : undefined} aria-label={source ? 'Messages' : undefined} tabIndex={source ? 0 : undefined}
      sx={{ bgcolor: 'background.default', display: 'flex', flexDirection: 'column', borderBottom: 0,
        px: { xs: 1, sm: 2 }, py: 2 }}>
      {source ? <Messages source={source} /> : <Missing failure={missing} sx={{ flex: 1, '& > p': { px: 1 } }}>
        <Stack sx={{ height: '100%', justifyContent: 'center', alignItems: 'center', color: 'text.secondary' }}>
          <ReadShape kind="message" height={100} width="70%" lines={[91, 58]} />
          <ReadShape kind="message" height={76} width="56%" outgoing step={1} lines={[82]} />
          {!missing && (renewing ? <WaitingWords renewing>{opening}</WaitingWords>
            : <StartupStatus message={typeof startup === 'string' && startup !== startingLine[surface] ? startup : opening} />)}
        </Stack>
      </Missing>}
    </DialogContent>
  </>;
  return origin === 'questions' ? <Dialog {...frame} data-journey-state="questions.source">{content}</Dialog>
    : <Dialog {...frame} data-journey-state="findings.source">{content}</Dialog>;
}
