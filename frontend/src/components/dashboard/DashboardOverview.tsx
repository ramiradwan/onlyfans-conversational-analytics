import { keyframes } from '@emotion/react';
import { Box, LinearProgress, Stack, Typography } from '@mui/material';
import { Children, useId, useState } from 'react';

import type { Failure } from '../../services/startupCopy';
import { ReadSign } from '../ui/Missing';
import { Panel } from '../ui/Panel';
import { ReadShape } from '../ui/ReadShape';

const indeterminateBar = keyframes({
  '0%': { transform: 'translateX(-100%) scaleX(0.35)' },
  '50%': { transform: 'translateX(35%) scaleX(0.5)' },
  '100%': { transform: 'translateX(100%) scaleX(0.35)' },
});

export interface OverviewProgress {
  label: string;
  /** Percent complete, or null when the total is not known yet. */
  percent: number | null;
}
export interface DashboardOverviewProps {
  failure?: Failure | null;
  conversations: string;
  isLoading?: boolean;
  messages: string;
  progress?: OverviewProgress | null;
  /** The last progress may be over by now. */
  progressUnknown?: boolean;
  received: string;
  sent: string;
  /** Raw counts for the received/sent bar; omitted when either is unknown. */
  split?: { received: number; sent: number } | null;
}

function CountValue({ value, step }: { value?: string; step: number }) {
  const [arrived, setArrived] = useState(false);
  const hasNumber = value !== undefined && /^\d/u.test(value);
  if (!arrived && hasNumber) setArrived(true);
  return <Box component="span" data-arriving={arrived || undefined} data-region-content sx={{
    color: arrived ? undefined : 'text.secondary', minHeight: '1lh',
    ...(step === 0 && { '& [data-placeholder]': { height: { xs: 36, sm: 50 } } }),
    ...(value?.startsWith('1') && { '&::first-letter': { fontFamily: '"Inter Variable", sans-serif', lineHeight: 1 } }),
  }}>
    {value === undefined ? <ReadShape kind={step === 2 ? 'text' : 'number'} step={step}
      width={['min(200px, 95%)', 'min(216px, 95%)', '8ch'][step]} height={step === 0 ? undefined : step === 1 ? 28 : 10} /> : value}
  </Box>;
}

/** At larger text sizes two lines share the label's space. The bar fits in the gap above the count. */
function HistoryProgress({ label, percent }: OverviewProgress) {
  return (
    <Box sx={{ typography: 'caption', position: 'relative', inlineSize: '11.25em', minWidth: 0, height: '1.25rem', display: 'flex', alignItems: 'center' }}>
      <Typography component="div" variant="caption" sx={{ color: 'text.secondary', lineHeight: 1.1 }}>{label}</Typography>
      <LinearProgress
        data-journey-state="desktop.history_syncing"
        sx={{ position: 'absolute', insetInline: 0, insetBlockStart: '100%', mt: 0.5, height: 4, borderRadius: 999,
          ...(percent === null ? {
            '& .MuiLinearProgress-bar1': {
              left: 0, right: 0, width: '100%', transformOrigin: 'left center',
              animation: `${indeterminateBar} 1.8s ease-in-out infinite`,
            },
            '& .MuiLinearProgress-bar2': { display: 'none' },
            '@media (prefers-reduced-motion: reduce)': { '& .MuiLinearProgress-bar': { display: 'none', animation: 'none' } },
          } : {
            '& .MuiLinearProgress-bar': { animation: 'none', transform: 'none !important', clipPath: `inset(0 ${100 - percent}% 0 0)` },
            '& .MuiLinearProgress-bar2': { display: 'none' },
          }) }}
        aria-label={label}
        variant={percent === null ? 'indeterminate' : 'determinate'}
        value={percent ?? undefined}
      />
    </Box>
  );
}

function Stat({ children, label, status, divider = false }: {
  children: React.ReactNode;
  label: string;
  status?: React.ReactNode;
  divider?: boolean;
}) {
  const labelId = useId();
  const [value, ...support] = Children.toArray(children);
  return (
    <Box sx={(theme) => ({
      minWidth: 0, display: 'grid', alignItems: 'baseline', rowGap: 1,
      [theme.breakpoints.up('md')]: {
        gridTemplateRows: 'subgrid', gridRow: 'span 3',
        ...(divider ? { borderInlineStart: `1px solid ${theme.vars.palette.divider}`, pl: 5 } : {}),
      },
    })}>
      <Box role="group" aria-labelledby={labelId} sx={{
        display: 'grid', alignItems: 'baseline', rowGap: 1,
        gridTemplateRows: { md: 'subgrid' }, gridRow: { md: 'span 2' }, minWidth: 0,
      }}>
        <Stack direction="row" sx={{ minWidth: 0, pr: divider ? { md: '44px' } : { xs: '44px', md: 0 }, alignItems: 'flex-start', columnGap: 1, justifyContent: 'space-between' }}>
          <Typography id={labelId} variant="body2" sx={{ color: 'text.secondary' }}>
            {label}
          </Typography>
          {status}
        </Stack>
        {value}
      </Box>
      {support}
    </Box>
  );
}

