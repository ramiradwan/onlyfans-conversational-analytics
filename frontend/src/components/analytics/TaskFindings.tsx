import { keyframes } from '@emotion/react';
import ArrowDownward from '@mui/icons-material/ArrowDownward';
import ArrowUpward from '@mui/icons-material/ArrowUpward';
import ChevronRight from '@mui/icons-material/ChevronRight';
import InfoOutlined from '@mui/icons-material/InfoOutlined';
import PauseCircleOutline from '@mui/icons-material/PauseCircleOutlined';
import PersonOutline from '@mui/icons-material/PersonOutlined';
import PieChartOutline from '@mui/icons-material/PieChartOutlined';
import Schedule from '@mui/icons-material/Schedule';
import { Box, Button, ButtonBase, Dialog, DialogActions, DialogContent, DialogTitle, Popover, Skeleton, Stack,
  ToggleButton, ToggleButtonGroup, Typography } from '@mui/material';
import { visuallyHidden } from '@mui/utils';
import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode, type Ref } from 'react';
import { useStore } from 'zustand';

import { LiteralFindings } from './LiteralFindings';
import { MentionEvidenceDialog } from './MentionEvidenceDialog';
import type { FindingsCategoryFilter, FindingsDirection, FindingsResponse, FindingsTask } from '../../analytics/findingsContract';
import { CARD_ROWS, MESSAGES_PER_PAGE, closeMessages, compareNote, countBasis, countingLine, countLines, dateLine, from, groupSentence, headline,
  labels, messagesSentence, messageTitle, nameOf, notFound, notFoundTitle, openMessage, pageRange, percentLabel,
  rankRows, rowShare, rowTag, rowTrend, shownTask, spokenShare, taskWords, type Topic } from '../../analytics/findingsCopy';
import type { FindingsScope } from '../../analytics/findingsPublication';
import { formatCount, formatMessageTime } from '../../analytics/formatAnalytics';
import { evidenceKey } from '../../analytics/questionContract';
import { useInterrupted } from '../../hooks/useInterrupted';
import { usePageStatus } from '../../hooks/usePageStatus';
import { useFindingSource, useLongGap, useResultLayout, useSavedResults, useStartupMessage, useStartupState } from '../../hooks/useStartupMessage';
import { isFailure } from '../../services/startupCopy';
import { createFindingsStore, findingsBinding, type createFindingsPresentation, type FindingsState, type FindingsStore } from '../../store/findingsStore';
import type { LiteralsStore } from '../../store/literalsStore';
import { bridgeTransportStore, type BridgeTransportStore } from '../../store/transportStore';
import { effectTokens } from '../../theme';
import { Covered, useOpenUncovered } from '../ui/Covered';
import { OnboardingSpot, OnboardingStatus } from '../ui/OnboardingCard';
import { Panel } from '../ui/Panel';
import { ResultSlot } from '../ui/ResultSlot';
import { LoadingCaption } from '../ui/Skeletons';
import { StartupCard } from '../ui/StateCard';

const initialDirection: FindingsDirection = 'inbound';
const findingBarArrival = keyframes(effectTokens.motion.keyframes.barArrival);
const cell = { gridArea: '1 / 1', minWidth: 0 };
const grid = { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)' };
const list = { listStyle: 'none', p: 0, m: 0, gap: 1 };
type Scope = { result: FindingsResponse; task: FindingsTask };
type Selection = { filter: FindingsCategoryFilter };
type Choices = { selected?: FindingsCategoryFilter; choose: (value: Selection) => void };

function Switch<T extends string>({ label, value, options, change, chips = false, focus = false, disabled }: {
  label: string; value: T; options: { id: T; text: string }[]; change: (id: T) => void; chips?: boolean; focus?: boolean; disabled?: boolean;
}) {
  return <ToggleButtonGroup exclusive role="radiogroup" aria-label={label} size="small" value={value} disabled={disabled}
    onChange={(_, id) => { if (id !== null) change(id); }}
    onKeyDown={event => {
      if (disabled || !['ArrowRight', 'ArrowDown', 'ArrowUp', 'ArrowLeft'].includes(event.key)) return;
      event.preventDefault();
      const step = ['ArrowRight', 'ArrowDown'].includes(event.key) ? 1 : -1;
      const index = (options.findIndex(item => item.id === value) + step + options.length) % options.length;
      event.currentTarget.querySelectorAll('button')[index].focus({ preventScroll: true });
      change(options[index].id);
    }} sx={{ flexWrap: 'wrap', maxWidth: '100%', width: 'fit-content', minWidth: 0, gap: chips ? 0.75 : 0,
      ...(chips && { bgcolor: 'transparent', border: 0, boxShadow: 'none', p: 0 }),
      '&& .MuiToggleButton-root': { m: 0, px: 1.75, minWidth: 0, minHeight: 40, whiteSpace: 'normal', overflowWrap: 'anywhere',
        ...(chips && { borderRadius: '999px', border: 1, borderColor: 'divider',
          // Without a track, the chosen one has the fill and the tints of any other chosen thing.
          '&.Mui-selected': { bgcolor: 'action.selected', color: 'action.selectedForeground', boxShadow: 'none', '--bridge-palette-action-hover': 'inherit' } }) } }}>
    {options.map(({ id, text }) => <ToggleButton key={id} role="radio" value={id} aria-checked={id === value}
      data-dialog-first={focus && id === value || undefined} tabIndex={id === value ? 0 : -1}>{text}</ToggleButton>)}
  </ToggleButtonGroup>;
}

