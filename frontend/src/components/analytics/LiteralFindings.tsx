import { Box, Button, Popover, Stack, TableBody, TableCell, TableContainer, TableRow, Typography } from '@mui/material';
import { useEffect, useId, useMemo, useState } from 'react';
import { useStore } from 'zustand';

import { ChartPanel } from './ChartPanel';
import { MessageCard } from './MessageCard';
import { ReadingTable } from './ReadingTable';
import type { FindingsCategoryFilter, FindingsDirection } from '../../analytics/findingsContract';
import type { FindingsScope } from '../../analytics/findingsPublication';
import { formatCount } from '../../analytics/formatAnalytics';
import { literalOffsetCeiling, subjectKey } from '../../analytics/literalsContract';
import { useInterrupted } from '../../hooks/useInterrupted';
import { useFindingSource, useSavedResults } from '../../hooks/useStartupMessage';
import { createLiteralsStore, literalsBinding, type LiteralsStore } from '../../store/literalsStore';
import type { BridgeTransportStore } from '../../store/transportStore';
import { useOpenUncovered } from '../ui/Covered';
import { Missing, ReadSign } from '../ui/Missing';
import { ResultSlot } from '../ui/ResultSlot';
import { FindingsTableSkeleton } from '../ui/Skeletons';
import { WaitingWords } from '../ui/StartupStatus';

