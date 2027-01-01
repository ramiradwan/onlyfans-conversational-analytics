import { Box, Stack, Typography, styled } from '@mui/material';
import type { CSSProperties, ReactNode } from 'react';

import {
  formatCount,
  formatPercentValue,
  type AnalyticsTopicMetric,
} from '../../analytics';
import { componentTokens, layoutTokens } from '../../theme';
import { barArrival } from '../../theme/presentationMotion';
import { ReadShape } from '../ui/ReadShape';
import { ReservedRegion } from '../ui/ReservedRegion';
import { ResultSlot } from '../ui/ResultSlot';

// The table shows once its panel holds topicTableMinWidth, and the list shows below that.
const tableFits = `@container topics (min-width: ${componentTokens.analytics.topicTableMinWidth})`;

/**
 * Heights of the topics region. Padding stays fixed while text scales, so each size counts both and cuts a row at the
 * same place at any text size. A listed topic is 41px and 3.75rem, a table row 17px and 1.3125rem, and the table header
 * 17px and 2.0625rem.
 */
export const topicRegionSize = {
  list: 'calc(4.35 * (41px + 3.75rem))',
  table: 'calc(17px + 2.0625rem + 7.5 * (17px + 1.3125rem))',
};

const WideTopics = styled(Box)(({ theme }) => ({
  display: 'none',
  [tableFits]: { display: 'block' },
  '& table': {
    display: 'grid',
    gridTemplateColumns: componentTokens.analytics.topicColumns,
    fontSize: theme.typography.body2.fontSize,
    width: '100%',
  },
  '& thead, & tbody, & tr': { display: 'grid', gridColumn: '1 / -1', gridTemplateColumns: 'subgrid' },
  '& th, & td': {
    minWidth: 0,
    alignContent: 'center',
    borderBottom: `1px solid ${theme.vars.palette.divider}`,
    padding: theme.spacing(1, 1.25),
    textAlign: 'start',
    verticalAlign: 'middle',
  },
  '& th': {
    ...theme.typography.tableHeading,
    color: theme.vars.palette.text.muted,
  },
  '& td:not(:first-of-type)': {
    ...theme.typography.numericBody,
  },
}));

const NarrowTopics = styled('div')({
  '& ul': { listStyle: 'none', margin: 0, padding: 0 },
  [tableFits]: { display: 'none' },
});

const NarrowTopic = styled('li')(({ theme }) => ({
  borderBottom: `1px solid ${theme.vars.palette.divider}`,
  display: 'grid',
  gap: theme.spacing(0.75),
  padding: theme.spacing(1.75, 0),
}));

const change = 'Change from first\u00a0half';

interface TopicRow {
  id: string;
  name: ReactNode;
  /** The part of its track that the bar fills, in percent. */
  bar: number;
  /** The values, or null while they are still coming. */
  values: { count: string; share: string; trend: string } | null;
}

// Rows as high as the finished ones, so the topics take their places.
const comingRows: TopicRow[] = ['6.5em', '5em', '7.5em', '5.5em', '6em'].map((width, index) =>
  ({ id: width, name: <ReadShape kind="text" width={width} step={index} />, bar: 0, values: null }));

function topicRows(topics: readonly AnalyticsTopicMetric[]): TopicRow[] {
  const maximum = Math.max(1, ...topics.map((topic) => topic.volume));
  return topics.map((topic) => ({ id: topic.id, name: topic.label, bar: (topic.volume / maximum) * 100, values: {
    count: formatCount(topic.volume), share: formatPercentValue(topic.sharePercent),
    trend: topic.trendPercent === null ? '—' : formatPercentValue(topic.trendPercent),
  } }));
}

const MagnitudeCell = styled(Box, { shouldForwardProp: (p) => p !== '$labelled' })<{ $labelled?: boolean }>(({ theme, $labelled }) => ({
  alignItems: 'center',
  display: 'grid',
  gap: theme.spacing(1),
  minWidth: 0,
  gridTemplateColumns: $labelled ? 'minmax(0, 1fr) minmax(0, calc(var(--topic-count-width) + 9ch))' : 'minmax(0, 1fr) var(--topic-count-width)',
}));

