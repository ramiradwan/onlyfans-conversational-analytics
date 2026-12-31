import CloseRoundedIcon from '@mui/icons-material/CloseRounded';
import SearchRoundedIcon from '@mui/icons-material/SearchRounded';
import {
  Avatar,
  Badge,
  Box,
  Button,
  IconButton,
  InputBase,
  List,
  ListItem,
  ListItemAvatar,
  ListItemButton,
  ListItemText,
  Paper,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  styled,
  Typography,
} from '@mui/material';
import { useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';

import { heldText } from './heldText';
import {
  filterConversations,
  formatTimestamp,
  getConversationTitle,
  type ConversationFilter,
} from './inboxModel';
import { PaneHeader } from './PaneHeader';
import { useInterrupted } from '../../hooks/useInterrupted';
import { useOutdated, useStartupMessage } from '../../hooks/useStartupMessage';
import type { ConversationRecord, InboxResult, StateSnapshotPayload } from '../../protocol';
import { currentBinding } from '../../services/startupReadiness';
import { websocketService } from '../../services/websocketService';
import { bridgeTransportStore, conversationLatestMessage } from '../../store/transportStore';
import { componentTokens, effectTokens } from '../../theme';
import { messagePreview } from '../../utils/sanitizeMessageHtml';
import { BoundedSummary, ReservedValue } from '../ui/ReservedRegion';

const Pane = styled(Paper)(({ theme }) => ({
  backgroundColor: theme.vars.palette.background.paper,
  display: 'flex',
  flexDirection: 'column',
  height: '100%',
  minHeight: 0,
  minWidth: `min(100%, ${componentTokens.inbox.conversationPaneMinWidth})`,
  overflow: 'hidden',
  ...theme.effects.cardBorder(theme),
}));

const FilterBar = styled(Box)(({ theme }) => ({
  borderBottom: `1px solid ${theme.vars.palette.divider}`,
  display: 'grid',
  gap: theme.spacing(1),
  padding: theme.spacing(1.25, 2),
}));

const SearchFieldBox = styled(Box)(({ theme }) => ({
  alignItems: 'center',
  backgroundColor: theme.vars.palette.background.default,
  border: `1px solid ${theme.vars.palette.divider}`,
  borderRadius: `${componentTokens.segmentedControl.trackRadius}px`,
  color: theme.vars.palette.text.secondary,
  display: 'flex',
  gap: theme.spacing(0.75),
  minHeight: 36,
  padding: theme.spacing(0, 0.75, 0, 1.25),
  transition: `border-color ${effectTokens.motion.duration.fast} ${effectTokens.motion.easing.standard}`,
  '&:focus-within': {
    borderColor: theme.vars.palette.primary.main,
    color: theme.vars.palette.text.primary,
  },
}));

const ScrollArea = styled(Box)({
  minHeight: 0,
  flex: 1,
  overflowY: 'auto',
  scrollbarGutter: 'stable',
});

const ConversationItem = styled(ListItemButton)(({ theme }) => ({
  alignItems: 'flex-start',
  borderBottom: '1px solid ' + theme.vars.palette.divider,
  gap: theme.spacing(1),
  minHeight: theme.spacing(9),
  padding: theme.spacing(1.5, 2),
  position: 'relative',
  // A chat that cannot be opened still has a readable message.
  '&.Mui-disabled': { opacity: 1 },
  '&.Mui-selected .MuiAvatar-root': {
    backgroundColor: theme.vars.palette.background.paper,
  },
}));

const FanAvatar = styled(Avatar)(({ theme }) => ({
  backgroundColor: theme.vars.palette.action.selected,
  color: theme.vars.palette.text.primary,
  fontWeight: theme.typography.fontWeightMedium,
}));

const PreviewRow = styled(Stack)(({ theme }) => ({
  alignItems: 'center',
  color: theme.vars.palette.text.secondary,
  flexDirection: 'row',
  gap: theme.spacing(1),
  marginTop: theme.spacing(0.5),
  minWidth: 0,
}));

const EmptyState = styled(Box)(({ theme }) => ({
  alignItems: 'center',
  color: theme.vars.palette.text.secondary,
  display: 'flex',
  flexDirection: 'column',
  gap: theme.spacing(1.5),
  padding: theme.spacing(4, 2),
  textAlign: 'center',
}));

const QUIET_ROWS = [
  { name: '52%', preview: '78%', opacity: 0.78 },
  { name: '44%', preview: '66%', opacity: 0.52 },
  { name: '58%', preview: '72%', opacity: 0.3 },
  { name: '46%', preview: '56%', opacity: 0.14 },
] as const;

interface ChatListPaneProps {
  window?: StateSnapshotPayload['window'];
  verified?: boolean;
  conversations: readonly ConversationRecord[];
  /** The number of removals before the conversations were read. */
  removals?: number;
  isLoading: boolean;
  canSelectConversation?(conversationId: string): boolean;
  onSelectConversation(conversationId: string): void;
  selectedConversationId: string | null;
}

export function ChatListPane({
  window: inbox,
  verified,
  conversations,
  removals,
  isLoading,
  canSelectConversation,
  onSelectConversation,
  selectedConversationId,
}: ChatListPaneProps) {
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState<ConversationFilter>('all');

  const scroll = useRef<HTMLDivElement>(null);
  const total = inbox?.total ?? conversations.length;
  const unreadTotal = useMemo(
    () => inbox?.unread ?? conversations.filter((conversation) => conversation.unread_count > 0).length,
    [conversations, inbox],
  );
  const startup = useStartupMessage('inbox');
  const hideCounts = Boolean(startup);
  // The program answers every search. The whole list is still here without it.
  const interrupted = useInterrupted();
  const hasActiveFilters = query.trim().length > 0 || filter !== 'all';
  const remote = Boolean(currentBinding() && hasActiveFilters);
  const { session, dataRevision } = useSyncExternalStore(bridgeTransportStore.subscribe, bridgeTransportStore.getState);
  const [pages, setPages] = useState<string[]>([]);
  const after = pages.at(-1) ?? null;
  const [answer, setAnswer] = useState<{ key: string; removals?: number; value: InboxResult }>();
  const key = JSON.stringify([query, filter, after]);
  const result = remote && answer?.key === key ? answer.value : null;
  const isOutdated = useOutdated(result ? answer?.removals : removals);
  useEffect(() => {
    // An answer stays through a drop and a refresh. It goes with an emptied view.
    if (!remote || dataRevision === undefined) { setAnswer(undefined); return; }
    if (!session) return;
    let active = true;
    websocketService.search(query, filter === 'unread', after, value => {
      if (!active) return;
      if (after && !value.items.length && value.total) setPages(current => current.slice(0, -1));
      else setAnswer({ key, removals, value });
    });
    return () => { active = false; };
  }, [after, dataRevision, filter, key, query, remote, removals, session]);
  useEffect(() => {
    if (remote) return () => websocketService.search(null, false, null);
  }, [remote]);
  const filteredConversations = useMemo(
    () => remote ? result?.items ?? [] : filterConversations(conversations, { query, filter }),
    [conversations, query, filter, remote, result],
  );
  const moving = useRef<string | null>(null);
  // An empty later page moves to an earlier one by itself.
  const vacant = Boolean(inbox && inbox.start !== '00' && !conversations.length);
  const pinned = useRef(false);
  const place = (start: string, pin = false) => {
    pinned.current = pin;
    websocketService.setInboxWindow({ start });
  };
  const follow = () => {
    const pane = scroll.current;
    if (!pane || !inbox || remote || moving.current !== null) return;
    if (!pane.scrollTop) { if (pinned.current) place('00'); }
    else if (!pinned.current && !inbox.previous && inbox.rank) place(inbox.rank, true);
  };
  useLayoutEffect(() => {
    // An earlier window can arrive before the requested page.
    if (moving.current !== null && inbox?.start === moving.current) {
      moving.current = null;
      if (scroll.current) scroll.current.scrollTop = 0;
    }
    // No window answers a request made before the view was emptied.
    if (!inbox) moving.current = null;
    if (vacant && moving.current === null) move(inbox?.previous ?? '00');
    follow();
  });
  useEffect(() => () => { if (pinned.current) place('00'); }, []);
  function move(start: string) {
    moving.current = start;
    place(start);
  }
  const clearFilters = () => {
    setPages([]);
    setQuery('');
    setFilter('all');
  };

  return (
    <Pane data-reserved-region="chat-list" data-region-role="scroll" elevation={0} role="region" aria-labelledby="conversations-title">
      {/* The title and count share a baseline in the vertically centered row. */}
      <PaneHeader sx={{ alignContent: 'center', alignItems: 'baseline', flexWrap: 'wrap' }}>
        <Typography id="conversations-title" component="h2" variant="subtitle1">
          Conversations
        </Typography>
        <Stack direction="row" spacing={1} sx={{ alignItems: 'center' }}>
          <Typography
            variant="caption"
            sx={{ visibility: hideCounts ? 'hidden' : undefined, color: 'text.secondary', fontVariantNumeric: 'tabular-nums' }}
          >
            {isLoading ? null : remote && !result ? `— of ${total}` : hasActiveFilters ? (
              `${result?.total ?? filteredConversations.length} of ${total}`
            ) : (
              <ReservedValue id="chat-count" value={total || (verified ? 0 : null)} />
            )}
          </Typography>
        </Stack>
      </PaneHeader>

      {!isLoading && (conversations.length > 0 || vacant) && (
        <FilterBar>
          <SearchFieldBox>
            <SearchRoundedIcon sx={{ fontSize: 18, flexShrink: 0 }} aria-hidden="true" />
            <InputBase
              value={query}
              disabled={interrupted}
              onChange={(event) => { setPages([]); setQuery(event.target.value); }}
              placeholder="Search fans or messages"
              inputProps={{ 'aria-label': 'Search conversations' }}
              sx={{
                color: 'text.primary',
                flex: 1,
                fontSize: '0.875rem',
                '&.Mui-focused': { outline: 'none' },
                '& input::placeholder': {
                  color: 'text.secondary',
                  opacity: 1,
                },
              }}
            />
            {query.length > 0 && (
              <IconButton
                size="small"
                aria-label="Clear search"
                disabled={interrupted && filter !== 'all'}
                onClick={() => { setPages([]); setQuery(''); }}
                sx={{ p: 0.25 }}
              >
                <CloseRoundedIcon sx={{ fontSize: 16 }} />
              </IconButton>
            )}
          </SearchFieldBox>
          <ToggleButtonGroup
            exclusive
            fullWidth
            size="small"
            value={filter}
            aria-label="Filter conversations"
            onChange={(_, next: ConversationFilter | null) => {
              if (next !== null) { setPages([]); setFilter(next); }
            }}
            sx={{
              '& .MuiToggleButton-root': {
                fontVariantNumeric: 'tabular-nums',
                py: 0.5,
              },
            }}
          >
            <ToggleButton value="all" disabled={interrupted && query.length > 0}>
              All<span style={{ visibility: hideCounts ? 'hidden' : undefined }}>&nbsp;({total})</span>
            </ToggleButton>
            <ToggleButton value="unread" disabled={interrupted}>
              Unread<span style={{ visibility: hideCounts ? 'hidden' : undefined }}>&nbsp;({unreadTotal || (verified ? 0 : '—')})</span>
            </ToggleButton>
          </ToggleButtonGroup>
        </FilterBar>
      )}

      <ScrollArea data-region-content data-reading-viewport ref={scroll} onScroll={follow}>
        {isLoading || vacant && !remote ? (
          <Box role="status" aria-live="polite" aria-label="Loading conversations">
            {QUIET_ROWS.map((row, index) => (
              <Stack
                key={index}
                direction="row"
                spacing={2}
                sx={{
                  alignItems: 'center',
                  borderBottom: '1px solid',
                  borderColor: 'divider',
                  minHeight: 72,
                  opacity: row.opacity,
                  px: 2,
                  py: 1.5,
                }}
              >
                <Box
                  aria-hidden="true"
                  sx={{ bgcolor: 'placeholder', borderRadius: '50%', flexShrink: 0, height: 38, width: 38 }}
                />
                <Stack spacing={0.85} sx={{ flex: 1, minWidth: 0 }}>
                  <Box aria-hidden="true" sx={{ bgcolor: 'placeholder', borderRadius: 1, height: 11, width: row.name }} />
                  <Box aria-hidden="true" sx={{ bgcolor: 'placeholder', borderRadius: 1, height: 9, width: row.preview }} />
                </Stack>
              </Stack>
            ))}
          </Box>
        ) : conversations.length === 0 && !vacant ? (
          <EmptyState>
            <Typography component="p" variant="body1">
              No conversations to show
            </Typography>
          </EmptyState>
        ) : remote && !result ? (
          <Typography role="status" sx={{ p: 2 }}>Searching…</Typography>
        ) : filteredConversations.length === 0 ? (
          <EmptyState>
            <Typography component="p" variant="body2" sx={{ color: 'text.primary', fontWeight: 500 }}>
              No matching conversations
            </Typography>
            <Typography component="p" variant="caption" sx={{ color: 'text.secondary' }}>
              Try a different search term or switch back to all conversations.
            </Typography>
            <Button size="small" variant="outlined" onClick={clearFilters}>
              Clear filters
            </Button>
          </EmptyState>
        ) : (
          <List aria-label="Conversation list" disablePadding>
            {filteredConversations.map((conversation) => {
              const lastMessage = conversationLatestMessage(conversation);
              const title = getConversationTitle(conversation);
              const selected = selectedConversationId === conversation.conversation_id;
              const disabled = canSelectConversation && !canSelectConversation(conversation.conversation_id);
              const outdated = isOutdated(conversation.conversation_id);
              const incomplete = conversation.coverage.reason_code === 'chat_unreadable';
              const lastActivity = conversation.last_message_at ?? lastMessage?.sent_at ?? null;
              const unreadLabel =
                conversation.unread_count === 1
                  ? '1 unread message'
                  : conversation.unread_count + ' unread messages';

              return (
                <ListItem key={conversation.conversation_id} disablePadding sx={outdated ? heldText : undefined}>
                  <ConversationItem
                    disabled={disabled}
                    selected={selected}
                    aria-current={selected ? 'true' : undefined}
                    aria-label={startup ?? (outdated ? result ? 'Searching…' : 'Loading messages…'
                      : 'Conversation with ' + title + ', ' + unreadLabel + (incomplete ? ', incomplete history' : ''))}
                    onClick={disabled ? undefined : () => onSelectConversation(conversation.conversation_id)}
                  >
                    <ListItemAvatar>
                      <Badge
                        badgeContent={conversation.unread_count}
                        color="primary"
                        max={99}
                        overlap="circular"
                      >
                        <FanAvatar aria-hidden="true">
                          {title.slice(0, 1).toUpperCase()}
                        </FanAvatar>
                      </Badge>
                    </ListItemAvatar>
                    <ListItemText
                      disableTypography
                      sx={{ minWidth: 0 }}
                      primary={
                        <Box sx={{
                          alignItems: 'baseline',
                          columnGap: 1,
                          display: 'flex',
                          flexWrap: 'wrap',
                        }}>
                          <Typography variant="body1" sx={{ flex: '1 1 min(100%, 7rem)', minWidth: 0, height: '1.5rem', whiteSpace: 'nowrap',
                            fontWeight: selected ? 700 : 600
                          }}>
                            <BoundedSummary text={title} maximum={componentTokens.reserved.name.maxGraphemes} />
                          </Typography>
                          {lastActivity !== null && (
                            <Typography
                              component="time"
                              dateTime={lastActivity}
                              variant="caption"
                              sx={{
                                color: 'text.secondary',
                                fontVariantNumeric: 'tabular-nums',
                                flex: '0 0 auto',
                                marginInlineStart: 'auto',
                                maxWidth: '100%',
                                minWidth: 0,
                                overflowWrap: 'anywhere',
                                textAlign: 'end',
                              }}>
                              {formatTimestamp(lastActivity)}
                            </Typography>
                          )}
                        </Box>
                      }
                      secondary={
                        <PreviewRow>
                          <Typography data-reserved-region={`preview-${conversation.conversation_id}`} variant="body2" sx={{ flex: 1, minWidth: 0, height: '2.5rem', lineHeight: '1.25rem', overflowWrap: 'anywhere' }}>
                            <Box component="span" sx={{ display: 'block', height: incomplete ? '50%' : '100%' }}>
                              <BoundedSummary text={messagePreview(lastMessage?.text ?? '') || 'No messages yet'} maximum={componentTokens.reserved.preview.maxGraphemes} />
                            </Box>
                            {incomplete && <Typography component="span" variant="caption" sx={{ display: 'block', color: 'text.primary', lineHeight: '1.25rem', fontWeight: 600 }}>
                              Incomplete history
                            </Typography>}
                          </Typography>
                        </PreviewRow>
                      }
                    />
                  </ConversationItem>
                </ListItem>
              );
            })}
            {!remote && inbox && (inbox.previous || inbox.next) && <ListItem>
              <Button aria-label="Previous conversations" disabled={interrupted || !inbox.previous} onClick={() => move(inbox.previous!)}>Previous</Button>
              <Button aria-label="Next conversations" disabled={interrupted || !inbox.next} onClick={() => move(inbox.next!)}>Next</Button>
            </ListItem>}
            {result && (pages.length > 0 || result.more) && <ListItem>
              <Button disabled={interrupted || !pages.length} onClick={() => setPages(pages.slice(0, -1))}>Previous results</Button>
              <Button disabled={interrupted || !result.more} onClick={() => setPages([...pages, result.items.at(-1)!.conversation_id])}>Next results</Button>
            </ListItem>}
          </List>
        )}
      </ScrollArea>
    </Pane>
  );
}