function CountingLine({ result, task, id, focus }: { result: FindingsResponse | null; task: FindingsTask | null; id?: string; focus?: boolean }) {
  const titleId = useId();
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const open = useOpenUncovered(Boolean(anchor));
  const line = result && task ? countingLine(result, task) : null;
  const Icon = line?.icon === 'pause' ? PauseCircleOutline : line?.icon === 'clock' ? Schedule : PieChartOutline;
  const dates = result && dateLine(result);
  const comparison = result && task && compareNote(result, task);
  const countId = useId();
  const partial = task?.availability === 'partial' && task.complete_messages > 0;
  const basis = !id && result && task?.complete_messages ? countBasis(result.direction, task) : null;
  const mode = line?.icon === 'pause' ? 'Paused' : line?.icon === 'clock' ? 'Reading' : partial ? labels.partial : null;
  const compact = '@container (max-width: 14rem)';
  const full = task?.availability === 'current';
  const abbreviateAt = (width: number) => ({
    ['@container (max-width: ' + width + 'rem)']: { fontSize: 0, whiteSpace: 'pre' },
  });
  return <Box sx={{ ...grid, containerType: 'inline-size' }}>
    <Typography component="div" variant="body2" data-visual="counting-line" id={id}
      sx={{ display: 'grid', alignItems: 'center',
        gridTemplateColumns: 'minmax(0, 1fr) auto 40px', transitionProperty: 'none',
        columnGap: partial ? 0.25 : 1, fontVariantNumeric: 'tabular-nums', color: line?.icon ? 'text.primary' : 'text.secondary',
        '@container (max-width: 19rem)': { fontSize: '0.75rem', columnGap: 0.25 },
        [compact]: { gridTemplateColumns: 'minmax(0, 1fr) 40px', gridTemplateRows: 'auto 1.25rem' } }}>
      <Box sx={{ minWidth: 0, '& span': { transitionProperty: 'none' }, [compact]: { gridColumn: '1 / -1' } }}>
        <ResultSlot empty={!result}>{basis ? <>
          <Box component="span" sx={abbreviateAt(full ? 20 : 29)}>{basis.lead}</Box>
          {basis.amount}
          <Box component="span" sx={full ? undefined : abbreviateAt(18)}>{basis.unit}</Box>
          <Box component="span" sx={abbreviateAt(full ? 20 : 24)}>{basis.scope}</Box>
        </> : line?.text}</ResultSlot>
      </Box>{' '}
      <ButtonBase aria-haspopup="dialog" aria-labelledby={countId} data-dialog-first={focus || undefined}
        aria-disabled={!result} onClick={event => { if (result) setAnchor(event.currentTarget); }}
        sx={{ gridColumn: 3, gridRow: 1, [compact]: { gridColumn: 2, gridRow: 2 }, width: 40, height: 40,
          borderRadius: '50%', color: 'primary.main' }}>
        <InfoOutlined aria-hidden sx={{ fontSize: 20 }} />
        <span hidden id={countId}>{labels.count}</span>
      </ButtonBase>
      {mode && <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, minWidth: '5rem',
        typography: 'caption', whiteSpace: 'nowrap', [compact]: { gridColumn: 1, gridRow: 2 } }}>
        <Icon aria-hidden sx={{ fontSize: '1.25rem' }} />
        <span>{mode}</span>
        {line?.status && <Box component="span" sx={visuallyHidden}>{line.status}</Box>}
      </Box>}
    </Typography>
    <Popover anchorEl={anchor} open={open} onClose={() => setAnchor(null)}
      anchorOrigin={{ vertical: 'bottom', horizontal: 'left' }}
      slotProps={{ paper: { role: 'dialog', 'aria-labelledby': titleId, sx: { width: '24rem', p: 2.5, overflowWrap: 'anywhere' } } }}>
      <Stack spacing={1.5}>
        <Typography id={titleId} component="h2" variant="h6">{labels.count}</Typography>
        <ResultSlot empty={!result}>{task && <Stack spacing={1.5}>
        {line && <Typography variant="body2">{line.text} {line.status}</Typography>}
        {dates && <Typography variant="body2">{dates}</Typography>}
        <Box component="dl" sx={{ display: 'grid', gridTemplateColumns: 'minmax(0,1fr) auto', gap: 1, m: 0, typography: 'body2' }}>
          {countLines(task).map(item => <Box component="div" key={item.label} sx={{ display: 'contents' }}>
            <dt>{item.label}</dt><Box component="dd" sx={{ m: 0, textAlign: 'end', typography: 'numericBody' }}>{formatCount(item.count)}</Box>
          </Box>)}
        </Box>
        <Typography variant="body2">{labels.denominator} {task.partial_messages > 0 && labels.include}</Typography>
        <Typography variant="body2">{taskWords[task.task].overlap}</Typography>
        {comparison && <Typography variant="body2">{comparison}</Typography>}
        {task.task === 'message_topics' && <Typography color="text.secondary" variant="body2">{labels.summary}</Typography>}
        </Stack>}</ResultSlot>
        <Button sx={{ minHeight: 40 }} variant="outlined" size="small" onClick={() => setAnchor(null)}>{labels.close}</Button>
      </Stack>
    </Popover>
  </Box>;
}