const BarTrack = styled(Box)(({ theme }) => ({
  backgroundColor: theme.vars.palette.surface.subtle,
  height: componentTokens.analytics.barThickness,
  minWidth: 0,
  borderRadius: `${layoutTokens.radius.pill}px`,
  overflow: 'hidden',
}));

const Bar = styled(Box)(({ theme }) => ({
  backgroundColor: theme.vars.palette.measurement.main,
  borderRadius: 'inherit',
  height: '100%',
  ...barArrival,
}));

const NarrowMetadata = styled(Stack)(({ theme }) => ({
  color: theme.vars.palette.text.secondary,
  flexDirection: 'row',
  justifyContent: 'space-between',
  gap: theme.spacing(2),
  '& .MuiTypography-root': {
    fontVariantNumeric: 'tabular-nums',
  },
}));

export interface TopicsTableProps {
  topics: readonly AnalyticsTopicMetric[] | null;
}

export function TopicsTable({ topics }: TopicsTableProps) {
  const rows = topics ? topicRows(topics) : comingRows;
  const countWidth = `${Math.max(3, ...rows.map(({ values }) => values?.count.length ?? 0))}ch`;
  const columnStyle = { '--topic-count-width': countWidth } as CSSProperties;
  const track = (bar: number, step: number) => <BarTrack aria-hidden="true" data-visual="topic-track">{topics ? <Bar style={{ width: `${bar}%` }} /> : <ReadShape kind="bar" step={step} />}</BarTrack>;

  const list = (
    <ul aria-label="Topics">
      {rows.map(({ id, name, bar, values }, index) => (
        <NarrowTopic key={id}>
          <Typography component="p" variant="subtitle2">{name}</Typography>
          <MagnitudeCell $labelled>
            {track(bar, index)}
            <Typography component="span" variant="body2" sx={{ fontVariantNumeric: 'tabular-nums' }}>
              {values ? <><Typography component="span" variant="numericBody">{values.count}</Typography> messages</> : '\u00a0'}
            </Typography>
          </MagnitudeCell>
          <NarrowMetadata>
            <Typography variant="caption">{values ? `Share ${values.share}` : '\u00a0'}</Typography>
            <Typography variant="caption">{values && `${change} ${values.trend}`}</Typography>
          </NarrowMetadata>
        </NarrowTopic>
      ))}
    </ul>
  );
  const table = (
    <table aria-label="Topics" role="table">
      <thead>
        <tr role="row">
          <th scope="col">Topic</th>
          <th scope="col">Messages</th>
          <th scope="col">Share</th>
          <th scope="col">{change}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map(({ id, name, bar, values }, index) => (
          <tr role="row" key={id}>
            <td>{name}</td>
            <td>
              <MagnitudeCell>
                {track(bar, index)}
                <Typography component="span" variant="numericBody">{values?.count ?? '\u00a0'}</Typography>
              </MagnitudeCell>
            </td>
            <td>{values?.share ?? <ReadShape kind="text" width={44} step={index} />}</td>
            <td>{values?.trend ?? <ReadShape kind="text" width={52} step={index} />}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
  // While they are coming, the rows stay in view when the list is scrolled.
  const shown = (rowsOf: ReactNode) => <ResultSlot empty={!topics} placeholder={<Box sx={{ position: 'sticky', top: 0 }}>{rowsOf}</Box>}>{rowsOf}</ResultSlot>;
  if (topics && !topics.length) return <Typography sx={{ color: 'text.secondary' }}>No topics found for these dates.</Typography>;
  // A scrolling list shows part of its next row. The list keeps one size whatever the topic count, so new dates
  // move nothing below it.
  return (
    <Box sx={{ containerName: 'topics', containerType: 'inline-size' }}>
    <ReservedRegion id="topics-list" scrollLabel="Scroll through topics" regionRole="scroll" size={{ xs: topicRegionSize.list }} sx={{ [tableFits]: { blockSize: topicRegionSize.table } }}>
      <NarrowTopics data-region-content style={columnStyle}>
        {shown(list)}
      </NarrowTopics>

      <WideTopics data-region-content style={columnStyle}>
        {shown(table)}
      </WideTopics>
    </ReservedRegion>
    </Box>
  );
}
