import ArrowBackRounded from '@mui/icons-material/ArrowBackRounded';
import MarkChatUnreadOutlined from '@mui/icons-material/MarkChatUnreadOutlined';
import { Box, Button, ButtonBase, Paper, Stack, styled, Typography, type Theme } from '@mui/material';
import { visuallyHidden } from '@mui/utils';
import { useState, type ReactNode, type Ref } from 'react';

import { leadWords, subjectFact, subjectName, subjectTitle, todayLabel } from './fanSubjects';
import { formatMessageDateHeading, formatTimestamp } from './inboxModel';
import { PaneHeader } from './PaneHeader';
import type { SavedWords } from './useSavedWords';
import type { ConversationSubjectsReport, FanSubject } from '../../analytics/conversationSubjects';
import { pausedWithResults } from '../../analytics/findingsCopy';
import type { ReportEvidence } from '../../analytics/questionContract';
import { componentTokens, effectTokens } from '../../theme';
import { messagePreview, sanitizeMessageHtml } from '../../utils/sanitizeMessageHtml';

const { fanCard } = componentTokens.inbox;
const { duration, easing } = effectTokens.motion;
const tiles = ['newest', 'recent', 'earlier', 'older'] as const;
type Place = typeof tiles[number] | 'row';
type WordsOf = (reference: ReportEvidence) => SavedWords | undefined;

/** Size and colour fade with the place in the list. */
const placeAt = (index: number): Place => tiles[index] ?? 'row';
const count = new Intl.NumberFormat('en-GB');
const times = (value: number) => value === 1 ? 'time' : 'times';
const clamp = (lines: number) => ({ display: '-webkit-box', overflow: 'hidden', WebkitBoxOrient: 'vertical', WebkitLineClamp: lines }) as const;

const colors = (place: Place) => ({ vars: { palette } }: Theme) => {
  const { fill, ink, note } = place === 'row'
    ? { fill: palette.surface.subtle, ink: palette.text.primary, note: palette.text.secondary } : palette.surface.recency[place];
  return { backgroundColor: fill, color: ink, '--note': note };
};

const Target = styled(ButtonBase)(({ theme }) => ({
  width: '100%',
  fontFamily: 'inherit',
  textAlign: 'start',
  transition: `transform ${duration.fast} ${easing.standard}`,
  '&:hover': { backgroundImage: `linear-gradient(${theme.vars.palette.action.hover}, ${theme.vars.palette.action.hover})` },
  '&:active': { transform: `scale(${componentTokens.MuiListItemButton.activeScale})` },
  '&:focus-visible': { outline: `${effectTokens.focus.width} solid ${theme.vars.palette.primary.main}`, outlineOffset: effectTokens.focus.offset },
}));

const QuietButton = styled(Button)({
  minHeight: 44, borderRadius: fanCard.rowRadius, fontSize: '0.8125rem', lineHeight: 18 / 13, fontWeight: 600,
});

export function FanCard({ children, title = true }: { children: ReactNode; title?: boolean }) {
  // On a phone, the card is part of the message pane and has no edge of its own.
  return <Paper component="section" aria-label="What this fan raised" square sx={theme => ({
    flex: 1, minWidth: 0, minHeight: 0, display: 'flex', flexDirection: 'column', overflow: 'hidden',
    [theme.breakpoints.up('md')]: theme.effects.cardBorder(theme) })}>
    {title && <PaneHeader sx={{ flex: 'none' }}><Typography component="h2" variant="subtitle1">What this fan raised</Typography></PaneHeader>}
    {children}
  </Paper>;
}

/** One tile in place of the list. */
export function FanNote({ title = 'We can’t show what this fan raised', children, quiet }: { title?: string; children: ReactNode; quiet?: boolean }) {
  return <Stack sx={theme => ({ borderRadius: `${fanCard.tileRadius}px`, p: 2.25, gap: 0.5,
    ...colors(quiet ? 'earlier' : 'row')(theme), color: 'text.primary' })}>
    <Typography sx={{ fontSize: '1.25rem', lineHeight: 1.3, fontWeight: 700, letterSpacing: '-0.015em', textWrap: 'balance' }}>{title}</Typography>
    <Typography variant="body2" sx={{ color: 'text.secondary', lineHeight: 20 / 14 }}>{children}</Typography>
  </Stack>;
}