function TopicRow({ result, task, row, index, first, selected, choose }: Scope & Choices & { row: Topic; index: number; first?: boolean }) {
  const share = rowShare(row);
  const trend = rowTrend(result, task, row);
  const name = nameOf(task, row);
  const pressed = selected?.task === task.task && selected.category_id === row.category_id;
  const interrupted = useInterrupted();
  return <Box component="li">
    <ButtonBase data-result-key={row.category_id} aria-pressed={pressed} disabled={interrupted} onClick={() => choose({ filter: { task: task.task, category_id: row.category_id } })}
      sx={{ display: 'grid', gridTemplateColumns: 'minmax(0,1fr) auto', gap: '12px', width: '100%', p: '14px 12px 16px 16px',
        textAlign: 'start', borderRadius: '16px', border: 1, borderColor: pressed ? 'primary.main' : 'divider', bgcolor: 'background.paper' }}>
      <Box sx={{ minWidth: 0, display: 'flex', flexWrap: 'wrap', alignItems: 'start', gap: 1, typography: 'body1', fontWeight: 600 }}>
        <Box sx={{ flex: '1 1 4em', minWidth: 0 }}>{name}
          {row.label_status !== 'resolved' && <Typography sx={{ display: 'block' }} variant="caption" color="text.secondary">{row.category_id}</Typography>}
        </Box>
        {share !== null && <>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, ml: 'auto', minHeight: '1.5em' }}>
            <Box aria-hidden sx={{ display: 'flex', width: 16 }}>
              {trend?.direction === 'up' && <ArrowUpward sx={{ fontSize: 16 }} />}
              {trend?.direction === 'down' && <ArrowDownward sx={{ fontSize: 16, color: 'text.secondary' }} />}
            </Box>
            <Typography component="span" variant="numericBody" sx={{ width: '4.5ch', textAlign: 'end', fontWeight: 600, fontSize: '1rem' }}>
              {percentLabel(share)}{' '}<Box component="span" sx={visuallyHidden}>{spokenShare(trend)}</Box>
            </Typography>
          </Box>
          <Box aria-hidden sx={{ width: '100%', overflow: 'hidden', borderRadius: '999px', bgcolor: 'surface.subtle', height: 8 }}>
            <Box data-visual="finding-bar" sx={{ width: share * 100 + '%', minWidth: share > 0 ? 4 : 0, height: '100%', bgcolor: 'measurement.main',
              borderRadius: 'inherit', transformOrigin: 'left center',
              ...(first && { animation: `${findingBarArrival} 240ms ${effectTokens.motion.easing.enter} both`, animationDelay: index * 40 + 'ms' }),
              '@media (prefers-reduced-motion: reduce)': { animation: 'none' } }} />
          </Box>
        </>}
        {rowTag(row) === 'one-conversation' && <Box sx={{ display: 'flex', gap: 0.75, typography: 'caption', fontSize: '0.8125rem', color: 'text.secondary' }}>
          <PersonOutline aria-hidden sx={{ fontSize: 16 }} />{labels.one}
        </Box>}
        {!row.complete_supporting_messages && <Typography variant="caption" color="text.secondary" sx={{ width: '100%', fontSize: '0.8125rem' }}>{labels.partly}</Typography>}
      </Box>
      <ChevronRight aria-hidden sx={{ fontSize: 20, color: 'text.secondary' }} />
    </ButtonBase>
  </Box>;
}