// The arriving digits use the space below their baseline without pushing the next line down.
const countRoom = { pb: 'var(--read-rise)', mb: 'calc(-1 * var(--read-rise))', '& > span': { display: 'block' } };

function SplitLegend({ color, label, value }: { color: string; label: string; value: string | undefined }) {
  return (
    <Stack direction="row" spacing={1} sx={{ alignItems: 'center', minWidth: 0 }}>
      <Box aria-hidden="true" sx={{
        bgcolor: color, borderRadius: '50%', flexShrink: 0, height: 8, width: 8,
      }} />
      <Typography variant="body2" sx={{ color: 'text.secondary' }}>{label}</Typography>
      <Typography data-reserved-region={`metric-${label}`} variant="body2" sx={{ display: 'inline-block', width: '9ch', maxWidth: '100%', fontVariantNumeric: 'tabular-nums', fontWeight: 600, ...countRoom }}>
        <CountValue value={value} step={2} />
      </Typography>
    </Stack>
  );
}

const RECEIVED_COLOR = 'measurement.main';
const SENT_COLOR = 'communication.outgoingBorder';
const padding = { xs: '20px', md: '28px' };
const headlineCount = { width: 'min(9ch, 100%)', lineHeight: 1.4, ...countRoom } as const;

/** Headline counts share a baseline; narrow layouts keep the same reading order. */
export function DashboardOverview({
  failure, conversations, isLoading = false, messages, progress = null, progressUnknown = false, received, sent, split = null,
}: DashboardOverviewProps) {
  const total = split ? split.received + split.sent : 0;
  const receivedShare = total > 0 && split ? (split.received / total) * 100 : null;
  const status = progress ? !progressUnknown && <HistoryProgress {...progress} />
    : null;
  return (
    <Panel
      emphasis="dominant"
      data-read-glow={isLoading || undefined}
      component="section"
      aria-busy={isLoading}
      aria-label="Overview"
      data-journey-state="desktop.numbers_ready"
      sx={{
        position: 'relative', display: 'grid', columnGap: { xs: 3, md: 5 }, rowGap: { xs: 3, md: 1 },
        gridTemplateColumns: { xs: 'minmax(0, 1fr)', md: 'minmax(0, 2fr) minmax(0, 3fr)' },
        gridTemplateRows: { md: 'auto auto auto' }, p: padding, animation: 'none',
      }}
    >
      <Box sx={{ position: 'absolute', top: padding, right: padding, height: 20, display: 'flex' }}><ReadSign failure={failure} retained={!isLoading} /></Box>
      <Stat label="Conversations" status={status}>
        <Typography variant="kpi" data-reserved-region="metric-conversations" sx={headlineCount} data-visual="conversation-total"><CountValue value={isLoading ? undefined : conversations} step={0} /></Typography>
      </Stat>
      <Stat label="Messages" divider>
        <Typography variant="metric" data-reserved-region="metric-messages" sx={headlineCount} data-visual="message-total"><CountValue value={isLoading ? undefined : messages} step={1} /></Typography>
        <Box sx={{ minWidth: 0, mt: 1, alignSelf: 'start' }}>
          <Box aria-hidden="true" sx={{
            bgcolor: 'surface.subtle',
            borderRadius: 999,
            position: 'relative',
            height: 8,
            overflow: 'hidden',
          }}>
            {isLoading && <ReadShape kind="bar" step={2} />}
            {!isLoading && receivedShare !== null && (
              <>
                <Box sx={{ bgcolor: SENT_COLOR, position: 'absolute', inset: 0 }} />
                <Box sx={{ bgcolor: RECEIVED_COLOR, position: 'absolute', inset: 0, clipPath: `inset(0 ${100 - receivedShare}% 0 0)` }} />
              </>
            )}
          </Box>
          <Stack direction="row" sx={{ columnGap: 3, flexWrap: 'wrap', mt: 1.5, rowGap: 1 }}>
            <SplitLegend color={RECEIVED_COLOR} label="Received" value={isLoading ? undefined : received} />
            <SplitLegend color={SENT_COLOR} label="Sent" value={isLoading ? undefined : sent} />
          </Stack>
        </Box>
      </Stat>
    </Panel>
  );
}