interface Props {
  renewing?: boolean;
  baseline: FindingsScope | null; direction: FindingsDirection; conversation: string | null;
  category?: FindingsCategoryFilter | null; controller?: LiteralsStore;
  transport: Pick<BridgeTransportStore, 'getState' | 'subscribe'>;
}
export function LiteralFindings({ renewing, baseline, direction, conversation, category, controller, transport }: Props) {
  const store = useMemo(() => controller ?? createLiteralsStore(), [controller]);
  const state = useStore(store); const binding = literalsBinding(baseline, direction, conversation, category);
  const { version, blocked, renewing: loading } = useSavedResults('topics', Boolean(state.result), Boolean(renewing || state.status === 'loading'));
  useEffect(() => {
    const sync = () => store.actions.setContext(baseline, transport.getState(), direction, conversation, category);
    const stop = transport.subscribe(sync); sync();
    return stop;
  }, [baseline, direction, conversation, category, store, transport, version, blocked]);
  useEffect(() => () => store.actions.dispose(), [store]);
  const result = state.binding === binding ? state.result : null;
  const rows = result?.row_page; const evidence = result?.evidence_page;
  const dialog = useFindingSource(state, store.actions, loading || Boolean(renewing)
    || Boolean(result && (state.status === 'error' || result.publication.publication_id !== baseline?.publication_id)));
  const showType = rows?.items.some(row => row.label_status === 'resolved');
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const detailsOpen = useOpenUncovered(Boolean(anchor));
  const title = useId();
  const interrupted = useInterrupted(transport);
  const coverage = result?.extraction;
  const groups = result?.normalization_coverage;
  useEffect(() => { if (!coverage && !loading) setAnchor(null); }, [coverage, loading]);
  const failure = state.failure && { missing: 'phrases' as const, ...state.failure };
  return <ChartPanel action={<ReadSign failure={failure} retained={Boolean(result) && !loading} />} title="Phrases in messages" description="See which phrases come up most often. Quotes keep the original spelling.">
    <Stack spacing={1.5}><Box><WaitingWords renewing={loading} silent={renewing}>Loading saved phrases…</WaitingWords><ResultSlot empty={loading}><Stack spacing={1.5} sx={{ fontVariantNumeric: 'tabular-nums' }}>
      {!result && (state.status === 'loading' || failure) && <Missing failure={failure}><FindingsTableSkeleton failed={Boolean(failure)} /></Missing>}
      {(baseline || renewing) && !result && state.status === 'idle' && <Stack direction="row">
        <Button size="small" variant="outlined" disabled={interrupted} onClick={() => void store.actions.load()}>Show phrases</Button>
      </Stack>}
      {result?.availability === 'unavailable' && <Typography role="status">{result.unavailable_reason === 'task_not_declared'
        ? 'This report does not include phrases.' : result.unavailable_reason === 'capacity'
          ? 'There was not enough space to group the phrases. Saved mentions are still available.' : 'Phrases could not be grouped. Saved mentions are still available.'}</Typography>}
      {result?.availability === 'available' && rows && evidence && <>
        <TableContainer tabIndex={0} role="region" aria-label="Scroll through phrases" sx={{ maxHeight: '24rem' }}><ReadingTable title="Phrases in messages"
          labels={['Phrase', ...showType ? ['Type'] : [], 'Conversations', 'Messages', 'Mentions', 'Read', 'Quotes']}>
          <TableBody>{rows.items.map((row, index) => {
            const open = result.subject_id === row.subject_id && result.category_id === row.category_id;
            return <TableRow key={JSON.stringify([row.subject_id, row.category_id])}>
            <TableCell sx={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{row.literal_key}</TableCell>
            {showType && <TableCell>{row.label_status === 'id_only' ? 'Unknown type' : row.display_label}</TableCell>}
            <TableCell>{formatCount(row.supporting_conversations)}</TableCell><TableCell>{formatCount(row.supporting_messages)}</TableCell><TableCell>{formatCount(row.occurrences)}</TableCell>
            <TableCell>{formatCount(row.complete_supporting_messages)} / {formatCount(row.partial_supporting_messages)}</TableCell>
            <TableCell><Button data-result-key={subjectKey(row.literal_key)} size="small" variant="outlined" sx={{ minWidth: '7.5rem' }} aria-label={`${open ? 'Show all quotes instead of' : 'Show quotes for'} ${row.literal_key} · Row ${rows.offset + index + 1}`} aria-pressed={open} disabled={interrupted} aria-disabled={state.status === 'loading'} onClick={() => state.status !== 'loading' && void store.actions.selectValue(open ? null : row.subject_id, open ? null : row.category_id)}>{open ? 'Show all quotes' : 'Show quotes'}</Button></TableCell>
          </TableRow>;
          })}</TableBody>
        </ReadingTable></TableContainer>
        <Typography variant="body2" color="text.secondary">
          {category && 'Filtering by topic shows phrases and quotes from messages about that topic. '}Choosing a phrase narrows only the quotes.
        </Typography>
        {!rows.total && <Typography variant="body2" sx={{ color: 'text.secondary' }}>No grouped phrases in these messages.</Typography>}
        <Stack direction="row" spacing={1} useFlexGap sx={{ alignItems: 'center', flexWrap: 'wrap' }}>
          <Button size="small" variant="outlined" disabled={interrupted || rows.offset === 0} onClick={() => void store.actions.pageRows(Math.max(0, rows.offset - rows.limit))}>Previous phrases</Button>
          <Button size="small" variant="outlined" disabled={interrupted || !rows.has_more || rows.offset + rows.limit > literalOffsetCeiling} onClick={() => void store.actions.pageRows(rows.offset + rows.limit)}>Next phrases</Button>
          <Typography variant="caption" sx={{ color: 'text.secondary', ml: 0.5 }}>Phrases {formatCount(rows.offset + (rows.items.length ? 1 : 0))}–{formatCount(rows.offset + rows.items.length)} of {formatCount(rows.total)}.</Typography>
        </Stack>
        {state.status === 'loading' && result.publication.publication_id === baseline?.publication_id ? <Typography role="status">Opening quotes…</Typography> : <>
        {result.subject_id && <Typography role="status">Quotes for the selected phrase. <Button size="small" variant="outlined" sx={{ ml: 1 }} disabled={interrupted} onClick={() => void store.actions.selectValue(null)}>Show all quotes</Button></Typography>}
        <Typography variant="caption" sx={{ color: 'text.secondary' }}>Quotes {formatCount(evidence.offset + (evidence.items.length ? 1 : 0))}–{formatCount(evidence.offset + evidence.items.length)} of {formatCount(evidence.total)}.</Typography>
        {!evidence.items.length && <Typography variant="body2" sx={{ color: 'text.secondary' }}>No quotes on this page.</Typography>}
        <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
          {evidence.items.map((item, index) => <Button key={JSON.stringify([item.reference.conversation_ref, item.reference.message_ref, item.reference.span])} data-result-key={JSON.stringify([item.reference.conversation_ref, item.reference.message_ref, item.reference.span])} size="small" variant="outlined" disabled={interrupted} onClick={() => void dialog.actions.openSource(item.reference)}>
            Quote {evidence.offset + index + 1}: {item.assessment === 'complete' ? 'message read in full' : 'message partly read'}
          </Button>)}
        </Stack>
        <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
          <Button size="small" variant="outlined" disabled={interrupted || evidence.offset === 0} onClick={() => void store.actions.pageEvidence(Math.max(0, evidence.offset - evidence.limit))}>Previous quotes</Button>
          <Button size="small" variant="outlined" disabled={interrupted || !evidence.has_more || evidence.offset + evidence.limit > literalOffsetCeiling} onClick={() => void store.actions.pageEvidence(evidence.offset + evidence.limit)}>Next quotes</Button>
        </Stack>
        </>}
      </>}
      </Stack></ResultSlot></Box>
      {(coverage || loading) && <Stack direction="row">
        <Button size="small" aria-haspopup="dialog" aria-expanded={Boolean(anchor)}
          onClick={event => setAnchor(event.currentTarget)}>Report details</Button>
        <Popover open={detailsOpen} anchorEl={anchor} onClose={() => setAnchor(null)}
          anchorOrigin={{ vertical: 'bottom', horizontal: 'left' }}
          slotProps={{ paper: { role: 'dialog', 'aria-labelledby': title, sx: { p: 2, maxWidth: 'min(28rem, calc(100% - 32px))' } } }}>
          <Stack spacing={1} sx={{ fontVariantNumeric: 'tabular-nums' }}>
            <Typography id={title} component="h3" variant="subtitle1">Report details</Typography>
            <Typography variant="body2">These counts cover all messages in the report before you {category && 'filter by topic or '}choose a phrase. Capitalization can vary.</Typography>
            <ResultSlot empty={loading}>{coverage && <Stack spacing={1}>
            <Typography variant="body2">{formatCount(coverage.eligible_messages)} messages to read · {formatCount(coverage.complete_messages)} read in full · {formatCount(coverage.partial_messages)} partly read</Typography>
            <Typography variant="body2">{formatCount(coverage.pending_messages)} waiting · {formatCount(coverage.failed_messages)} couldn’t be read · {formatCount(coverage.unsupported_messages)} the app can’t read · {formatCount(coverage.uncertain_messages)} with unclear results</Typography>
            {!coverage.scan_complete && <Typography variant="body2">Only part of the saved history has been read.</Typography>}
            {groups && <Typography variant="body2">{formatCount(groups.mapped_occurrences)} of {formatCount(groups.eligible_occurrences)} mentions grouped · {formatCount(groups.unrepresentable_occurrences)} could not be grouped · {formatCount(groups.supporting_messages)} messages</Typography>}
            </Stack>}</ResultSlot>
            <Typography variant="body2">Counts include only mentions found so far. Ungrouped mentions stay in the saved results.</Typography>
            <Button onClick={() => setAnchor(null)}>Close</Button>
          </Stack>
        </Popover>
      </Stack>}
    </Stack>
    <MessageCard origin="topics" {...dialog} />
  </ChartPanel>;
}