function AllTopicsDialog({ result, task: initial, selected, choose, close }: { result: FindingsResponse | null; task: Scope['task'] | null } & Choices & { close: () => void }) {
  const open = useOpenUncovered(true);
  const title = useId();
  const basis = useId();
  const [view, setView] = useState(initial?.task ?? 'message_topics');
  const [group, setGroup] = useState('');
  const task = result?.tasks.find(t => t.task === view) ?? initial;
  const words = taskWords[task?.task ?? view];
  const [tabs, setTabs] = useState(() => result?.tasks.map(t => t.task) ?? []);
  if (result && (result.tasks.length !== tabs.length || result.tasks.some((t, i) => t.task !== tabs[i]))) {
    setTabs(result.tasks.map(t => t.task));
  }
  const navigation = result?.navigation;
  const groups = navigation?.availability === 'available' ? navigation.declaration?.groups.filter(g => g.task === task?.task) ?? [] : [];
  const active = groups.find(g => g.group_id === group);
  const totals = active && navigation?.current.find(g => g.task === task?.task && g.group_id === active.group_id);
  const matches = (row: Topic) => !active || active.member_ids.includes(row.category_id);
  const rows = task ? rankRows(task).filter(matches) : [];
  const missing = task ? notFound(task).filter(matches) : [];
  return <Dialog open={open} disableRestoreFocus onClose={close} fullWidth maxWidth="sm" aria-labelledby={title} aria-describedby={basis}
    slotProps={{ transition: { onEnter: node => node.querySelector<HTMLElement>('[data-dialog-first]')?.focus() },
      paper: { sx: { m: '16px', width: 'calc(100% - 32px)', maxHeight: 'calc(100% - 32px)', overflowWrap: 'anywhere' } } }}>
    {/* With a choice, the chosen one says what the list shows. */}
    <DialogTitle id={title} sx={tabs.length > 1 ? visuallyHidden : null}>{words.all}</DialogTitle>
    {tabs.length > 1 && <Box sx={{ px: { xs: 2, sm: 3 }, py: 2 }}><Switch label={labels.show} value={task?.task ?? view} focus
      options={tabs.map(id => ({ id, text: taskWords[id].title }))}
      change={next => { setView(next); setGroup(''); }} /></Box>}
    <DialogContent dividers sx={{ px: { xs: 2, sm: 3 } }}>
      <Stack spacing={2}>
        <CountingLine task={task} result={result} id={basis} focus={tabs.length === 1} />
        <ResultSlot empty={!result}>{result && task && <Stack spacing={2}>
        {groups.length > 0 && <Switch label={labels.groups} chips value={active?.group_id ?? ''} change={setGroup}
          options={[{ id: '', text: labels.all }, ...groups.map(g => ({ id: g.group_id, text: g.display_label }))]} />}
        {totals && totals.share_of_complete_messages !== null && <Typography variant="body2">{groupSentence(task, totals)}</Typography>}
        {rows.length > 0 && <Stack component="ul" aria-label={words.ranked} sx={list}>
          {rows.map((row, index) => <TopicRow key={row.category_id} {...{ result, task, row, index, selected, choose }} />)}
        </Stack>}
        {missing.length > 0 && <Stack spacing={1}>
          <Typography component="h3" variant="subtitle2">{notFoundTitle(task)}</Typography>
          <Stack component="ul" direction="row" sx={{ ...list, flexWrap: 'wrap' }}>
            {missing.map(row => <Box key={row.category_id} component="li" sx={{ maxWidth: '100%', px: 1.5, py: 0.75, borderRadius: '999px',
              bgcolor: 'surface.subtle', typography: 'body2', color: 'text.secondary' }}>{row.display_label}</Box>)}
          </Stack>
        </Stack>}
        </Stack>}</ResultSlot>
      </Stack>
    </DialogContent>
    <DialogActions><Button variant="outlined" sx={{ minHeight: 44 }} onClick={close}>{labels.close}</Button></DialogActions>
  </Dialog>;
}

function CardLabel({ text, short }: { text: string; short: string }) {
  return <>
    <Box component="span" sx={{ '@container (max-width: 18rem)': { display: 'none' } }}>{text}</Box>
    <Box component="span" sx={{ display: 'none', '@container (max-width: 18rem)': { display: 'inline' } }}>{short}</Box>
  </>;
}

const twoColumns = { '@container (min-width: 798px)': { gridTemplateColumns: 'minmax(0,1fr) minmax(0,1.15fr)', gap: '40px' } };

// Hidden shapes only hold their space, so an error in place of the results keeps the size of the card. Without a message, the header says what goes on.
function CardShapes({ message, hidden = false }: { message: string | null; hidden?: boolean }) {
  return <Box aria-hidden={hidden || !message || undefined} sx={{ ...grid, ...cell, gap: '20px', ...twoColumns, visibility: hidden ? 'hidden' : undefined }}>
    <Box sx={{ minWidth: 0 }}>
      <Box className="onboarding-surface-head" aria-hidden="true">
        <Skeleton animation={false} variant="rounded" width={40} height={40} sx={{ flexShrink: 0 }} />
        <Skeleton animation={false} variant="rounded" width="60%" height="1em" />
      </Box>
      <Stack spacing={1}>
        <Skeleton animation={false} variant="rounded" className="onboarding-surface-title" width="92%" height="1em" />
        <Skeleton animation={false} variant="rounded" width="58%" height="1.5rem" />
        <Skeleton animation={false} variant="rounded" width="85%" height="1rem" />
        <Box role="status" aria-live="polite" sx={{ visibility: message ? undefined : 'hidden' }}><LoadingCaption variant="caption">{message ?? '\u00a0'}</LoadingCaption></Box>
      </Stack>
    </Box>
    <Stack spacing={1}>
      {[72, 72, 100].map((height, i) => <Skeleton key={i} animation={false} variant="rounded" height={height} sx={{ borderRadius: '16px' }} />)}
      <Box sx={{ pt: '12px' }}><Skeleton animation={false} variant="rounded" width="45%" height={44} /></Box>
    </Stack>
  </Box>;
}

