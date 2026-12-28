import { Paper, Stack, styled, Typography } from '@mui/material';

import { formatTimestamp, messageTime } from './inboxModel';
import { MessageTone } from './MessageTone';
import type { MessageView } from '../../protocol';
import { componentTokens } from '../../theme';
import { messagePreview, sanitizeMessageHtml } from '../../utils/sanitizeMessageHtml';
import { StoredVersionNote } from '../ui/StoredVersionNote';

const BubbleRow = styled('li', {
  shouldForwardProp: (property) => property !== 'messageDirection',
})<{ messageDirection: MessageView['direction'] }>(({ messageDirection, theme }) => ({
  display: 'flex',
  justifyContent: messageDirection === 'outbound' ? 'flex-end' : 'flex-start',
  paddingInline: theme.spacing(1),
  width: '100%',
}));

const BubbleSurface = styled(Paper, {
  shouldForwardProp: (property) => property !== 'messageDirection',
})<{ messageDirection: MessageView['direction'] }>(({ messageDirection, theme }) => ({
  backgroundColor:
    messageDirection === 'outbound'
      ? theme.vars.palette.communication.outgoingSurface
      : theme.vars.palette.communication.incomingSurface,
  border:
    '1px solid ' +
    (messageDirection === 'outbound'
      ? theme.vars.palette.communication.outgoingBorder
      : theme.vars.palette.communication.incomingBorder),
  borderRadius: componentTokens.inbox.bubbleRadius,
  boxShadow: 'none',
  color: theme.vars.palette.text.primary,
  maxWidth:
    'min(' +
    componentTokens.inbox.bubbleMaxWidth +
    ', ' +
    componentTokens.inbox.bubbleWidth +
    ')',
  overflowWrap: 'anywhere',
  padding: theme.spacing(1.5, 2),
}));

const BubbleMetadata = styled(Stack)(({ theme }) => ({
  alignItems: 'center',
  color: theme.vars.palette.text.muted,
  flexDirection: 'row',
  gap: theme.spacing(1),
  justifyContent: 'flex-end',
  marginTop: theme.spacing(0.75),
}));

/** The message that was opened from somewhere else, with the words that led to it. */
export interface MarkedMessage {
  messageId: string;
  words: string;
  span: { start: number; end: number } | null;
}

interface MessageBubbleProps {
  message: MessageView;
  marked?: MarkedMessage | null;
  groupedByDay?: boolean;
  replyTo?: { author: string; text: string };
}

export function MessageBubble({ message, marked, groupedByDay, replyTo }: MessageBubbleProps) {
  const directionLabel = message.direction === 'outbound' ? 'Outbound message' : 'Inbound message';
  const span = marked?.span && message.text.slice(marked.span.start, marked.span.end) === marked.words ? marked.span : null;

  return (
    <BubbleRow data-message-id={message.message_id} messageDirection={message.direction} tabIndex={marked ? -1 : undefined}
      aria-current={groupedByDay && marked ? 'true' : undefined}
      sx={{ '&:focus': { outline: 'none' } }}>
      <BubbleSurface
        role="article"
        messageDirection={message.direction}
        aria-label={directionLabel}
        sx={theme => ({
          ...(marked && { boxShadow: '0 0 0 2px ' + theme.vars.palette.measurement.main }),
          ...(groupedByDay && { maxWidth: '80%' }),
        })}
      >
        {replyTo && <Stack component="blockquote" sx={theme => ({
          m: 0, mb: 1.25, px: 1.5, py: 1, borderRadius: '10px',
          bgcolor: message.direction === 'outbound'
            ? theme.vars.palette.communication.incomingSurface : theme.vars.palette.communication.outgoingSurface,
        })}>
          <Typography variant="caption" sx={{ fontWeight: 600 }} noWrap>{replyTo.author}</Typography>
          <Typography variant="body2" color="text.secondary" noWrap>{messagePreview(replyTo.text)}</Typography>
        </Stack>}
        <Typography
          component="p"
          variant="body1"
          sx={theme => ({
            margin: 0,
            whiteSpace: 'pre-wrap',
            '& p': { margin: 0 },
            '& p + p': { marginTop: '0.5em' },
            '& ul, & ol': { margin: '0.25em 0', paddingInlineStart: '1.25em' },
            '& a': {
              color: 'inherit',
              textDecoration: 'underline',
              wordBreak: 'break-word',
            },
            '& mark': { color: 'inherit', fontWeight: 600,
              backgroundColor: groupedByDay ? 'color-mix(in oklch, ' + theme.vars.palette.measurement.main + ' 22%, transparent)' : 'none' },
          })}
          // Message text is untrusted platform content; sanitizeMessageHtml() runs
          // it through a strict allowlist before it ever reaches the DOM.
          dangerouslySetInnerHTML={{ __html: sanitizeMessageHtml(message.text, span) }}
        />
        {message.stored_version_kept && <StoredVersionNote />}
        <BubbleMetadata>
          <MessageTone sentiment={message.sentiment} />
          <Typography
            component="time"
            dateTime={message.sent_at}
            variant="caption"
            sx={{ color: 'inherit' }}
          >
            {groupedByDay ? messageTime(new Date(message.sent_at)) : formatTimestamp(message.sent_at)}
          </Typography>
        </BubbleMetadata>
      </BubbleSurface>
    </BubbleRow>
  );
}
