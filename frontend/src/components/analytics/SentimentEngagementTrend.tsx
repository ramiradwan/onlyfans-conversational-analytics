import { Box, Stack, ToggleButton, ToggleButtonGroup, Typography, styled, useTheme } from '@mui/material';
import { useId, useMemo, useState } from 'react';

import {
  formatDateLabel,
  formatRatioPercent,
  formatSentimentScore,
  sentimentLabel,
  type AnalyticsTrendPoint,
} from '../../analytics';
import { useResultLayout } from '../../hooks/useStartupMessage';
import { componentTokens } from '../../theme';
import { lineArrival, pointArrival } from '../../theme/presentationMotion';
import { ResultSlot } from '../ui/ResultSlot';
import { ChartShape, LabelShape, ValueShape } from '../ui/Skeletons';

const WIDTH = 640;
const HEIGHT = 260;
// Keep the negative tick label inside the clipped plot at narrow widths and
// enlarged text. SVG coordinates shrink with the plot; HTML labels do not.
const LEFT = 64;
const RIGHT = 28;
const TOP = 18;
const BOTTOM = 38;
const PLOT_WIDTH = WIDTH - LEFT - RIGHT;
const PLOT_HEIGHT = HEIGHT - TOP - BOTTOM;
const ZERO_Y = TOP + PLOT_HEIGHT / 2;

type Polarity = 'positive' | 'neutral' | 'negative' | 'engagement';

interface ActivePoint {
  series: 'sentiment' | 'engagement';
  index: number;
  left: number;
  top: number;
  label: string;
}

const Plot = styled(Box)(({ theme }) => ({
  backgroundColor: theme.vars.palette.background.paper,
  borderRadius: theme.shape.borderRadius,
  height: componentTokens.analytics.chartHeight,
  minHeight: componentTokens.analytics.chartHeight,
  overflow: 'hidden',
  position: 'relative',
  '& path': lineArrival,
}));

const ChartSvg = styled('svg')({
  display: 'block',
  height: '100%',
  inset: 0,
  overflow: 'visible',
  position: 'absolute',
  width: '100%',
});

const AxisLabel = styled('span')(({ theme }) => ({
  color: theme.vars.palette.text.secondary,
  fontSize: theme.typography.pxToRem(12),
  lineHeight: 1,
  pointerEvents: 'none',
  position: 'absolute',
  transform: 'translate(-100%, -50%)',
}));

const MarkButton = styled('button', {
  shouldForwardProp: (property) => property !== '$polarity',
})<{ $polarity: Polarity }>(({ theme, $polarity }) => {
  const color =
    $polarity === 'positive'
      ? theme.vars.palette.chart.positive
      : $polarity === 'negative'
        ? theme.vars.palette.chart.negative
        : theme.vars.palette.chart.neutral;
  // Markers stay hidden except on the latest point, hover, and keyboard focus.
  const reveal = {
    opacity: 1,
  };
  return {
    alignItems: 'center',
    appearance: 'none',
    background: 'transparent',
    border: 0,
    color,
    cursor: 'help',
    display: 'flex',
    height: componentTokens.analytics.markHitTarget,
    justifyContent: 'center',
    margin: 0,
    padding: 0,
    position: 'absolute',
    transform: 'translate(-50%, -50%)',
    width: componentTokens.analytics.markHitTarget,
    zIndex: 2,
    '&::before': {
      backgroundColor: theme.vars.palette.background.paper,
      border: `2px solid ${color}`,
      borderRadius: $polarity === 'neutral' ? Number(theme.shape.borderRadius) / 2 : '50%',
      content: '""',
      height: componentTokens.analytics.markSize,
      opacity: 0,
      position: 'absolute',
      transition: theme.transitions.create('opacity', { duration: theme.transitions.duration.shorter }),
      width: componentTokens.analytics.markSize,
    },
    '& .chart-marker-symbol': {
      opacity: 0,
      transition: theme.transitions.create('opacity', { duration: theme.transitions.duration.shorter }),
    },
    '&[data-emphasized="true"]::before, &:hover::before, &:focus-visible::before': reveal,
    '&[data-emphasized="true"] .chart-marker-symbol, &:hover .chart-marker-symbol, &:focus-visible .chart-marker-symbol': reveal,
    '&[data-endpoint="true"]::before': {
      backgroundColor: theme.vars.palette.measurement.main,
      border: `${componentTokens.analytics.latestMarkRingWidth}px solid ${theme.vars.palette.background.paper}`,
      borderRadius: '50%',
      height: componentTokens.analytics.latestMarkSize,
      width: componentTokens.analytics.latestMarkSize,
      boxSizing: 'content-box',
      ...pointArrival,
    },
    '&[data-endpoint="true"] .chart-marker-symbol': { color: theme.vars.palette.measurement.contrastText, transform: 'none' },
    '&:focus-visible': {
      borderRadius: '50%',
      outline: `2px solid ${theme.vars.palette.primary.main}`,
      outlineOffset: 0,
    },
  };
});