function FindingsCard({ title, first = false, busy = false, silent = false, updating, 'data-journey-state': journeyState, children, rows }: {
  title: string; first?: boolean; busy?: boolean; silent?: boolean; updating?: boolean; 'data-journey-state'?: 'findings.unavailable'; children?: ReactNode; rows?: ReactNode;
}) {
  const titleId = useId();
  return <Box component="section" className="onboarding-surface" data-composition="first-value"
    aria-label={busy ? title : undefined} aria-labelledby={busy ? undefined : titleId} aria-busy={busy || undefined}
    data-visual="findings-summary" data-journey-state={journeyState}
    sx={theme => ({ width: '100%', maxWidth: '68rem', fontFamily: theme.typography.fontFamily, containerType: 'inline-size',
      '&.onboarding-surface': { py: '20px', px: { xs: '24px', md: '40px' }, ...(first && theme.effects.ambientGlow(theme)) } })}>
    <Box sx={grid}>
      {(busy || journeyState) && <CardShapes message={busy && !silent ? labels.checking : null} hidden={!busy} />}
      {!busy && <Box sx={{ ...grid, ...cell, gap: '20px', ...(rows && twoColumns) }}>
        <Box sx={{ minWidth: 0, ...(journeyState && { display: 'flex', flexDirection: 'column' }) }}>
          <Box className="onboarding-surface-head" sx={{ containerType: 'inline-size' }}>
            <OnboardingSpot icon="insights" />
            <Box sx={{ ...grid, minWidth: 0 }}>
              <Box component="h2" id={titleId} aria-label={title} sx={{ ...cell, m: 0, font: 'inherit', letterSpacing: 'inherit',
                '@container (max-width: 18rem)': { textTransform: 'none', letterSpacing: 'normal' }, ...(updating && visuallyHidden) }}>
                {first ? <CardLabel text={title} short="First insights" /> : title}
              </Box>
              <Box aria-live="polite" sx={{ ...cell, textTransform: 'none' }}>
                {updating && <LoadingCaption variant="caption"><CardLabel text={labels.checking} short="Checking…" /></LoadingCaption>}
              </Box>
            </Box>
          </Box>
          {/* The sentence and its button sit in the middle of the space that the results would take. */}
          {journeyState ? <Box sx={{ flex: 1, display: 'grid', placeContent: 'center', justifyItems: 'center' }}>{children}</Box>
            : children}
        </Box>
        {rows}
      </Box>}
    </Box>
  </Box>;
}

const loadingBlock = {
  color: 'transparent', bgcolor: 'placeholder', borderColor: 'transparent', borderRadius: '12px',
  '& *': { visibility: 'hidden' },
};

function FindingsSummary({ result, title, first, updating, changing, selected, choose }: Choices & {
  result: FindingsResponse | null; title: string; first: boolean; updating: boolean; changing: boolean;
}) {
  const [open, setOpen] = useState(false);
  const actionRef = useRef<HTMLButtonElement>(null);
  const restore = useRef(false);
  useLayoutEffect(() => {
    if (!open && restore.current) {
      restore.current = false;
      actionRef.current?.focus();
    }
  }, [open]);
  const task = result && shownTask(result);
  const words = taskWords[useResultLayout(task?.task ?? null, 'message_topics')];
  const showCount = useResultLayout(result && task ? Boolean(countingLine(result, task)) : null, false);
  const rows = task ? rankRows(task).slice(0, CARD_ROWS) : [];
  const hasRows = useResultLayout(result ? rows.length > 0 : null, false);
  const action = useResultLayout(task ? task.complete_messages > 0 : null, false);
  const answer = result && task && headline(result, task);
  const waiting = useLongGap(!result);
  const titleLayout = result && task && rows.length > 0 && headline(result, task, false).length < 28 ? {
    maxWidth: '8em',
    '@container (max-width: 20rem)': { maxWidth: 'max(4em, 70%)' },
  } : {};
  return <>
    <FindingsCard title={title} first={first} updating={updating || waiting} rows={(hasRows || action) && <Stack spacing={2.5} aria-hidden={changing} inert={changing}
      sx={{ minWidth: 0, ...(changing && { '&& button': loadingBlock }) }}>
      {hasRows && <ResultSlot empty={!result}>{result && task && <Stack component="ul" sx={list} aria-label={words.list}>
        {rows.map((row, index) => <TopicRow key={row.category_id} {...{ result, task, row, index, first, selected, choose }} />)}
      </Stack>}</ResultSlot>}
      {action && <Button ref={actionRef} data-all-topics variant={hasRows ? 'contained' : 'outlined'} sx={{ alignSelf: 'start', minHeight: 44, maxWidth: '100%' }}
        aria-haspopup="dialog" aria-disabled={!result} onClick={() => { if (result) setOpen(true); }}>{words.action}</Button>}
    </Stack>}>
      <Box aria-hidden={changing} inert={changing} sx={changing ? { '&& h3, && [data-visual="counting-line"]': loadingBlock } : {}}>
        <ResultSlot empty={!result}><Box sx={{ ...grid, mb: 1.5 }}>
          <Box component="h3" className="onboarding-surface-title" data-visual="findings-headline"
            sx={{ ...cell, ...titleLayout }}>{answer}</Box>
          {!!rows.length && task && result && task.availability !== 'pending' &&
            <Box className="onboarding-surface-title" data-findings-reserve aria-hidden sx={{ ...cell, ...titleLayout, visibility: 'hidden' }}>
              {headline(result, task, true)}
            </Box>}
        </Box></ResultSlot>
        {showCount && <CountingLine result={result} task={task} />}
      </Box>
    </FindingsCard>
    {open && <AllTopicsDialog {...{ result, task, selected }} close={() => { restore.current = true; setOpen(false); }} choose={value => { setOpen(false); choose(value); }} />}
  </>;
}

