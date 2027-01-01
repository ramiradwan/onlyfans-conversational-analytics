import ArrowBackRounded from '@mui/icons-material/ArrowBackRounded';
import CloseRounded from '@mui/icons-material/CloseRounded';
import MarkChatUnreadOutlined from '@mui/icons-material/MarkChatUnreadOutlined';
import { Box, Button, ButtonBase, IconButton, Paper, Stack, styled, Typography, type Theme } from '@mui/material';
import { visuallyHidden } from '@mui/utils';
import { useState, type ReactNode, type Ref } from 'react';

import { dayInLine, leadMention, subjectName, subjectTitle, todayLabel, wantedWords } from './fanSubjects';
import { formatMessageDateHeading, formatTimestamp } from './inboxModel';
import { PaneHeader } from './PaneHeader';
import type { SavedWords } from './useSavedWords';
import type { ConversationSubjectsReport, FanSubject } from '../../analytics/conversationSubjects';
import { pausedWithResults } from '../../analytics/findingsCopy';
import type { ReportEvidence } from '../../analytics/questionContract';
import { useInterrupted } from '../../hooks/useInterrupted';
import { componentTokens, effectTokens } from '../../theme';
import { messagePreview, sanitizeMessageHtml } from '../../utils/sanitizeMessageHtml';

const { fanCard } = componentTokens.inbox;
const { duration, easing } = effectTokens.motion;
/** The fills of the tiles in the theme, from the first tile down. */
const fills = ['newest', 'recent', 'earlier', 'older'] as const;
type Fill = typeof fills[number] | 'row';
type WordsOf = (reference: ReportEvidence) => SavedWords | undefined;

/** Size and colour fade with the place in the list. */
const fillAt = (index: number): Fill => fills[index] ?? 'row';
const count = new Intl.NumberFormat('en-GB');
const clamp = (lines: number) => ({ display: '-webkit-box', overflow: 'hidden', WebkitBoxOrient: 'vertical', WebkitLineClamp: lines }) as const;

/** Only a darker fill keeps the contrast of the white words, also in dark. */
const darkerTints = { '--bridge-palette-action-hover': 'oklch(0% 0 0 / 0.1)', '--bridge-palette-action-pressed': 'oklch(0% 0 0 / 0.16)' };
const colors = (name: Fill) => ({ vars: { palette } }: Theme) => {
  const { fill, ink, note } = name === 'row'
    ? { fill: palette.surface.subtle, ink: palette.text.primary, note: palette.text.secondary } : palette.surface.recency[name];
  return { backgroundColor: fill, color: ink, '--note': note, ...(name === 'newest' && darkerTints) };
};

/** Pressed, a tile shrinks a little. */
const press = {
  transition: `transform ${duration.fast} ${easing.standard}`,
  '&:active': { transform: `scale(${componentTokens.MuiListItemButton.activeScale})` },
} as const;

const Target = styled(ButtonBase)({ width: '100%', fontFamily: 'inherit', textAlign: 'start', ...press });

const QuietButton = styled(Button)({
  borderRadius: fanCard.rowRadius, fontSize: '0.8125rem', lineHeight: 18 / 13, fontWeight: 600,
});

/** In the top row, the focus ring stays inside the button, clear of the title and the edge of the tile, and has the ink of the tile. */
const innerRing = { '&.Mui-focusVisible': { outlineColor: 'currentcolor', outlineOffset: '-6px' } } as const;

/** The button that closes the card. */
export function HideFanCard({ onClick, ref }: { onClick: () => void; ref: Ref<HTMLButtonElement> }) {
  return <IconButton ref={ref} color="inherit" aria-label="Hide what you’ve talked about" onClick={onClick}
    sx={{ p: 1, border: '4px solid transparent', backgroundClip: 'padding-box', ...innerRing }}>
    <CloseRounded sx={{ fontSize: 20 }} />
  </IconButton>;
}

