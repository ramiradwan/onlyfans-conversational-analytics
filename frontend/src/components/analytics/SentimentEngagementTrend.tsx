import { Box, Stack, ToggleButton, ToggleButtonGroup, Typography, styled, useTheme } from '@mui/material';
import { useId, useState } from 'react';

import {
  formatDateLabel,
  formatDay,
  formatSentimentScore,
  sentimentLabel,
  type AnalyticsToneDays,
} from '../../analytics';
import { componentTokens } from '../../theme';
import { appear, lineArrival, pointArrival } from '../../theme/presentationMotion';
import { ResultSlot } from '../ui/ResultSlot';
import { ComingValue } from '../ui/Skeletons';

const WIDTH = 640;
const HEIGHT = 260;
// Keep the negative tick label inside the clipped plot at narrow widths and
// enlarged text. SVG coordinates shrink with the plot; HTML labels do not.
const LEFT = 64;
const RIGHT = 28;
const TOP = 18;
const BOTTOM = 38;
const PLOT_WIDTH = WIDTH - LEFT - RIGHT;
const PLOT_END = WIDTH - RIGHT;
const PLOT_HEIGHT = HEIGHT - TOP - BOTTOM;
const ZERO_Y = TOP + PLOT_HEIGHT / 2;

type Polarity = 'positive' | 'neutral' | 'negative';

interface ActivePoint {
  at: string;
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
  // The introduction plays for a chart that opens complete. A growing chart fades in day by day.
  '&[data-arriving] path': lineArrival,
  '&[data-arriving] [data-endpoint="true"]::before': pointArrival,
}));