function TopicMessages({ renewing, category, heading, state, changing, actions, close }: {
  renewing: boolean; changing: boolean; category: Selection; heading: Ref<HTMLHeadingElement>; state: FindingsState; actions: FindingsStore['actions']; close: () => void;
}) {
  const { filter } = category;
  const result = state.result ?? state.retained;
  const task = result?.tasks.find(t => t.task === filter.task);
  const row = task?.rows.find(r => r.category_id === filter.category_id);
  const trend = result && task && row && rowTrend(result, task, row);
  const label = task && row ? nameOf(task, row) : '';
  const page = result?.category_filter?.task === filter.task && result.category_filter.category_id === filter.category_id
    ? result.evidence_page : undefined;
  const items = page?.items.slice().sort((a, b) => Date.parse(b.reference.sent_at) - Date.parse(a.reference.sent_at)) ?? [];
  const loading = state.status === 'loading' && (!state.replacing || !page);
  const failed = !state.result && !state.replacing && !loading;
  const headingId = useId();
  const interrupted = useInterrupted();
  const entry = { minHeight: 48, borderRadius: '12px' };
  return <Panel component="section" aria-labelledby={headingId}>
    <Stack spacing={2}>
      <Stack direction="row" sx={{ alignItems: 'start', gap: 1, flexWrap: 'wrap' }}>
        <Typography id={headingId} component="h2" variant="h6" ref={heading} tabIndex={-1} sx={{ flex: '1 1 12rem' }}>
          <ResultSlot empty={renewing}>{messageTitle(filter.task, label)}</ResultSlot>
        </Typography>
        {/* Clearing the topic filter also requests all phrases again. */}
        <Button disabled={interrupted} sx={{ minHeight: 40 }} size="small" variant="outlined" aria-label={renewing ? undefined : closeMessages(label)} onClick={close}>{labels.close}</Button>
      </Stack>
      <ResultSlot empty={renewing}><Stack spacing={2} inert={changing} aria-hidden={changing} sx={changing ? { '&& button, && .MuiTypography-root': loadingBlock } : {}}>
        {task && row && <Typography>{messagesSentence(task, row)} {trend?.sentence}</Typography>}
        {failed ? <Stack direction="row" sx={{ gap: 1, flexWrap: 'wrap', alignItems: 'center' }}>
          <Typography role="status">{labels.failed}</Typography>
          <Button variant="outlined" sx={{ minHeight: 44 }} disabled={interrupted} onClick={() => void actions.retryPage()}>{labels.retry}</Button>
        </Stack> : <>
          {loading && <Box role="status" sx={visuallyHidden}>{labels.opening}</Box>}
          {!loading && !items.length && <Typography>{labels.noMessages}</Typography>}
          <Box sx={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 17rem), 1fr))', gap: 1 }}>
            {loading ? Array.from({ length: MESSAGES_PER_PAGE }, (_, i) =>
              <Skeleton key={i} data-testid="message-placeholder" variant="rounded" animation={false} sx={entry} />)
              : items.map(({ reference, assessment }, i) => {
                const repeat = task?.task === 'concept_mentions' && items[i - 1]?.reference.message_ref === reference.message_ref;
                const tags = [assessment === 'partial' && labels.partial, repeat && labels.repeat].filter(Boolean);
                return <Button key={evidenceKey(reference)} data-result-key={JSON.stringify([reference.conversation_ref, reference.message_ref, reference.span])} variant="outlined" aria-label={[openMessage(reference.sent_at), ...tags].join(' ')}
                  disabled={interrupted} onClick={() => void actions.openSource(reference)} sx={{ ...entry, gap: 1, flexWrap: 'wrap' }}>
                  {formatMessageTime(reference.sent_at)}
                  {tags.map(tag => <Typography key={String(tag)} variant="caption">{tag}</Typography>)}
                </Button>;
              })}
          </Box>
          {page && page.total > page.limit && <Stack direction="row" sx={{ alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
            <Button sx={{ minHeight: 40 }} size="small" aria-label={labels.previousMessages} disabled={interrupted || !page.offset || !state.result}
              onClick={() => void actions.read(Math.max(0, page.offset - page.limit))}>{labels.previous}</Button>
            <Typography variant="numericBody">{pageRange(page)}</Typography>
            <Button sx={{ minHeight: 40 }} size="small" aria-label={labels.nextMessages} disabled={interrupted || !page.has_more || !state.result || page.offset + page.limit > 1_000_000}
              onClick={() => void actions.read(page.offset + page.limit)}>{labels.next}</Button>
          </Stack>}
        </>}
      </Stack></ResultSlot>
    </Stack>
  </Panel>;
}