/** The close button is above the title or the opened subject at the place `tile`, so it stays where it is, with the focus, whatever the card shows. */
export function FanCard({ children, close, sign, title = true, tile }: { children: ReactNode; sign?: ReactNode; close?: ReactNode; title?: boolean; tile?: number }) {
  // The column beside the chat draws the edge. In the message pane, the card has none of its own.
  return <Paper component="section" aria-label="What you’ve talked about" square sx={{
    flex: 1, minWidth: 0, minHeight: 0, display: 'flex', flexDirection: 'column', overflow: 'hidden', position: 'relative', containerType: 'size',
    '& .MuiButton-root': { minHeight: 44 } }}>
    {title && <PaneHeader sx={{ flex: 'none', pr: close ? 6.5 : 1, pl: 1.25 }}>
      <Typography component="h2" variant="subtitle1" sx={{ '@container (max-width: 20rem)': { fontSize: '0.8125rem' } }}>
        What you’ve talked about
      </Typography>
      {sign}
    </PaneHeader>}
    {close && <Box sx={[{ position: 'absolute', zIndex: 2, right: 8, top: 10, color: 'text.secondary' },
      // The disc keeps the button readable where the tile has scrolled away from below it.
      !title && tile !== undefined && (theme => {
        const { backgroundColor, ...ink } = colors(fillAt(tile))(theme);
        return { ...ink, '&::before': { content: '""', position: 'absolute', zIndex: -1, inset: 4, borderRadius: '50%', backgroundColor } };
      })]}>{close}</Box>}
    {children}
  </Paper>;
}

/** One tile in place of the list. */
export function FanNote({ title, children, quiet }: { title: string; children?: ReactNode; quiet?: boolean }) {
  return <Stack sx={theme => ({ borderRadius: `${fanCard.tileRadius}px`, p: 2.25, gap: 0.5,
    ...colors(quiet ? 'earlier' : 'row')(theme), color: 'text.primary' })}>
    <Typography sx={{ fontSize: '1.25rem', lineHeight: 1.3, fontWeight: 700, letterSpacing: '-0.015em', textWrap: 'balance' }}>{title}</Typography>
    {children && <Typography variant="body2" sx={{ color: 'text.secondary', lineHeight: 20 / 14 }}>{children}</Typography>}
  </Stack>;
}

const note = { fontSize: '0.8125rem', lineHeight: 18 / 13, fontWeight: 600, color: 'var(--note)' } as const;
const lightNote = { ...note, fontWeight: 400, overflowWrap: 'anywhere' } as const;

const Heard = styled('span')(visuallyHidden);
/** Only for the ear. The parts of a button are read out as one sentence. */
const comma = <Heard>, </Heard>;

type Raised = { times: number; /** More messages can still add to the counts. */ atLeast: boolean };
const inWords = ({ times, atLeast }: Raised) => (atLeast ? 'at least ' : '') + (times === 1 ? 'once' : count.format(times) + ' times');

/** The count in words stands under the largest title. */
const RaisedInWords = (raised: Raised) => <Box component="span" sx={lightNote}>
  Raised {raised.atLeast && raised.times > 1 ? <><span aria-hidden="true">{count.format(raised.times)}+ times</span><Heard>{inWords(raised)}</Heard></> : inWords(raised)}</Box>;

/** Every other count is a number, and words for the ear. */
const RaisedTimes = (raised: Raised) => <Box component="span" sx={{ ...note, flex: 'none', minWidth: 20, textAlign: 'right', fontVariantNumeric: 'tabular-nums' }}>
  <span aria-hidden="true">×{count.format(raised.times)}{raised.atLeast && '+'}</span><Heard>raised {inWords(raised)}</Heard></Box>;

/** Only a word wider than the tile is broken. */
const tileTitle = { m: 0, minWidth: 0, whiteSpace: 'pre-wrap', overflowWrap: 'break-word', fontSize: '1.25rem', lineHeight: 1.3, fontWeight: 700, letterSpacing: '-0.015em', ...clamp(3) } as const;
const leadTitle = { ...tileTitle, fontSize: '1.75rem', lineHeight: 34 / 28, letterSpacing: '-0.02em' } as const;

/** One side of the exchange in the first tile. */
const Said = ({ by, above, lines, children }: { /** Only for the ear. */ by?: string; above: string | false; lines: number; children: string }) => <Box component="span" sx={{ display: 'flex', flexDirection: 'column', gap: '3px' }}>
  {by && <Heard>{by}, </Heard>}
  {above && <Box component="span" sx={{ ...lightNote, fontSize: '0.75rem', lineHeight: 16 / 12 }}>{above}{comma}</Box>}
  <Box component="span" dir="auto" sx={{ fontSize: '0.9375rem', lineHeight: 22 / 15, fontWeight: 500, overflowWrap: 'anywhere', ...clamp(lines) }}>{children}</Box>