// Covers the days that were just counted and fades out over them, so the older part of the chart stands still.
const Uncovering = styled('rect')({ ...appear, opacity: 0, '@starting-style': { opacity: 1 } });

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
    // eslint-disable-next-line no-restricted-syntax -- The mark for a day is hidden until then, and a tap shows it too.
    '&[data-emphasized="true"]::before, &:hover::before, &:focus-visible::before': reveal,
    // eslint-disable-next-line no-restricted-syntax -- The same for its sign.
    '&[data-emphasized="true"] .chart-marker-symbol, &:hover .chart-marker-symbol, &:focus-visible .chart-marker-symbol': reveal,
    '&[data-endpoint="true"]::before': {
      backgroundColor: theme.vars.palette.measurement.main,
      border: `${componentTokens.analytics.latestMarkRingWidth}px solid ${theme.vars.palette.background.paper}`,
      borderRadius: '50%',
      height: componentTokens.analytics.latestMarkSize,
      width: componentTokens.analytics.latestMarkSize,
      boxSizing: 'content-box',
      '@starting-style': { opacity: 0 },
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

function yForSentiment(value: number): number {
  return TOP + ((1 - value) / 2) * PLOT_HEIGHT;
}

function pointPolarity(value: number): Polarity {
  if (value > 0.05) return 'positive';
  if (value < -0.05) return 'negative';
  return 'neutral';
}

function markerSymbol(polarity: Polarity): string {
  if (polarity === 'positive') return '+';
  if (polarity === 'negative') return '−';
  return '•';
}

export interface SentimentEngagementTrendProps {
  days: AnalyticsToneDays;
  /** Says that these dates have no messages. */
  none: string | null;
}

export function SentimentEngagementTrend({ days: { first, last, points, countedFrom }, none }: SentimentEngagementTrendProps) {
  const theme = useTheme();
  const tooltipId = useId().replace(/:/g, '') + '-tooltip';
  const [active, setActive] = useState<ActivePoint | null>(null);
  const [view, setView] = useState<'chart' | 'table'>('chart');
  if (active && !points.some((point) => point.at === active.at)) setActive(null);

  const latest = points.at(-1);
  const waiting = !latest && !none;
  const start = first ? Date.parse(first) : 0;
  const span = last ? Date.parse(last) - start : 0;
  const xFor = (at: string) => LEFT + (span ? (Date.parse(at) - start) / span : 0.5) * PLOT_WIDTH;
  // The shade ends at the first day that is counted.
  const shadeEnd = countedFrom <= start ? LEFT : countedFrom > start + span ? PLOT_END
    : LEFT + ((countedFrom - start) / span) * PLOT_WIDTH;
  const [shade, setShade] = useState({ end: shadeEnd, before: shadeEnd });
  if (shade.end !== shadeEnd) setShade({ end: shadeEnd, before: shade.end });
  const [arriving] = useState(points.length > 0 && countedFrom === -Infinity);

  const line = points.map((point, index) =>
    `${index === 0 ? 'M' : 'L'} ${xFor(point.at).toFixed(2)} ${yForSentiment(point.value).toFixed(2)}`).join(' ');
  const area = latest && `${line} L ${xFor(latest.at).toFixed(2)} ${ZERO_Y.toFixed(2)} L ${xFor(points[0].at).toFixed(2)} ${ZERO_Y.toFixed(2)} Z`;
  const day = (at: string) => formatDateLabel(at, 'UTC');

  return (
    <Stack spacing={1.5}>
      <Stack
        direction="row"
        spacing={1.5}
        useFlexGap
        sx={{ alignItems: 'center', flexWrap: 'wrap', justifyContent: 'space-between' }}
      >
        {/* One width and one line height for the value and for what takes its place, so nothing moves around them. */}
        <Box sx={{ flex: '1 1 15rem', minWidth: 0 }}>
          <ResultSlot empty={waiting} placeholder={<Typography variant="insight"><ComingValue /></Typography>}>
            {latest ? <Box data-visual="latest-tone" sx={{ display: 'flex', alignItems: 'baseline', flexWrap: 'wrap', columnGap: 1.5 }}>
              <Typography component="span" variant="detailLabel" sx={{ color: 'text.secondary' }}>
                {formatDay(latest.at)}: {sentimentLabel(latest.value)}{' '}
              </Typography>
              <Typography component="span" variant="insight" sx={{ color: 'measurement.dark' }}>
                {formatSentimentScore(latest.value)}
              </Typography>
            </Box> : <Typography component="p" variant="insight">
              <Typography component="span" role="status" sx={{ color: 'text.secondary', letterSpacing: 'normal' }}>{none}</Typography>
            </Typography>}
          </ResultSlot>
        </Box>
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
      <ResultSlot empty={waiting} keep>
      {view === 'chart' ? (
        <>
          <Plot data-arriving={arriving || undefined}>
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
                    x2={PLOT_END}
                    y1={y}
                    y2={y}
                    stroke={theme.vars.palette.chart.grid}
                    strokeWidth="1"
                    vectorEffect="non-scaling-stroke"
                  />
                );
              })}
              <rect data-visual="uncounted-days" x={LEFT} width={shadeEnd - LEFT} y={TOP} height={PLOT_HEIGHT}
                fill={theme.vars.palette.surface.subtle} />
              <line
                x1={PLOT_END}
                x2={shadeEnd}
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
              <path d={area} fill={theme.vars.palette.chart.area} />
              <path
                d={line}
                fill="none"
                stroke={theme.vars.palette.chart.sentiment}
                strokeLinecap="round"
                strokeLinejoin="round"
                strokeWidth="2.5"
                vectorEffect="non-scaling-stroke"
              />
              {shade.before > shadeEnd && <Uncovering key={shadeEnd} x={shadeEnd} width={shade.before - shadeEnd} y={TOP} height={PLOT_HEIGHT}
                fill={theme.vars.palette.surface.subtle} />}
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

            {points.map((point) => {
              const x = xFor(point.at);
              const y = yForSentiment(point.value);
              const polarity = pointPolarity(point.value);
              const label = `${day(point.at)}: ${sentimentLabel(point.value)} tone, ${formatSentimentScore(point.value)}, ${point.sampleCount} messages`;
              return (
                <MarkButton
                  key={point.at}
                  type="button"
                  $polarity={polarity}
                  aria-label={label}
                  aria-describedby={active?.at === point.at ? tooltipId : undefined}
                  data-emphasized={point === latest ? 'true' : undefined}
                  data-endpoint={point === latest ? 'true' : undefined}
                  data-hit-target={componentTokens.analytics.markHitTarget}
                  style={{ left: `${(x / WIDTH) * 100}%`, top: `${(y / HEIGHT) * 100}%` }}
                  onMouseEnter={() => setActive({ at: point.at, left: x, top: y, label })}
                  onMouseLeave={() => setActive(null)}
                  onFocus={() => setActive({ at: point.at, left: x, top: y, label })}
                  onBlur={() => setActive(null)}
                  onKeyDown={(event) => {
                    if (event.key === 'Escape') setActive(null);
                  }}
                >
                  <MarkerSymbol className="chart-marker-symbol" aria-hidden="true">{markerSymbol(polarity)}</MarkerSymbol>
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
              {first ? day(first) : '\u00a0'}
            </Typography>
            <Typography variant="caption" sx={{ color: 'text.secondary' }}>
              {last && day(last)}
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
              </tr>
            </thead>
            <tbody>
              {!latest && <tr><td colSpan={3}>{none ? '—' : <ComingValue radius={4} />}</td></tr>}
              {[...points].reverse().map((point) => (
                <tr key={point.at}>
                  <td>{day(point.at)}</td>
                  <td>{sentimentLabel(point.value)} · {formatSentimentScore(point.value)}</td>
                  <td>{point.sampleCount}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </TableScroller>
      )}
      </ResultSlot>
      </Box>
    </Stack>
  );
}
