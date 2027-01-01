import { Box, Typography, styled } from '@mui/material';

import {
  formatCount,
  formatDecimal,
  formatRatioPercentParts,
  formatMinutesParts,
  type AnalyticsResponseMetrics,
} from '../../analytics';
import { componentTokens, layoutTokens } from '../../theme';
import { barArrival } from '../../theme/presentationMotion';
import { ReadShape } from '../ui/ReadShape';
import { ResultSlot } from '../ui/ResultSlot';

const UNAVAILABLE = '—';

function NumberParts({ parts }: { parts: Intl.NumberFormatPart[] | null }) {
  if (parts === null) return <>{UNAVAILABLE}</>;
  return <>{parts.map((part, index) => (
    part.type === 'unit' || part.type === 'percentSign' || part.type === 'literal'
      ? <Typography component="span" variant="metricUnit" data-metric-unit key={index} sx={{ color: 'text.secondary' }}>{part.value}</Typography>
      : <span key={index}>{part.value}</span>
  ))}</>;
}

const Metrics = styled('dl')(({ theme }) => ({
  display: 'grid',
  flex: 1,
  margin: 0,
  minWidth: 0,
  [theme.breakpoints.up('md')]: {
    gridTemplateRows: 'repeat(3, minmax(0, 1fr))',
  },
}));

const Metric = styled(Box)(({ theme }) => ({
  display: 'flex',
  flexDirection: 'column',
  justifyContent: 'center',
  margin: 0,
  minHeight: 72,
  paddingBlock: theme.spacing(1.5),
  '& + &': {
    borderTop: `1px solid ${theme.vars.palette.divider}`,
  },
}));

const MetricValue = styled('dd')(({ theme }) => ({
  ...theme.typography.metric,
  color: theme.vars.palette.text.primary,
  margin: 0,
  marginTop: theme.spacing(0.25),
}));

const MetricSupport = styled('span')(({ theme }) => ({
  ...theme.typography.caption,
  color: theme.vars.palette.text.secondary,
  marginTop: theme.spacing(0.25),
}));

export interface ResponseOverviewProps {
  metrics: Omit<AnalyticsResponseMetrics, 'provenance'> | null;
}

export function ResponseOverview({ metrics }: ResponseOverviewProps) {
  const replyTime = metrics?.averageHandlingMinutes == null
    ? null
    : formatMinutesParts(metrics.averageHandlingMinutes);
  const coveragePercent = metrics?.responseCoverage == null
    ? null
    : formatRatioPercentParts(metrics.responseCoverage);
  // The bar and its caption keep their space while there is no value.
  const track = { height: componentTokens.analytics.coverageHeight, mt: 1, mb: 0.5 };
  const noCoverage = <><Box sx={track} /><MetricSupport sx={{ display: 'block' }}>{'\u00a0'}</MetricSupport></>;
  const turns = metrics?.turns == null ? UNAVAILABLE : formatDecimal(metrics.turns, 0);

  return (
    <Box data-visual="reply-metrics" sx={{ display: 'flex', flex: 1, minHeight: 0 }}>
      <Metrics>
        <Metric>
          <Typography component="dt" variant="body2" sx={{ color: 'text.secondary' }}>
            Average reply time
          </Typography>
          <MetricValue data-visual="reply-metric-value"><ResultSlot empty={!metrics} placeholder={<ReadShape kind="number" width={120} step={1} />}>
            <NumberParts parts={replyTime} />
          </ResultSlot></MetricValue>
        </Metric>
        <Metric>
          <Typography component="dt" variant="body2" sx={{ color: 'text.secondary' }}>
            Messages you replied to
          </Typography>
          <MetricValue data-visual="reply-metric-value"><ResultSlot empty={!metrics} placeholder={<ReadShape kind="number" width={104} step={3} />}>
            <NumberParts parts={coveragePercent} />
          </ResultSlot></MetricValue>
          <Box component="dd" sx={{ m: 0 }}><ResultSlot empty={!metrics} placeholder={<><Box sx={track}><ReadShape kind="bar" step={4} /></Box>
            <MetricSupport sx={{ display: 'block' }}><ReadShape kind="text" width="34%" step={5} /></MetricSupport></>}>
          {metrics?.responseCoverage == null ? noCoverage : <>
            <Box aria-hidden="true" data-visual="reply-coverage-track" sx={{
              ...track, bgcolor: 'surface.subtle', borderRadius: `${layoutTokens.radius.pill}px`, overflow: 'hidden',
            }}>
              <Box data-visual="reply-coverage-fill" sx={{ bgcolor: 'measurement.main', height: '100%', borderRadius: 'inherit', ...barArrival }}
                style={{ width: `${Math.min(1, Math.max(0, metrics.responseCoverage)) * 100}%` }} />
            </Box>
            <MetricSupport sx={{ display: 'block' }}>
              {formatCount(metrics.respondedCount)} of {formatCount(metrics.responseOpportunityCount)} messages
            </MetricSupport>
          </>}
          </ResultSlot></Box>
        </Metric>
        <Metric>
          <Typography component="dt" variant="body2" sx={{ color: 'text.secondary' }}>
            Turns per conversation
          </Typography>
          <MetricValue data-visual="reply-metric-value"><ResultSlot empty={!metrics} placeholder={<ReadShape kind="number" width={84} step={6} />}>
            <span>{turns}</span>
          </ResultSlot></MetricValue>
        </Metric>
      </Metrics>
    </Box>
  );
}