</Box>;

type ListProps = {
  rows: readonly FanSubject[]; report: ConversationSubjectsReport; now: Date; atLeast: boolean; wordsOf: WordsOf;
  /** The name in the chat header. */ fan: string; onOpen: (name: string) => void;
};

/** The subject to go back to, or else the newest one, with the last words of the fan about it and what the creator wrote next.
 *  The label on top is about the last mention, and a message only has a day that isn't above it already. */
function LeadTile({ row, report, now, atLeast, fan, wordsOf }: Omit<ListProps, 'rows' | 'onOpen'> & { row: FanSubject }) {
  const { reference, next } = leadMention(row, now);
  const preview = (message: ReportEvidence | null) => message && messagePreview(wordsOf(message)?.text ?? '');
  const said = preview(reference), after = said && preview(next.reference);
  const today = todayLabel(row, report, now);
  const [last, day, nextDay] = [row.last_seen, reference.sent_at, next.reference?.sent_at ?? null].map(at => formatMessageDateHeading(at, now));
  return <>
    <Box component="span" sx={{ display: 'flex', flexDirection: 'column', gap: 0.5 }}>
      <Box component="span" sx={{ ...note, display: 'flex', alignItems: 'center', gap: 0.75 }}>
        {today && <MarkChatUnreadOutlined sx={{ fontSize: 15 }} />}<span>{today ?? last}{comma}</span></Box>
      <Box component="span" sx={leadTitle}>{subjectTitle(row.label)}{comma}</Box>
      <RaisedInWords times={row.occurrences} atLeast={atLeast} />{comma}
    </Box>
    {said && <Box component="span" sx={{ display: 'flex', flexDirection: 'column', gap: 1.5 }}>
      <Said by={fan} above={day !== last && day} lines={3}>{said}</Said>
      {after && <Said above={'You wrote next' + (nextDay === day ? '' : ', ' + dayInLine(next.reference!.sent_at, now))} lines={4}>{after}</Said>}
    </Box>}
  </>;
}

const smallColumns = { display: 'grid', gridTemplateColumns: 'subgrid' } as const;