/** The count moves below a name whose longest word leaves no room beside it. Only a word wider than the tile is broken. */
function NameAndTimes({ row, lead, component = 'span' }: { row: FanSubject; lead: boolean; component?: 'span' | 'h2' }) {
  return <Box component="span" sx={{ display: 'flex', flexWrap: 'wrap', alignItems: 'flex-end', columnGap: 1.5, rowGap: 0.5 }}>
    <Box component={component} sx={{ m: 0, flex: '1 1 min-content', minWidth: 0, whiteSpace: 'pre-wrap', overflowWrap: 'break-word', fontWeight: 700, ...clamp(3),
      ...(lead ? { fontSize: '1.75rem', lineHeight: 34 / 28, letterSpacing: '-0.02em' } : { fontSize: '1.25rem', lineHeight: 1.3, letterSpacing: '-0.015em' }) }}>
      {subjectTitle(row.label)}</Box>
    <Box component="span" sx={{ display: 'flex', alignItems: 'baseline', gap: '5px', flex: 'none' }}>
      <Box component="span" sx={theme => ({ fontFamily: theme.brandTypography.displayNumeric, fontVariantNumeric: 'tabular-nums', fontSize: lead ? '2.5rem' : '1.875rem', lineHeight: 1, fontWeight: 600, letterSpacing: '-0.03em' })}>
        {count.format(row.occurrences)}</Box>
      <Box component="span" sx={{ fontSize: '0.8125rem', lineHeight: 16 / 13, fontWeight: 500, color: 'var(--note)' }}>{times(row.occurrences)}</Box>
    </Box>
  </Box>;
}

const note = { fontSize: '0.8125rem', lineHeight: 18 / 13, fontWeight: 600, color: 'var(--note)' } as const;

function LeadQuote({ row, complete, now, wordsOf }: { row: FanSubject; complete: boolean; now: Date; wordsOf: WordsOf }) {
  const { reference, introduction } = leadWords(row, complete, now);
  const words = messagePreview(wordsOf(reference)?.text ?? '');
  return words && <Box component="span" sx={{ display: 'flex', flexDirection: 'column', gap: '3px' }}>
    {introduction && <Box component="span" sx={{ fontSize: '0.75rem', lineHeight: 16 / 12, fontWeight: 500, color: 'var(--note)' }}>{introduction}</Box>}
    <Box component="span" dir="auto" sx={{ fontSize: '0.9375rem', lineHeight: 22 / 15, fontWeight: 500, overflowWrap: 'anywhere', ...clamp(3) }}>“{words}”</Box>
  </Box>;
}

type ListProps = { rows: readonly FanSubject[]; report: ConversationSubjectsReport; now: Date; wordsOf: WordsOf; onOpen: (name: string) => void };

/** Every subject keeps its button while it moves down the list. Words that come later wait for other rows, so nothing below them moves. */
export function SubjectList({ rows, report, now, wordsOf, onOpen }: ListProps) {
  const [drawn, setDrawn] = useState({ rows, wordsOf });
  if (drawn.rows !== rows) setDrawn({ rows, wordsOf });
  return <Box component="ul" sx={{ listStyle: 'none', m: 0, p: 0, pb: 1 }}>
    {rows.map((row, index) => {
      const name = subjectName(row);
      const place = placeAt(index);
      const lead = place === 'newest';
      const today = lead ? todayLabel(row, report, now) : null;
      const day = formatMessageDateHeading(row.last_seen, now);
      const small = place === 'row';
      return <Box component="li" key={name} data-subject={name} sx={{ '&:not(:last-child)': { mb: small ? 0 : 1 }, px: small || lead ? 0 : 0.5 }}>
        {index === tiles.length && <Typography component="h3" sx={{ ...note, color: 'text.muted', pt: 0.75, px: 2, mb: 0.25 }}>Earlier</Typography>}
        <Target data-result-key={'subject ' + name} onClick={() => onOpen(name)} sx={small
          ? { minHeight: 44, px: 2, gap: 1.5, borderRadius: `${fanCard.rowRadius}px` }
          : [colors(place), { flexDirection: 'column', alignItems: 'stretch', borderRadius: `${fanCard.tileRadius}px` },
            lead ? { p: '14px 18px 18px', gap: 1.75 } : { p: '12px 16px 11px', gap: 0.5 }]}>
          {small ? <>
            <Box component="span" sx={{ flex: 1, minWidth: 0, fontSize: '0.9375rem', lineHeight: 20 / 15, fontWeight: 500, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'pre' }}>{subjectTitle(row.label)}</Box>
            <Box component="span" sx={{ flex: 'none', fontSize: '0.8125rem', lineHeight: 18 / 13, color: 'text.muted' }}>{day}</Box>
            <Box component="span" sx={theme => ({ flex: 'none', minWidth: 22, textAlign: 'right', fontFamily: theme.brandTypography.displayNumeric, fontVariantNumeric: 'tabular-nums', fontSize: '1.125rem', fontWeight: 600 })}>
              {count.format(row.occurrences)}</Box>
            <Box component="span" sx={visuallyHidden}>{' ' + times(row.occurrences)}</Box>
          </> : <>
            <Box component="span" sx={{ display: 'flex', flexDirection: 'column', gap: 0.5 }}>
              <Box component="span" sx={{ ...note, display: 'flex', gap: 1.5, justifyContent: 'space-between' }}>
                {today ? <Box component="span" sx={{ display: 'flex', alignItems: 'center', gap: 0.75 }}><MarkChatUnreadOutlined sx={{ fontSize: 15 }} />{today}</Box>
                  : <><span>{day}</span><span>{day !== 'Today' && subjectFact(row, report, now)}</span></>}
              </Box>
              <NameAndTimes row={row} lead={lead} />
            </Box>
            {lead && <LeadQuote row={row} complete={report.reading.complete} now={now} wordsOf={drawn.wordsOf} />}
          </>}
        </Target>
      </Box>;
    })}
  </Box>;
}

