import ErrorOutlineRounded from '@mui/icons-material/ErrorOutlineRounded';
import KeyboardArrowDownRounded from '@mui/icons-material/KeyboardArrowDownRounded';
import {
  Box,
  Button,
  Paper,
  Stack,
  styled,
  Typography,
} from '@mui/material';
import { Fragment, type ReactNode, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';

import { heldText } from './heldText';
import {
  formatMessageDateHeading,
  getConversationTitle,
  messageCalendarKey,
  sortMessages,
} from './inboxModel';
import { MessageBubble, type MarkedMessage } from './MessageBubble';
import { PaneHeader } from './PaneHeader';
import { useInterrupted } from '../../hooks/useInterrupted';
import { useOutdated } from '../../hooks/useStartupMessage';
import type { ConversationRecord } from '../../protocol';
import type { ConversationMessageState } from '../../store/transportStore';
import { componentTokens } from '../../theme';
import { StatusChip } from '../ui';
import { LoadingCaption } from '../ui/Skeletons';
import { WaitingWords } from '../ui/StartupStatus';

export const MAX_RENDERED_MESSAGES = 160;
const WINDOW_SHIFT = 80;
const NEAR_END = 48;
const distanceFromEnd = (stream: HTMLElement) => stream.scrollHeight - stream.scrollTop - stream.clientHeight;
const messagesIn = (stream: HTMLElement) => [...stream.querySelectorAll<HTMLElement>('[data-message-id]')];
const offsetIn = (stream: HTMLElement, message: HTMLElement) => message.getBoundingClientRect().top - stream.getBoundingClientRect().top;

const Pane = styled(Paper)(({ theme }) => ({
  backgroundColor: theme.vars.palette.background.default,
  display: 'grid',
  gridColumn: 'chat',
  gridRow: '1',
  gridTemplateColumns: 'minmax(0, 1fr)',
  gridTemplateRows: 'auto minmax(0, 1fr)',
  minHeight: 0,
  overflow: 'hidden',
  ...theme.effects.cardBorder(theme),
}));

const Stream = styled(Box)(({ theme }) => ({
  minHeight: 0,
  overflowY: 'auto',
  padding: theme.spacing(2),
}));

const MessagesList = styled('ol')(({ theme }) => ({
  alignContent: 'start',
  display: 'grid',
  gap: theme.spacing(1.5),
  listStyle: 'none',
  margin: '0 auto',
  maxWidth: `calc(${componentTokens.inbox.bubbleMaxWidth} + ${theme.spacing(12)})`,
  minHeight: '100%',
  padding: 0,
  width: '100%',
}));

const CenteredState = styled(Box)(({ theme }) => ({
  alignItems: 'center',
  color: theme.vars.palette.text.secondary,
  display: 'flex',
  flexDirection: 'column',
  gap: theme.spacing(1),
  height: '100%',
  justifyContent: 'center',
  padding: theme.spacing(3),
  textAlign: 'center',
}));

const DateSeparator = styled('li')(({ theme }) => ({
  alignItems: 'center',
  color: theme.vars.palette.text.secondary,
  display: 'flex',
  gap: theme.spacing(1.5),
  padding: theme.spacing(0.75, 0),
  '&::before, &::after': {
    backgroundColor: theme.vars.palette.divider,
    content: '""',
    flex: 1,
    height: 1,
  },
}));

const LiveStatus = styled('span')({
  clip: 'rect(0 0 0 0)',
  clipPath: 'inset(50%)',
  height: 1,
  overflow: 'hidden',
  position: 'absolute',
  whiteSpace: 'nowrap',
  width: 1,
});

// The bubbles stay without their text. `:where` lets the view hide them as well while the inbox starts.
const heldMessages = { ...heldText, '& :where([role=article])': { visibility: 'visible' } } as const;

interface MessageStreamPaneProps {
  /** Stands before the name where the chat has the window to itself. */
  back?: ReactNode;
  fanControl?: ReactNode;
  /** The fan card is joined to the lower edge. */
  cardBelow?: boolean;
  conversation: ConversationRecord | null;
  isLoading: boolean;
  isOnline: boolean;
  messageState: ConversationMessageState | null;
  marked?: MarkedMessage | null;
  onVisible?(conversationId: string, messageId?: string, pixelOffset?: number): void;
  onLoadOlder(): void;
  onReloadLatest(): void;
  onRetry(): void;
  onLatest?(): void;
}

interface PendingAnchor {
  messageId: string | null;
  pixelOffset: number;
}

export function MessageStreamPane({
  back,
  fanControl,
  cardBelow = false,
  conversation,
  isLoading,
  isOnline,
  messageState,
  marked,
  onVisible,
  onLoadOlder,
  onReloadLatest,
  onRetry,
  onLatest,
}: MessageStreamPaneProps) {
  const streamRef = useRef<HTMLDivElement>(null);
  const endOfStream = useRef<HTMLLIElement>(null);
  const pendingAnchor = useRef<PendingAnchor | null>(null);
  const restored = useRef<ConversationMessageState['reading']>(undefined);
  const nearBottom = useRef(true);
  // Where the creator is: a message and its offset in the view, or without a message the distance from the end.
  const place = useRef<PendingAnchor>({ messageId: null, pixelOffset: 0 });
  // The width at the last change of size, and the scroll position it left until the creator scrolls.
  const settled = useRef<{ width: number; scrollTop: number | null }>(null);
  // From the first event of a scroll until the browser says that it has ended. Meanwhile, only the creator moves the chat.
  const scrolling = useRef(false);
  const [away, setAway] = useState(false);
  const shown = useRef<{ conversationId: string | null; last: string | null; moving?: boolean }>({ conversationId: null, last: null });
  const loadOlderButton = useRef<HTMLButtonElement>(null);
  const historyBoundary = useRef<HTMLElement>(null);
  const restoreBoundaryFocus = useRef(false);
  const [requestedStart, setWindowStart] = useState(0);
  const conversationId = conversation?.conversation_id ?? null;
  const messages = useMemo(
    () => sortMessages(messageState?.items ?? []),
    [messageState?.items],
  );
  const windowStart = Math.min(requestedStart, Math.max(0, messages.length - MAX_RENDERED_MESSAGES));
  const windowEnd = Math.min(messages.length, windowStart + MAX_RENDERED_MESSAGES);
  const renderedMessages = messages.slice(windowStart, windowEnd);

  useEffect(() => {
    setWindowStart(Math.max(0, messages.length - MAX_RENDERED_MESSAGES));
    pendingAnchor.current = null;
  }, [conversationId]);

  useLayoutEffect(() => {
    const reading = messageState?.reading;
    const anchor = pendingAnchor.current ?? (reading !== restored.current ? reading : undefined);
    const stream = streamRef.current;
    if (!anchor || stream === null) return;
    const anchorIndex =
      anchor.messageId === null
        ? -1
        : messages.findIndex(({ message_id }) => message_id === anchor.messageId);
    const anchorElement = messagesIn(stream).find((element) => element.dataset.messageId === anchor.messageId);
    if (anchor.messageId !== null && anchorElement === undefined && anchorIndex >= 0) {
      const nextStart = Math.max(0, anchorIndex - WINDOW_SHIFT);
      if (nextStart !== windowStart) setWindowStart(nextStart);
      return;
    }
    if (anchorElement) {
      restored.current = reading;
      nearBottom.current = false;
      place.current = anchor;
      stream.scrollTop += offsetIn(stream, anchorElement) - anchor.pixelOffset;
      setAway(distanceFromEnd(stream) >= NEAR_END);
      // Without a column for the card, the button that led here is gone with it.
      const { activeElement } = document;
      if (reading && anchor === reading && marked?.messageId === reading.messageId && (activeElement === document.body || activeElement?.closest('[hidden]'))) {
        anchorElement.focus({ preventScroll: true });
      }
    }
    pendingAnchor.current = null;
  }, [messages, windowStart, messageState?.reading]);

  useLayoutEffect(() => {
    const last = isLoading ? null : messages.at(-1)?.message_id ?? null;
    const saved = messageState?.reading;
    // A chat opens at its newest message unless it has a saved place, and goes there when the place it was moving to is gone.
    const opened = last !== null && (shown.current.last === null || shown.current.conversationId !== conversationId || shown.current.moving && !saved);
    if (opened) nearBottom.current = !saved;
    const target = endOfStream.current;
    if (last !== null && (opened || shown.current.last !== last) && pendingAnchor.current === null && nearBottom.current
      && typeof target?.scrollIntoView === 'function') {
      target.scrollIntoView({ block: 'end' });
      place.current = { messageId: null, pixelOffset: streamRef.current ? distanceFromEnd(streamRef.current) : 0 };
    }
    shown.current = { conversationId, last, moving: Boolean(saved && !messageState?.projection) };
  }, [messages, conversationId, isLoading, messageState?.reading]);

  // Text wraps anew when the chat gets another width, so a scroll position isn't a place. This is the one rule for every
  // cause: the fan card and the window.
  const settle = useCallback((stream: HTMLElement) => {
    const width = stream.clientWidth;
    // A hidden chat doesn't say that its scroll has ended.
    if (width === 0) scrolling.current = false;
    if (!scrolling.current) {
      const { messageId, pixelOffset } = place.current;
      const message = messageId === null ? undefined : messagesIn(stream).find((element) => element.dataset.messageId === messageId);
      if (message) stream.scrollTop += offsetIn(stream, message) - pixelOffset;
      else if (messageId === null) stream.scrollTop += distanceFromEnd(stream) - pixelOffset;
    }
    settled.current = { width, scrollTop: scrolling.current ? null : stream.scrollTop };
    if (width === 0) return;
    nearBottom.current = distanceFromEnd(stream) < NEAR_END;
    setAway(!nearBottom.current);
  }, []);

  useLayoutEffect(() => {
    const stream = streamRef.current;
    if (stream === null || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => settle(stream));
    observer.observe(stream);
    return () => observer.disconnect();
  }, [settle]);

  // The observer runs at the end of the frame. When the page itself changes the width, no scroll of the creator comes in between.
  useLayoutEffect(() => {
    const stream = streamRef.current;
    if (stream && settled.current && settled.current.width !== stream.clientWidth) settle(stream);
  });

  const captureAnchor = useCallback((hold = true) => {
    const stream = streamRef.current;
    const { top: streamTop, bottom: streamBottom } = stream?.getBoundingClientRect() ?? { top: 0, bottom: 0 };
    const rendered = stream ? messagesIn(stream) : [];
    // The first message that begins in the view. One that is cut at the top also changes its height above the view.
    const visible = rendered.find((element) => {
      const { top } = element.getBoundingClientRect();
      return top >= streamTop && top < streamBottom;
    }) ?? rendered.find((element) => element.getBoundingClientRect().bottom > streamTop);
    const pixelOffset = visible ? visible.getBoundingClientRect().top - streamTop : 0;
    // A creator at the newest message follows it and has no place to restore.
    const following = nearBottom.current && windowEnd === messages.length && !messageState?.hasNewerUncachedItems;
    if (conversationId && following) onVisible?.(conversationId);
    else if (conversationId && visible?.dataset.messageId) onVisible?.(conversationId, visible.dataset.messageId, pixelOffset);
    if (following && stream) place.current = { messageId: null, pixelOffset: distanceFromEnd(stream) };
    else if (visible?.dataset.messageId) place.current = { messageId: visible.dataset.messageId, pixelOffset };
    if (hold) pendingAnchor.current = {
      messageId: visible?.dataset.messageId ?? renderedMessages[0]?.message_id ?? null,
      pixelOffset,
    };
  }, [renderedMessages, conversationId, onVisible, windowEnd, messages.length, messageState?.hasNewerUncachedItems]);

  const loadOlder = () => {
    if (messageState?.status === 'loading') return;
    restoreBoundaryFocus.current = document.activeElement === loadOlderButton.current;
    captureAnchor();
    if (windowStart > 0) {
      setWindowStart(Math.max(0, windowStart - WINDOW_SHIFT));
      return;
    }
    onLoadOlder();
  };

  const takePlace = (stream: HTMLElement) => {
    nearBottom.current = distanceFromEnd(stream) < NEAR_END;
    setAway(!nearBottom.current);
    captureAnchor(false);
  };

  const handleScroll = () => {
    const stream = streamRef.current;
    if (stream === null) return;
    // A change of size fires scroll events too, some before the observer has run. Unless a scroll runs, the creator moved only
    // when the position is another one.
    if (settled.current && !scrolling.current) {
      if (settled.current.width !== stream.clientWidth || settled.current.scrollTop === stream.scrollTop) return;
      settled.current.scrollTop = null;
    }
    scrolling.current = true;
    if (stream.scrollTop < 24 && windowStart > 0) {
      captureAnchor();
      setWindowStart(Math.max(0, windowStart - WINDOW_SHIFT));
      return;
    }
    takePlace(stream);
    if (distanceFromEnd(stream) < 24 && windowEnd < messages.length) {
      setWindowStart(
        Math.min(messages.length - MAX_RENDERED_MESSAGES, windowStart + WINDOW_SHIFT),
      );
    }
  };

  const handleScrollEnd = () => {
    // The chat may have got another width after the last event.
    if (scrolling.current && streamRef.current) takePlace(streamRef.current);
    scrolling.current = false;
  };

  const interrupted = useInterrupted();
  const newerUnloaded = messageState?.hasNewerUncachedItems || windowEnd < messages.length;
  const showLatest = () => {
    onLatest?.();
    if (newerUnloaded) onReloadLatest();
    else endOfStream.current?.scrollIntoView({ block: 'end' });
  };
  const markedMessage = marked && messages.find(({ message_id }) => message_id === marked.messageId);

  const title = conversation === null ? 'Messages' : getConversationTitle(conversation);
  const heading = isLoading ? 'Messages' : title;
  const online = conversation !== null && isOnline;
  const loadingMessages =
    isLoading ||
    (conversation !== null &&
      (messageState === null || (messages.length === 0 && ['idle', 'loading'].includes(messageState.status))));
  const canLoadOlder =
    windowStart > 0 ||
    (messageState?.hasOlderStoredItems === true && messageState.olderCursor !== null);
  const outdated = useOutdated(messageState?.removals)(conversationId ?? '');
  // Shown messages that wait for their replacement have no projection. Loading it moves nothing on screen.
  const waiting = messages.length > 0 && (outdated || messageState?.projection === null);
  const loadingHistory = messageState?.status === 'loading' && !waiting;
  const showLoadOlder = canLoadOlder || loadingHistory;

  // Keyboard focus moves to the history boundary when the button it was on goes away.
  useEffect(() => {
    if (showLoadOlder || !restoreBoundaryFocus.current) return;
    restoreBoundaryFocus.current = false;
    historyBoundary.current?.focus();
  }, [showLoadOlder]);

  return (
    <Pane data-reserved-region="message-stream" data-region-role="scroll" elevation={0} role="region" aria-labelledby="message-stream-title"
      sx={cardBelow ? { borderBottomLeftRadius: 0, borderBottomRightRadius: 0 } : undefined}>
      <PaneHeader sx={{ gap: 1 }}>
        {back}
        {/* Two lines fit into the height of the header and a longer name scrolls, so no name moves a message.
            Another name is another element, because it can have another number of lines around the same middle. */}
        <Box key={heading} data-reading-viewport sx={{ minWidth: 0, flex: '1 1 1ch', maxHeight: '2lh', my: -0.5, overflowWrap: 'anywhere', overflowY: 'auto' }}>
          <Typography id="message-stream-title" component="h2" variant="subtitle1" sx={{ display: 'inline' }}>
            {heading}
          </Typography>
          {/* In a narrow window, the dot stands for the word and keeps its place. */}
          {back && <Box component="span" role="img" aria-label="Online" sx={{ bgcolor: 'success.main', borderRadius: '50%', display: 'inline-block',
            height: componentTokens.StatusChip.dotSize, ml: 1, verticalAlign: 'middle', visibility: online ? 'visible' : 'hidden', width: componentTokens.StatusChip.dotSize }} />}
        </Box>
        {!back && online && <StatusChip label="Online" tone="success" size="small" />}
        {fanControl && <Box sx={{ alignItems: 'center', display: 'flex', minHeight: 40 }}>{fanControl}</Box>}
      </PaneHeader>

      <LiveStatus aria-atomic="true" aria-live="polite" role="status">
        {loadingHistory
          ? 'Loading message history.'
          // Without messages, the failure in their place is announced.
          : messageState?.status === 'error'
            ? messages.length > 0 ? 'Message history is unavailable.' : ''
            : markedMessage && !outdated
              ? `Showing the message from ${formatMessageDateHeading(markedMessage.sent_at)}.`
              : ''}
      </LiveStatus>
      <Stream data-reading-viewport data-region-content sx={{ gridArea: '2 / 1', scrollbarGutter: 'stable' }} data-message-scroll="true" ref={streamRef} onScroll={handleScroll} onScrollEnd={handleScrollEnd}>
        <WaitingWords renewing={outdated && messages.length > 0} sx={{ top: 8, textAlign: 'center' }}>
          <Box component="span" sx={{ bgcolor: 'background.paper', border: 1, borderColor: 'divider', borderRadius: 1, display: 'inline-block', px: 1.5, py: 0.5 }}>Loading messages…</Box>
        </WaitingWords>
        {loadingMessages ? (
          <MessagesList key="loading" role="status" aria-live="polite" aria-label="Loading messages" sx={{ pt: 2 }}>
            {[
              { outbound: false, width: '54%', opacity: 0.72 },
              { outbound: true, width: '46%', opacity: 0.36 },
            ].map((bubble, index) => (
              <Box
                key={index}
                component="li"
                sx={{
                  display: 'flex',
                  justifyContent: bubble.outbound ? 'flex-end' : 'flex-start',
                  opacity: bubble.opacity,
                }}
              >
                <Box
                  aria-hidden="true"
                  sx={(theme) => ({
                    bgcolor: bubble.outbound
                      ? theme.vars.palette.communication.outgoingSurface
                      : theme.vars.palette.communication.incomingSurface,
                    border: `1px solid ${bubble.outbound
                      ? theme.vars.palette.communication.outgoingBorder
                      : theme.vars.palette.communication.incomingBorder}`,
                    borderRadius: `${theme.shape.borderRadius}px`,
                    maxWidth: componentTokens.inbox.bubbleMaxWidth,
                    px: 2,
                    py: 2.25,
                    width: bubble.width,
                  })}
                >
                  <Box sx={{ bgcolor: 'placeholder', borderRadius: 1, height: 10, width: '78%' }} />
                </Box>
              </Box>
            ))}
            <Box component="li" sx={{ display: 'flex', justifyContent: 'center', pt: 1 }}>
              {conversation !== null ? (
                <LoadingCaption variant="caption">Loading messages…</LoadingCaption>
              ) : (
                <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                  Loading messages…
                </Typography>
              )}
            </Box>
          </MessagesList>
        ) : conversation === null ? (
          <CenteredState key="unselected">
            <Typography component="p" variant="body1">Select a conversation</Typography>
          </CenteredState>
        ) : messageState?.status === 'error' && messages.length === 0 ? (
          <CenteredState key="error" sx={{ gap: 1.5 }}>
            <ErrorOutlineRounded aria-hidden color="warning" />
            <Typography role="alert" variant="body1" sx={{ color: 'text.primary', maxWidth: '100%', overflowWrap: 'anywhere' }}>
              {messageState.error ?? 'Messages couldn’t load.'}
            </Typography>
            <Button disabled={interrupted} onClick={onRetry} variant="outlined">Try again</Button>
          </CenteredState>
        ) : messages.length === 0 ? (
          <CenteredState key="empty">
            <Typography component="p" variant="body1">
              {messageState?.conversationCoverage?.status === 'complete'
                ? 'No messages in this conversation'
                : 'No messages saved yet'}
            </Typography>
          </CenteredState>
        ) : (
          // Where newer messages aren't loaded, the button for them stands over the end, so the last message gets room above it.
          <MessagesList aria-label={'Messages with ' + title} sx={[{ pb: messageState?.hasNewerUncachedItems ? 6 : 0 }, outdated && heldMessages]}>
            <li>
              <Stack spacing={1} sx={{ alignItems: 'center', pb: 1 }}>
                {showLoadOlder ? (
                  <Button
                    aria-disabled={loadingHistory}
                    disabled={interrupted && windowStart === 0}
                    onClick={loadOlder}
                    ref={loadOlderButton}
                    size="small"
                    variant="outlined"
                  >
                    {loadingHistory ? 'Loading earlier…' : 'Load earlier messages'}
                  </Button>
                ) : (
                  <Typography
                    ref={historyBoundary}
                    tabIndex={-1}
                    variant="caption"
                    sx={{ color: 'text.secondary', '&:focus': { outline: 'none' } }}
                  >
                    {messageState?.conversationCoverage.status === 'complete' && messageState.conversationCoverage.boundary === 'history_start'
                      ? 'Start of conversation'
                      : 'No earlier messages on this computer'}
                  </Typography>
                )}
                {messageState?.error && (
                  <Typography color="error" variant="caption" sx={{ overflowWrap: 'anywhere', maxWidth: '100%' }}>{messageState.error}</Typography>
                )}
              </Stack>
            </li>
            {renderedMessages.map((message, index) => {
              const currentDay = messageCalendarKey(message.sent_at);
              const previousDay =
                index > 0 ? messageCalendarKey(renderedMessages[index - 1].sent_at) : null;
              const dateHeading =
                currentDay !== null && currentDay !== previousDay
                  ? formatMessageDateHeading(message.sent_at)
                  : '';

              return (
                <Fragment key={message.message_id}>
                  {dateHeading && (
                    <DateSeparator data-date-divider={currentDay ?? undefined}>
                      <Typography
                        component="span"
                        variant="caption"
                        sx={{
                          color: 'text.secondary',
                          fontWeight: 500,
                          letterSpacing: '0.02em',
                          whiteSpace: 'nowrap',
                        }}
                      >
                        {dateHeading}
                      </Typography>
                    </DateSeparator>
                  )}
                  <MessageBubble message={message} marked={message === markedMessage ? marked : null} />
                </Fragment>
              );
            })}
            <li ref={endOfStream} aria-hidden="true" />
          </MessagesList>
        )}
      </Stream>
      {messageState && (messageState.hasNewerUncachedItems || markedMessage && away) && (
        // Over the messages, so it moves nothing when it comes and goes.
        <Box sx={theme => ({ bgcolor: 'background.paper', borderRadius: `${componentTokens.MuiButton.borderRadius}px`, boxShadow: theme.vars.palette.surface.overlay,
          gridArea: '2 / 1', mb: 1.5, placeSelf: 'end center' })}>
          <Button disabled={messageState.status === 'loading' || interrupted && newerUnloaded} onClick={showLatest} size="small" startIcon={<KeyboardArrowDownRounded />} variant="outlined">
            Latest messages
          </Button>
        </Box>
      )}
    </Pane>
  );
}