/** Every subject keeps its button while it moves down the list. Words that come later wait for other rows, so nothing below them moves. */
export function SubjectList({ rows, now, atLeast, wordsOf, onOpen, ...first }: ListProps) {
  const interrupted = useInterrupted();
  const [drawn, setDrawn] = useState({ rows, wordsOf });
  if (drawn.rows !== rows) setDrawn({ rows, wordsOf });
  // The day and the count of every small row stand in the same columns. The name wraps, because it is what a row is about.
  return <Box component="ul" sx={{ listStyle: 'none', m: 0, p: 0, pb: 1, display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) auto auto', columnGap: 1.5 }}>
    {rows.map((row, index) => {
      const name = subjectName(row);
      const lead = index === 0;
      const day = formatMessageDateHeading(row.last_seen, now);
      const small = index >= fills.length;
      return <Box component="li" key={name} data-subject={name} sx={{ '&:not(:last-child)': { mb: small ? 0 : 1 }, gridColumn: '1 / -1', minWidth: 0, ...(small && smallColumns) }}>
        <Target data-result-key={'subject ' + name} disabled={interrupted && wantedWords([], row, now).some(({ reference }) => !wordsOf(reference))}
          onClick={() => onOpen(name)} sx={small
          ? ({ vars }) => ({ ...smallColumns, gridColumn: '1 / -1', alignItems: 'center', minHeight: 44, px: 2.25, py: 1, borderRadius: `${fanCard.rowRadius}px`, '--note': vars.palette.text.secondary })
          : [colors(fillAt(index)), { flexDirection: 'column', alignItems: 'stretch', borderRadius: `${fanCard.tileRadius}px` },
            lead ? { p: '14px 18px 18px', gap: 1.75 }
              : { p: '12px 18px 11px', display: 'grid', gridTemplateColumns: '1fr auto', gap: '4px 12px' }]}>
          {small ? <>
            <Box component="span" sx={{ minWidth: 0, fontSize: '0.9375rem', lineHeight: 20 / 15, fontWeight: 500, whiteSpace: 'pre-wrap', overflowWrap: 'break-word', ...clamp(3) }}>{subjectTitle(row.label)}{comma}</Box>
            <Box component="span" sx={{ fontSize: '0.8125rem', lineHeight: 18 / 13, color: 'text.secondary' }}>{day}{comma}</Box>
            <RaisedTimes times={row.occurrences} atLeast={atLeast} />
          </> : lead ? <LeadTile {...first} row={row} now={now} atLeast={atLeast} wordsOf={drawn.wordsOf} /> : <>
            <Box component="span" sx={note}>{day}{comma}</Box>
            <Box component="span" sx={{ ...tileTitle, gridArea: '2 / 1 / auto / span 2' }}>{subjectTitle(row.label)}{comma}</Box>
            <RaisedTimes times={row.occurrences} atLeast={atLeast} />
          </>}
        </Target>
      </Box>;
    })}
  </Box>;
}

/** The opened subject at its tallest: its paddings, gaps and button, three lines of title and the count. */
const openedTallest = `calc(84px + 3 * ${1.75 * leadTitle.lineHeight}rem + 1.125rem)`;
/** A card that is high enough for the opened subject with a readable message and the foot below it. */
const highCard = `@container (min-height: calc(${openedTallest} + 12rem))`;

/** The subject that takes the place of the list. It stays above its messages, and in a low card it scrolls away with them. */
export function OpenedSubject({ row, index, atLeast, back, onBack, sign }: { sign?: ReactNode; row: FanSubject; index: number; atLeast: boolean; back: Ref<HTMLButtonElement>; onBack: () => void }) {
  return <Box data-visual="opened-subject" sx={{ bgcolor: 'background.paper', pt: 1.25, [highCard]: { position: 'sticky', top: 0, zIndex: 1 } }}>
    <Stack sx={[colors(fillAt(index)), { borderRadius: `${fanCard.tileRadius}px`, p: '0 18px 18px', gap: 1 }]}>
      <Stack direction="row">
        <QuietButton ref={back} color="inherit" startIcon={<ArrowBackRounded />} onClick={onBack}
          sx={{ alignSelf: 'flex-start', ml: -1.75, pl: 1, pr: 1.5, ...innerRing, '& .MuiButton-startIcon': { ml: 0, mr: 0.75 } }}>All subjects</QuietButton>
      </Stack>
      <Stack sx={{ gap: 0.5 }}>
        <Stack direction="row" sx={{ alignItems: 'center', gap: 0.75, '& [data-phase]': { bgcolor: 'background.paper', borderRadius: '50%' } }}>
          <Box component="h2" sx={leadTitle}>{subjectTitle(row.label)}</Box>
          {sign}
        </Stack>
        <RaisedInWords times={row.occurrences} atLeast={atLeast} />
      </Stack>
    </Stack>
  </Box>;
}

/** The day of a message in an opened subject. */
const dayLabel = { fontSize: '0.75rem', lineHeight: 16 / 12, fontWeight: 600, color: 'text.secondary' } as const;

/** The tile below a bubble takes every click but the one on a link. */
const Bubble = styled('div', { shouldForwardProp: property => property !== 'mine' })<{ mine?: boolean }>(({ theme: { vars: { palette } }, mine }) => ({
  position: 'relative', pointerEvents: 'none', alignSelf: mine ? 'flex-end' : 'flex-start', boxSizing: 'border-box', minHeight: 44, maxWidth: '90%',
  padding: '11px 14px', borderRadius: componentTokens.inbox.bubbleRadius, border: '1px solid ' + (mine ? palette.communication.outgoingBorder : palette.communication.incomingBorder),
  backgroundColor: mine ? palette.communication.outgoingSurface : palette.communication.incomingSurface,
  fontSize: '0.875rem', lineHeight: 20 / 14, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere',
  '& p, & ul, & ol': { margin: 0 },
  '& a': { color: 'inherit', pointerEvents: 'auto' },
  '& mark': { backgroundColor: palette.communication.mark, borderRadius: 5, boxDecorationBreak: 'clone', color: 'inherit', fontWeight: 600, padding: '1px 3px' },
}));

const bubbleText = ({ text, browser_span }: SavedWords) => text.trim()
  // The saved text is untrusted and only reaches the page through sanitizeMessageHtml().
  ? { dangerouslySetInnerHTML: { __html: sanitizeMessageHtml(text, browser_span) } } : { children: 'This message has no text.' };

/** The latest messages about a subject whose words are there, each with what came next. The whole tile opens the chat there. */
export function SubjectMessages({ mentions, wordsOf, onShow }: Pick<FanSubject, 'mentions'> & { wordsOf: WordsOf; onShow: (words: SavedWords) => void }) {
  const interrupted = useInterrupted();
  return <Box component="ul" sx={{ listStyle: 'none', m: 0, p: 0, display: 'flex', flexDirection: 'column', gap: 1 }}>
    {mentions.map(({ reference, next }) => {
      const { message_ref, sent_at } = reference;
      const words = wordsOf(reference)!;
      const after = next.reference && wordsOf(next.reference);
      const day = formatMessageDateHeading(sent_at), nextDay = after && formatMessageDateHeading(next.reference!.sent_at);
      // With the scroll margin, a focused tile comes into view below the opened subject.
      return <Stack component="li" key={message_ref} data-mention={message_ref} sx={{ position: 'relative', gap: 1, p: '34px 8px 8px', transition: press.transition, '&:has(button:active)': press['&:active'] }}>
        <Box component="h3" sx={{ m: 0 }}>
          <Target data-result-key={'show ' + message_ref} aria-label={`${day}, ${formatTimestamp(sent_at, new Date(sent_at))}, show in chat`} disabled={interrupted} onClick={() => onShow(words)}
            sx={{ ...dayLabel, [highCard]: { scrollMarginTop: openedTallest }, position: 'absolute', inset: 0, alignItems: 'flex-start', justifyContent: 'flex-start', p: '12px 18px', borderRadius: `${fanCard.tileRadius}px`, bgcolor: 'background.default', '&:active': { transform: 'none' } }}>{day}</Target>
        </Box>
        <Bubble dir="auto" {...bubbleText(words)} />
        {after && <>
          {nextDay === day ? <Heard>You wrote next</Heard>
            : <Typography sx={{ ...dayLabel, position: 'relative', pointerEvents: 'none', alignSelf: 'flex-end', m: '4px 10px -2px' }}><Heard>You wrote next, </Heard>{nextDay}</Typography>}
          <Bubble mine dir="auto" {...bubbleText(after)} />
        </>}
      </Stack>;
    })}
  </Box>;
}

export function MoreButton({ loading, onClick, children }: { loading: boolean; onClick: () => void; children: ReactNode }) {
  const interrupted = useInterrupted();
  return <QuietButton color="primary" disabled={interrupted} aria-disabled={loading} onClick={loading ? undefined : onClick}
    sx={{ display: 'flex', mx: 'auto', px: 1.5 }}>{loading ? 'Loading…' : children}</QuietButton>;
}

/** How far the first reading of this fan's messages has come. A paused one has no bar, and below a list it says how to go on. */
export function ReadingFoot({ read, total, paused, found }: { read: number; total: number; paused: boolean; found: boolean }) {
  const line = { fontSize: '0.8125rem', lineHeight: 18 / 13, fontWeight: 500, color: 'text.secondary' };
  return <Stack sx={theme => ({ flex: 'none', gap: 1, p: '10px 20px 18px', borderTop: '1px solid ' + theme.vars.palette.divider })}>
    <Typography sx={line}>
      <Box component="span" sx={theme => ({ fontFamily: theme.brandTypography.displayNumeric, fontVariantNumeric: 'tabular-nums', fontWeight: 600, color: 'text.primary' })}>{count.format(read)}</Box>
      {` of ${count.format(total)} messages checked`}</Typography>
    {paused ? found && <Typography sx={{ ...line, textWrap: 'pretty' }}>{pausedWithResults}</Typography> : <Box role="progressbar" aria-label="Messages checked"
      aria-valuenow={read} aria-valuemin={0} aria-valuemax={total} aria-valuetext={`${count.format(read)} of ${count.format(total)}`}
      sx={theme => ({ height: 6, borderRadius: 999, overflow: 'hidden', bgcolor: theme.vars.palette.surface.recency.recent.fill })}>
      <Box sx={{ width: 100 * read / total + '%', height: 1, borderRadius: 999, bgcolor: 'measurement.main',
        transition: `width ${duration.spatial} ${easing.standard}`, '@media (prefers-reduced-motion: reduce)': { transition: 'none' } }} />
    </Box>}
  </Stack>;
}