/** The subject that takes the place of the list. It stays above its messages. */
export function OpenedSubject({ row, index, back, onBack }: { row: FanSubject; index: number; back: Ref<HTMLButtonElement>; onBack: () => void }) {
  return <Box sx={{ position: 'sticky', top: 0, zIndex: 1, bgcolor: 'background.paper', pt: 1.25 }}>
    <Stack sx={[colors(placeAt(index)), { borderRadius: `${fanCard.tileRadius}px`, p: '8px 18px 18px', gap: 1 }]}>
      <QuietButton ref={back} color="inherit" startIcon={<ArrowBackRounded />} onClick={onBack}
        sx={{ alignSelf: 'flex-start', ml: -0.75, pl: 0, pr: 1.5, '& .MuiButton-startIcon': { ml: 0, mr: 0.75 } }}>All subjects</QuietButton>
      <NameAndTimes row={row} lead component="h2" />
    </Stack>
  </Box>;
}

const Bubble = styled('div', { shouldForwardProp: property => property !== 'mine' })<{ mine?: boolean }>(({ theme: { vars: { palette } }, mine }) => ({
  alignSelf: mine ? 'flex-end' : 'flex-start', boxSizing: 'border-box', minHeight: 44, maxWidth: '90%',
  padding: '11px 14px', borderRadius: componentTokens.inbox.bubbleRadius, border: '1px solid ' + (mine ? palette.communication.outgoingBorder : palette.communication.incomingBorder),
  backgroundColor: mine ? palette.communication.outgoingSurface : palette.communication.incomingSurface,
  fontSize: '0.875rem', lineHeight: 20 / 14, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere',
  '& p, & ul, & ol': { margin: 0 },
  '& a': { color: 'inherit' },
  '& mark': { backgroundColor: palette.communication.mark, borderRadius: 5, boxDecorationBreak: 'clone', color: 'inherit', fontWeight: 600, padding: '1px 3px' },
}));

const bubbleText = ({ text, browser_span }: SavedWords) => text.trim()
  // The saved text is untrusted and only reaches the page through sanitizeMessageHtml().
  ? { dangerouslySetInnerHTML: { __html: sanitizeMessageHtml(text, browser_span) } } : { children: 'This message has no text.' };

/** The latest messages about a subject whose words are there, each with what came next. */
export function SubjectMessages({ mentions, wordsOf, onShow }: Pick<FanSubject, 'mentions'> & { wordsOf: WordsOf; onShow: (words: SavedWords) => void }) {
  return <Box component="ul" sx={{ listStyle: 'none', m: 0, p: 0, display: 'flex', flexDirection: 'column', gap: 1.75 }}>
    {mentions.map(({ reference, next }) => {
      const words = wordsOf(reference)!;
      const after = next.reference && wordsOf(next.reference);
      return <Stack component="li" key={reference.message_ref} data-mention={reference.message_ref} sx={{ gap: 1 }}>
        <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', minHeight: 44, mt: -1, mb: -0.75 }}>
          <Typography component="h3" sx={{ fontSize: '0.75rem', lineHeight: 16 / 12, fontWeight: 600, color: 'text.muted' }}>{formatMessageDateHeading(reference.sent_at)}</Typography>
          <QuietButton color="primary" sx={{ mr: -0.75, px: 0.75 }} data-result-key={'show ' + reference.message_ref}
            aria-label={`Show in chat, ${formatTimestamp(reference.sent_at)}`} onClick={() => onShow(words)}>Show in chat</QuietButton>
        </Box>
        <Bubble dir="auto" {...bubbleText(words)} />
        {after && <Bubble mine dir="auto" {...bubbleText(after)} />}
      </Stack>;
    })}
  </Box>;
}

export function MoreButton({ loading, onClick, children }: { loading: boolean; onClick: () => void; children: ReactNode }) {
  return <QuietButton color="primary" aria-disabled={loading} onClick={loading ? undefined : onClick}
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