interface Props {
  baseline: FindingsScope | null; controller?: FindingsStore; literalsController?: LiteralsStore;
  publicationFailed?: boolean;
  publicationPending?: boolean;
  presentation?: ReturnType<typeof createFindingsPresentation>;
  transport?: Pick<BridgeTransportStore, 'getState' | 'subscribe'>;
  onRefreshBaseline?: () => Promise<void>;
}
interface RefreshRun {
  ready: boolean; current: () => boolean; invalidate: () => void; finish: () => void;
}
export function TaskFindings(props: Props) {
  const transport = props.transport ?? bridgeTransportStore;
  const account = useSyncExternalStore(transport.subscribe, () => transport.getState().creatorAccountId);
  return <FindingsSession key={account ?? 'unbound'} {...props} transport={transport} />;
}
function FindingsSession({ publicationFailed, publicationPending, baseline, controller, literalsController, presentation, transport = bridgeTransportStore, onRefreshBaseline }: Props) {
  const store = useMemo(() => controller ?? createFindingsStore(undefined, { presentation }), [controller, presentation]);
  const state = useStore(store);
  const { version, renewing, blocked, startup: analytics, shownBefore } = useSavedResults('analytics', Boolean(state.result || state.retained),
    Boolean(publicationPending || state.status === 'loading' || baseline && !state.result && !state.retained && state.status === 'unavailable'), 'findings');
  const interrupted = useInterrupted(transport);
  const [direction, setDirection] = useState<FindingsDirection>(initialDirection);
  const [category, setCategory] = useState<Selection | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [refreshRevision, setRefreshRevision] = useState(0);
  const categoryHeading = useRef<HTMLHeadingElement>(null);
  const focusCategory = useRef(false);
  const refreshScope = useRef<object | null>(null);
  const pendingRefresh = useRef<RefreshRun | null>(null);
  const requestedWindow = baseline ? JSON.stringify(baseline.requested_window) : null;
  const lastRequestedWindow = useRef(requestedWindow);
  useLayoutEffect(() => {
    if (requestedWindow !== null) {
      if (lastRequestedWindow.current !== requestedWindow) pendingRefresh.current?.invalidate();
      lastRequestedWindow.current = requestedWindow;
    }
  }, [requestedWindow]);
  useLayoutEffect(() => {
    const scope = {};
    refreshScope.current = scope;
    return () => {
      refreshScope.current = null;
      pendingRefresh.current?.invalidate();
    };
  }, [store, transport, onRefreshBaseline, direction, category]);
  const binding = findingsBinding(baseline, direction, category?.filter);
  useLayoutEffect(() => {
    const sync = () => store.actions.setContext(baseline, transport.getState(), direction, category?.filter, publicationPending);
    const unsubscribe = transport.subscribe(sync); sync();
    const run = pendingRefresh.current;
    if (run?.ready) {
      run.ready = false;
      if (!run.current()) run.finish();
      else {
        try { void Promise.resolve(store.actions.reload()).then(run.finish, run.finish); }
        catch { run.finish(); }
      }
    }
    return unsubscribe;
  }, [baseline, direction, category, store, transport, refreshRevision, blocked, version, publicationPending]);
  useEffect(() => () => store.actions.dispose(), [store]);
  const inbox = useStartupMessage('inbox');
  const connection = useSyncExternalStore(transport.subscribe, () => {
    const current = transport.getState();
    if (current.protocolError?.fatal && !current.protocolError.retryable) return 'failed';
    return current.connection === 'connected' && current.readModelState === 'realtime' ? 'ready' : 'waiting';
  });
  const checking = useStartupState('findings') === 'checking';
  const failed = connection === 'failed';
  // The store sets publicationFailed only while it repeats the lookup of the saved analysis by itself.
  const repeating = !failed && (state.retrying || Boolean(publicationFailed));
  const startup = failed ? null : analytics ?? inbox;
  const failure = startup !== null && isFailure(startup) ? startup : null;
  const opening = startup !== null && !failure;
  usePageStatus(opening ? { label: startup, sentence: 'The page fills in by itself.', waiting: true } : null);
  const results = useRef<HTMLDivElement>(null);
  const directions = useRef<HTMLDivElement>(null);
  const failedDirection = state.failedDirection;
  const restored = state.result?.direction;
  useLayoutEffect(() => {
    if (!restored || restored === direction) return;
    setDirection(restored);
    setCategory(current => state.binding === findingsBinding(baseline, restored, current?.filter) ? current : null);
    if (directions.current?.contains(document.activeElement)) {
      directions.current.querySelector<HTMLButtonElement>(`[value="${restored}"]`)?.focus({ preventScroll: true });
    }
  }, [baseline, restored, state.binding]);
  const pending = !failed && (checking || connection === 'waiting' || publicationPending
    || (baseline && state.binding !== binding) || state.status === 'loading');
  const result = failed ? null : state.result ?? state.retained;
  const changing = Boolean(result && result.direction !== direction);
  const dialog = useFindingSource(state, store.actions, renewing || state.replacing && !changing);
  // The empty places of earlier results also stay under the card of a failure, so a dialog and the focus can come back to them.
  const emptied = renewing || (failure !== null && shownBefore && !result);
  const shown = result !== null || emptied;
  const task = result && shownTask(result);
  const waitingForTopics = task?.availability === 'pending' && !task.complete_messages && !rankRows(task).length;
  const firstInsight = shown && state.firstInsight;
  const insightTitle = firstInsight ? labels.first : labels.seen;
  const choose = (next: Selection) => {
    focusCategory.current = true;
    setCategory(next);
  };
  const close = () => {
    const card = results.current?.querySelector('[data-visual="findings-summary"]');
    const trigger = card?.querySelector<HTMLElement>('[aria-pressed="true"]') ?? card?.querySelector<HTMLElement>('[data-all-topics]');
    setCategory(null);
    if (changing) directions.current?.querySelector<HTMLButtonElement>('[aria-checked="true"]')?.focus();
    else trigger?.focus();
  };
  useLayoutEffect(() => {
    if (category && state.result && state.binding === binding) {
      const task = state.result.tasks.find(t => t.task === category.filter.task);
      if (!task?.rows.some(r => r.category_id === category.filter.category_id && r.supporting_messages)) {
        setCategory(null);
        return;
      }
    }
    if (focusCategory.current) {
      focusCategory.current = false;
      categoryHeading.current?.focus();
    }
  }, [category, state.result, state.binding, binding]);
  async function refresh() {
    const scope = refreshScope.current;
    if (!scope || pendingRefresh.current) return;
    const identity = () => {
      const value = transport.getState();
      return JSON.stringify([value.creatorAccountId, value.session, value.connection, value.readModelState]);
    };
    let original: string | null = null;
    let invalidated = false;
    let finished = false;
    let queued = false;
    let unsubscribe = () => {};
    const release = () => {
      const dispose = unsubscribe;
      unsubscribe = () => {};
      try { dispose(); } catch { /* Cleanup must not strand the refresh. */ }
    };
    const run: RefreshRun = {
      ready: false,
      current: () => {
        try {
          return !finished && !invalidated && pendingRefresh.current === run
            && refreshScope.current === scope && identity() === original;
        } catch { return false; }
      },
      invalidate: () => { invalidated = true; release(); },
      finish: () => {
        if (finished) return;
        finished = true;
        release();
        if (pendingRefresh.current === run) {
          pendingRefresh.current = null;
          if (refreshScope.current) setRefreshing(false);
        }
      },
    };
    pendingRefresh.current = run;
    setRefreshing(true);
    try {
      original = identity();
      unsubscribe = transport.subscribe(() => { if (!run.current()) run.invalidate(); });
      if (onRefreshBaseline) await onRefreshBaseline();
      if (run.current()) {
        run.ready = true;
        queued = true;
        setRefreshRevision(value => value + 1);
      }
    } catch { /* A failed baseline refresh must not reload its previous identity. */ }
    finally {
      if (!queued) run.finish();
    }
  }
  return <Box component="section" aria-label={labels.tab} data-journey-state="findings.controls"
    sx={{ minWidth: 0, overflowWrap: 'anywhere' }}>
    <Covered cover={failure && <StartupCard message={failure} />}><Stack spacing={2}>
    <Stack ref={directions} data-reserved-region="findings-intro">
      <Stack direction="row" sx={{ alignItems: 'center', flexWrap: 'wrap', gap: 1.5,
        '& [role="radio"]': { width: '3.5rem' } }}>
        <Typography variant="body2" color="text.secondary" data-region-content>{labels.direction}</Typography>
        <Switch label={labels.direction} value={direction} change={setDirection} disabled={interrupted}
          options={(Object.keys(from) as FindingsDirection[]).map(id => ({ id, text: from[id] }))} />
      </Stack>
      <Stack role="status" direction="row" sx={{ height: 36, gap: 1, alignItems: 'center' }}>
        {failedDirection && result && <>
          <Typography component="span" variant="body2">Couldn’t show {from[failedDirection]}.</Typography>
          <Button disabled={interrupted} onClick={() => {
            directions.current?.querySelector<HTMLButtonElement>(`[value="${failedDirection}"]`)?.focus();
            setDirection(failedDirection);
          }}>{labels.retry}</Button>
        </>}
      </Stack>
    </Stack>
    <Covered cover={startup !== null && shown && <FindingsCard title={insightTitle} busy silent />}>
      <Stack ref={results} spacing={2}>
        <>
          {shown ? <Stack spacing={2} data-journey-state="findings.results">
            <FindingsSummary key={changing && result?.publication.publication_id !== baseline?.publication_id ? 'stale' : 'current'}
              result={result} title={insightTitle} first={firstInsight} updating={!emptied && state.status === 'loading'} changing={changing}
              selected={category?.filter} choose={choose} />
            {category && <TopicMessages renewing={emptied} category={category} heading={categoryHeading} state={state} changing={changing}
              actions={{ ...store.actions, openSource: dialog.actions.openSource }} close={close} />}
          </Stack>
            : pending || startup ? <FindingsCard title={insightTitle} busy silent={startup !== null} />
              : <FindingsCard title={insightTitle} data-journey-state="findings.unavailable">
                {!failed && state.status === 'building' ? <OnboardingStatus tone="neutral">{labels.waiting}</OnboardingStatus> : <>
                  <OnboardingStatus tone="attention">{repeating ? labels.unavailable + ' ' + labels.keepsTrying : labels.unavailable}</OnboardingStatus>
                  {!repeating && (state.established || state.status === 'error') && (baseline || refreshing) && <Button variant="outlined" disabled={interrupted || refreshing}
                    sx={{ mt: 2, minHeight: 44 }} onClick={() => void refresh()}>{labels.retry}</Button>}
                </>}
              </FindingsCard>}
        </>
        {((baseline && result && !waitingForTopics) || emptied) && <LiteralFindings renewing={emptied} baseline={baseline} direction={direction}
          conversation={null} category={category?.filter} controller={literalsController} transport={transport} />}
      </Stack>
    </Covered></Stack></Covered>
    <MentionEvidenceDialog {...dialog} />
  </Box>;
}