const MarkerSymbol = styled('span')(({ theme }) => ({
  color: 'currentColor',
  fontSize: theme.typography.pxToRem(10),
  fontWeight: theme.typography.fontWeightBold,
  lineHeight: 1,
  position: 'relative',
  transform: 'translateY(-1px)',
  zIndex: 1,
}));

const TooltipBox = styled(Box)(({ theme }) => ({
  backgroundColor: theme.vars.palette.background.paper,
  border: `1px solid ${theme.vars.palette.divider}`,
  borderRadius: theme.shape.borderRadius,
  boxShadow: theme.vars.palette.surface.elevation,
  maxWidth: theme.spacing(28),
  padding: theme.spacing(1, 1.5),
  pointerEvents: 'none',
  position: 'absolute',
  transform: 'translate(-50%, calc(-100% - 8px))',
  zIndex: theme.zIndex.tooltip,
}));

const Legend = styled(Stack)(({ theme }) => ({
  alignItems: 'center',
  flexDirection: 'row',
  flexWrap: 'wrap',
  gap: theme.spacing(2),
}));

const LegendItem = styled(Stack)(({ theme }) => ({
  alignItems: 'center',
  flexDirection: 'row',
  gap: theme.spacing(0.75),
}));

const LegendLine = styled('span', {
  shouldForwardProp: (property) => property !== '$color',
})<{ $color: string }>(({ $color }) => ({
  backgroundColor: $color,
  borderRadius: componentTokens.analytics.dataEndRadius,
  display: 'inline-block',
  height: 2,
  width: 24,
}));

const DateExtent = styled(Stack)(({ theme }) => ({
  flexDirection: 'row',
  justifyContent: 'space-between',
  paddingInline: theme.spacing(1),
}));

const TableScroller = styled(Box)(({ theme }) => ({
  overflowX: 'auto',
  '& table': {
    borderCollapse: 'collapse',
    fontSize: theme.typography.body2.fontSize,
    width: '100%',
  },
  '& th, & td': {
    borderBottom: `1px solid ${theme.vars.palette.divider}`,
    padding: theme.spacing(1),
    textAlign: 'start',
  },
  '& th': {
    color: theme.vars.palette.text.secondary,
    fontWeight: theme.typography.fontWeightMedium,
  },
  '& td:not(:first-of-type)': {
    fontVariantNumeric: 'tabular-nums',
  },
}));

function xFor(index: number, count: number): number {
  if (count <= 1) return LEFT + PLOT_WIDTH / 2;
  return LEFT + (index / (count - 1)) * PLOT_WIDTH;
}

function yForSentiment(value: number): number {
  return TOP + ((1 - value) / 2) * PLOT_HEIGHT;
}

function yForRatio(value: number): number {
  return TOP + (1 - value) * PLOT_HEIGHT;
}

function linePath(points: readonly AnalyticsTrendPoint[], ratio = false): string {
  return points
    .map((point, index) => {
      const x = xFor(index, points.length);
      const y = ratio ? yForRatio(point.value) : yForSentiment(point.value);
      return `${index === 0 ? 'M' : 'L'} ${x.toFixed(2)} ${y.toFixed(2)}`;
    })
    .join(' ');
}

function areaPath(points: readonly AnalyticsTrendPoint[]): string {
  if (points.length === 0) return '';
  const firstX = xFor(0, points.length);
  const lastX = xFor(points.length - 1, points.length);
  return `${linePath(points)} L ${lastX.toFixed(2)} ${ZERO_Y.toFixed(2)} L ${firstX.toFixed(2)} ${ZERO_Y.toFixed(2)} Z`;
}

function pointPolarity(value: number): Polarity {
  if (value > 0.05) return 'positive';
  if (value < -0.05) return 'negative';
  return 'neutral';
}

function markerSymbol(polarity: Polarity): string {
  if (polarity === 'positive') return '+';
  if (polarity === 'negative') return '−';
  if (polarity === 'neutral') return '•';
  return '×';
}

export interface SentimentEngagementTrendProps {
  sentiment: readonly AnalyticsTrendPoint[] | null;
  engagement?: readonly AnalyticsTrendPoint[];
}

export function SentimentEngagementTrend({
  sentiment: values,
  engagement,
}: SentimentEngagementTrendProps) {
  const theme = useTheme();
  const tooltipId = useId().replace(/:/g, '') + '-tooltip';
  const [active, setActive] = useState<ActivePoint | null>(null);
  const [view, setView] = useState<'chart' | 'table'>('chart');
  const engagementByDate = useMemo(
    () => new Map((engagement ?? []).map((point) => [point.at, point])),
    [engagement],
  );

  const sentiment = values ?? [];
  if (!values && active) setActive(null);
  if (useResultLayout(values ? sentiment.length === 0 : null, false)) {
    return <ResultSlot empty={!values} placeholder={<LabelShape />}><Typography sx={{ color: 'text.secondary' }}>Nothing to show for these dates.</Typography></ResultSlot>;
  }

  const latestSentiment = sentiment[sentiment.length - 1];
  const latestEngagement = engagement?.[engagement.length - 1];

  return (
    <Stack spacing={1.5}>
      <Stack
        direction="row"
        spacing={1.5}
        useFlexGap
        sx={{ alignItems: 'center', flexWrap: 'wrap', justifyContent: 'space-between' }}
      >
        <ResultSlot empty={!values} inline placeholder={<ValueShape variant="insight" />}>
        {values && <Legend aria-label={engagement?.length ? 'Chart legend' : 'Series label'}>
          <LegendItem>
            {latestEngagement && <LegendLine $color={theme.vars.palette.chart.sentiment} aria-hidden="true" />}
            <Box data-visual="latest-tone" sx={{ display: 'flex', alignItems: 'baseline', flexWrap: 'wrap', columnGap: 1.5 }}>
              <Typography component="span" variant="detailLabel" sx={{ color: 'text.secondary' }}>
                Tone: {sentimentLabel(latestSentiment.value)}{' '}
              </Typography>
              <Typography component="span" variant="insight" sx={{ color: 'measurement.dark' }}>
                {formatSentimentScore(latestSentiment.value)}
              </Typography>
            </Box>
          </LegendItem>
          {latestEngagement && (
            <LegendItem>
              <LegendLine $color={theme.vars.palette.chart.neutral} aria-hidden="true" />
              <Typography variant="caption">
                Engagement: {formatRatioPercent(latestEngagement.value)}
              </Typography>
            </LegendItem>
          )}
        </Legend>}
        </ResultSlot>
        <ToggleButtonGroup
          aria-label="View"
          exclusive
          onChange={(_event, next: 'chart' | 'table' | null) => {
            if (next !== null) {
              setActive(null);
              setView(next);
            }
          }}
          size="small"
          value={view}
        >
          <ToggleButton value="chart">Chart</ToggleButton>
          <ToggleButton value="table">Table</ToggleButton>
        </ToggleButtonGroup>
      </Stack>

      <Box data-reserved-region="tone-view" data-region-role="scroll" sx={{ height: componentTokens.analytics.chartHeight + 32, overflowY: 'auto', scrollbarGutter: 'stable' }}>
      <ResultSlot empty={!values} placeholder={<ChartShape />}>
      {values && (view === 'chart' ? (
        <>
          <Plot>
            <ChartSvg
              viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
              preserveAspectRatio="none"
              role="img"
              aria-label="Message tone over time, from negative one to positive one"
            >
              {[1, -1].map((tick) => {
                const y = yForSentiment(tick);
                return (
                  <line
                    key={tick}
                    x1={LEFT}
                    x2={WIDTH - RIGHT}
                    y1={y}
                    y2={y}
                    stroke={theme.vars.palette.chart.grid}
                    strokeWidth="1"
                    vectorEffect="non-scaling-stroke"
                  />
                );
              })}
              <line
                x1={LEFT}
                x2={WIDTH - RIGHT}
                y1={ZERO_Y}
                y2={ZERO_Y}
                data-visual="tone-baseline"
                stroke={theme.vars.palette.chart.baseline}
                strokeWidth="1"
                strokeDasharray="4 4"
                vectorEffect="non-scaling-stroke"
              />
              <line
                x1={LEFT}
                x2={LEFT}
                y1={TOP}
                y2={HEIGHT - BOTTOM}
                stroke={theme.vars.palette.chart.grid}
                strokeWidth="1"
                vectorEffect="non-scaling-stroke"
              />
              <path d={areaPath(sentiment)} fill={theme.vars.palette.chart.area} />
              <path
                d={linePath(sentiment)}
                fill="none"
                stroke={theme.vars.palette.chart.sentiment}
                strokeLinecap="round"
                strokeLinejoin="round"
                strokeWidth="2.5"
                vectorEffect="non-scaling-stroke"
              />
              {engagement?.length ? (
                <path
                  d={linePath(engagement, true)}
                  fill="none"
                  stroke={theme.vars.palette.chart.neutral}
                  strokeDasharray="6 4"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  strokeWidth="1.5"
                  vectorEffect="non-scaling-stroke"
                />
              ) : null}
            </ChartSvg>

            {[1, 0, -1].map((tick) => (
              <AxisLabel
                key={'axis-' + tick}
                aria-hidden="true"
                style={{
                  left: `${((LEFT - 10) / WIDTH) * 100}%`,
                  top: `${(yForSentiment(tick) / HEIGHT) * 100}%`,
                }}
              >
                {tick > 0 ? '+1' : String(tick)}
              </AxisLabel>
            ))}

            {sentiment.map((point, index) => {
              const x = xFor(index, sentiment.length);
              const y = yForSentiment(point.value);
              const polarity = pointPolarity(point.value);
              const label = `${formatDateLabel(point.at)}: ${sentimentLabel(point.value)} tone, ${formatSentimentScore(point.value)}, ${point.sampleCount} messages`;
              return (
                <MarkButton
                  key={'sentiment-' + point.at}
                  type="button"
                  $polarity={polarity}
                  aria-label={label}
                  aria-describedby={active?.series === 'sentiment' && active.index === index ? tooltipId : undefined}
                  data-emphasized={index === sentiment.length - 1 ? 'true' : undefined}
                  data-endpoint={index === sentiment.length - 1 ? 'true' : undefined}
                  data-hit-target={componentTokens.analytics.markHitTarget}
                  style={{ left: `${(x / WIDTH) * 100}%`, top: `${(y / HEIGHT) * 100}%` }}
                  onMouseEnter={() => setActive({ series: 'sentiment', index, left: x, top: y, label })}
                  onMouseLeave={() => setActive(null)}
                  onFocus={() => setActive({ series: 'sentiment', index, left: x, top: y, label })}
                  onBlur={() => setActive(null)}
                  onKeyDown={(event) => {
                    if (event.key === 'Escape') setActive(null);
                  }}
                >
                  <MarkerSymbol className="chart-marker-symbol" aria-hidden="true">{markerSymbol(polarity)}</MarkerSymbol>
                </MarkButton>
              );
            })}

            {engagement?.map((point, index) => {
              const x = xFor(index, engagement.length);
              const y = yForRatio(point.value);
              const label = `${formatDateLabel(point.at)}: engagement ${formatRatioPercent(point.value)}, ${point.sampleCount} observations`;
              return (
                <MarkButton
                  key={'engagement-' + point.at}
                  type="button"
                  $polarity="engagement"
                  aria-label={label}
                  aria-describedby={active?.series === 'engagement' && active.index === index ? tooltipId : undefined}
                  data-emphasized={index === engagement.length - 1 ? 'true' : undefined}
                  data-hit-target={componentTokens.analytics.markHitTarget}
                  style={{ left: `${(x / WIDTH) * 100}%`, top: `${(y / HEIGHT) * 100}%` }}
                  onMouseEnter={() => setActive({ series: 'engagement', index, left: x, top: y, label })}
                  onMouseLeave={() => setActive(null)}
                  onFocus={() => setActive({ series: 'engagement', index, left: x, top: y, label })}
                  onBlur={() => setActive(null)}
                >
                  <MarkerSymbol className="chart-marker-symbol" aria-hidden="true">{markerSymbol('engagement')}</MarkerSymbol>
                </MarkButton>
              );
            })}

            {active && (
              <TooltipBox
                id={tooltipId}
                role="tooltip"
                style={{
                  left: `${Math.min(90, Math.max(10, (active.left / WIDTH) * 100))}%`,
                  top: `${Math.max(18, (active.top / HEIGHT) * 100)}%`,
                }}
              >
                <Typography variant="caption">{active.label}</Typography>
              </TooltipBox>
            )}
          </Plot>

          <DateExtent aria-hidden="true">
            <Typography variant="caption" sx={{ color: 'text.secondary' }}>
              {formatDateLabel(sentiment[0].at)}
            </Typography>
            <Typography variant="caption" sx={{ color: 'text.secondary' }}>
              {formatDateLabel(latestSentiment.at)}
            </Typography>
          </DateExtent>
        </>
      ) : (
        <TableScroller data-region-content>
          <table aria-label="Message tone over time data">
            <thead>
              <tr>
                <th scope="col">Date</th>
                <th scope="col">Tone (−1 to +1)</th>
                <th scope="col">Messages</th>
                {engagement?.length ? <th scope="col">Engagement</th> : null}
              </tr>
            </thead>
            <tbody>
              {sentiment.map((point) => (
                <tr key={point.at}>
                  <td>{formatDateLabel(point.at)}</td>
                  <td>{sentimentLabel(point.value)} · {formatSentimentScore(point.value)}</td>
                  <td>{point.sampleCount}</td>
                  {engagement?.length ? (
                    <td>
                      {engagementByDate.has(point.at)
                        ? formatRatioPercent(engagementByDate.get(point.at)?.value ?? 0)
                        : '—'}
                    </td>
                  ) : null}
                </tr>
              ))}
            </tbody>
          </table>
        </TableScroller>
      ))}
      </ResultSlot>
      </Box>
    </Stack>
  );
}
