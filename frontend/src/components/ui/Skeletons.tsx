import { keyframes } from '@emotion/react';
import { Box, Divider, Paper, Skeleton, Stack, styled, Typography, type Theme } from '@mui/material';
import type { SystemStyleObject } from '@mui/system';
import type { ReactNode } from 'react';

import { Panel } from './Panel';
import { SettingRow } from './SettingsSection';
import { componentTokens, effectTokens, layoutTokens } from '../../theme';

const calmBreathe = keyframes({
  '0%, 100%': { opacity: 0.28 },
  '50%': { opacity: 0.85 },
});

export function LoadingDot() {
  return (
    <Box
      component="span"
      aria-hidden="true"
      sx={(theme) => ({
        animation: `${calmBreathe} 2.4s ease-in-out infinite`,
        bgcolor: theme.vars.palette.measurement.main,
        borderRadius: '50%',
        display: 'inline-block',
        flexShrink: 0,
        height: 6,
        width: 6,
        '@media (prefers-reduced-motion: reduce)': {
          animation: 'none',
          opacity: 0.6,
        },
      })}
    />
  );
}

export function LoadingCaption({
  children,
  variant = 'body2',
}: {
  children: ReactNode;
  variant?: 'body2' | 'caption';
}) {
  return (
    <Stack direction="row" spacing={1} sx={{ alignItems: 'center' }}>
      <LoadingDot />
      <Typography variant={variant} sx={{ color: 'text.secondary' }}>
        {children}
      </Typography>
    </Stack>
  );
}

function QuietBar({
  height,
  width,
  radius = 4,
}: {
  height: number;
  width: number | string;
  radius?: number;
}) {
  return (
    <Box
      component="span"
      aria-hidden="true"
      sx={{
        bgcolor: 'placeholder',
        borderRadius: `${radius}px`,
        display: 'block',
        flexShrink: 0,
        height,
        width,
      }}
    />
  );
}

export function WorkspaceRouteSkeleton() {
  return (
    <Box
      role="status"
      aria-live="polite"
      aria-label="Loading workspace"
      sx={{
        bgcolor: 'background.default',
        display: 'grid',
        minHeight: '100dvh',
        placeItems: 'center',
        px: 3,
        width: '100%',
      }}
    >
      <Stack spacing={1} sx={{ alignItems: 'center', textAlign: 'center' }}>
        <Stack direction="row" spacing={1.25} sx={{ alignItems: 'center' }}>
          <LoadingDot />
          <Typography variant="subtitle1" sx={{ color: 'text.primary' }}>
            Loading workspace
          </Typography>
        </Stack>
      </Stack>
    </Box>
  );
}

const RECENT_ROWS = [
  { name: 118, preview: '56%', opacity: 0.75 },
  { name: 102, preview: '68%', opacity: 0.42 },
  { name: 128, preview: '46%', opacity: 0.16 },
] as const;

export function RecentConversationsSkeleton({ label = 'Loading recent conversations…' }: { label?: string }) {
  const row = componentTokens.RecentConversations;
  return (
    <Paper
      component="section"
      aria-busy="true"
      aria-label={label}
      elevation={0}
      sx={(theme) => ({
        bgcolor: 'background.paper',
        overflow: 'hidden',
        width: '100%',
        ...theme.effects.cardBorder(theme),
      })}
    >
      <Box
        sx={{
          alignItems: 'center',
          borderBottom: '1px solid',
          borderColor: 'divider',
          display: 'flex',
          justifyContent: 'space-between',
          px: { xs: 2.5, md: 3 },
          py: 1.75,
        }}
      >
        <Typography component="h2" variant="h6">
          Recent conversations
        </Typography>
        <Typography variant="caption" sx={{ color: 'text.secondary' }}>
          Loading…
        </Typography>
      </Box>
      <Stack divider={<Divider />}>
        {RECENT_ROWS.map((item, index) => (
          <Stack
            key={index}
            direction="row"
            data-recent-placeholder-row
            spacing={2}
            sx={{ alignItems: 'center', minHeight: '4.5rem', opacity: item.opacity, px: { xs: 2.5, md: 3 }, py: 1.5 }}
          >
            <Box
              aria-hidden="true"
              sx={{
                bgcolor: 'placeholder',
                borderRadius: `${row.avatarRadius}px`,
                flexShrink: 0,
                height: row.avatarSize,
                width: row.avatarSize,
              }}
            />
            <Stack spacing={0.85} sx={{ flex: 1, minWidth: 0 }}>
              <QuietBar width={item.name} height={11} />
              <QuietBar width={item.preview} height={9} />
            </Stack>
          </Stack>
        ))}
      </Stack>
    </Paper>
  );
}

export function SettingsSectionSkeleton({
  title,
  statusLabel,
}: {
  title?: string;
  statusLabel?: string;
}) {
  return (
    <Stack
      aria-busy="true"
      data-visual="settings-loading"
      direction="row"
      spacing={2}
      sx={{ alignItems: 'baseline', justifyContent: 'space-between', px: 3, py: 2.5 }}
    >
      {title ? (
        <Typography component="p" variant="h6">
          {title}
        </Typography>
      ) : (
        <QuietBar width={148} height={15} />
      )}
      <Typography role={statusLabel ? 'status' : undefined} variant="caption" sx={{ color: 'text.secondary' }}>
        {statusLabel ?? 'Loading…'}
      </Typography>
    </Stack>
  );
}

export function FindingsTableSkeleton() {
  return (
    <Stack role="status" aria-label="Loading saved phrases" spacing={1.5} divider={<Divider />}>
      <LoadingCaption>Loading saved phrases…</LoadingCaption>
      {['58%', '45%', '51%'].map((width) => (
        <Stack key={width} direction="row" spacing={2} sx={{ alignItems: 'center', py: 1 }}>
          <QuietBar width={width} height={12} />
          <QuietBar width="6ch" height={12} />
        </Stack>
      ))}
    </Stack>
  );
}

export function VaultRowsSkeleton() {
  return (
    <Stack aria-busy="true" aria-label="Loading stored message settings">
      {['Archive', 'Download a copy', 'Delete messages'].map((title) => (
        <SettingRow key={title} title={title}
          description={<QuietBar width="min(100%, 16rem)" height={10} />}
          action={<QuietBar width={128} height={32} />} />
      ))}
    </Stack>
  );
}

const TOPIC_ROWS = [
  { label: 128, bar: '74%', opacity: 0.72 },
  { label: 104, bar: '48%', opacity: 0.4 },
  { label: 138, bar: '28%', opacity: 0.16 },
] as const;

// The first load and the empty result slots share the shapes below.
export function LabelShape() {
  return <Box sx={{ alignItems: 'center', display: 'flex', height: '100%' }}><QuietBar width="min(100%, 11rem)" height={9} /></Box>;
}

export function ChartShape() {
  return (
    <Box
      aria-hidden="true"
      sx={{
        display: 'flex',
        flexDirection: 'column',
        height: componentTokens.analytics.chartHeight,
        justifyContent: 'space-between',
        maxHeight: '100%',
        py: 2,
        width: '100%',
      }}
    >
      <Box sx={{ borderTop: '1px solid', borderColor: 'divider', opacity: 0.55 }} />
      <Box sx={{ borderTop: '1px dashed', borderColor: 'divider', opacity: 0.9 }} />
      <Box sx={{ borderTop: '1px solid', borderColor: 'divider', opacity: 0.55 }} />
    </Box>
  );
}

export function ValueShape({ variant = 'inherit' }: { variant?: 'h4' | 'insight' | 'inherit' }) {
  return (
    <Typography aria-hidden="true" variant={variant} sx={{ color: 'text.disabled', fontVariantNumeric: 'tabular-nums' }}>
      —
    </Typography>
  );
}

export function TrackShape({ height, bar }: { height: number; bar?: string }) {
  return (
    <Box
      aria-hidden="true"
      sx={{ bgcolor: 'surface.subtle', borderRadius: `${layoutTokens.radius.pill}px`, height, overflow: 'hidden' }}
    >
      {bar && <Box sx={{ bgcolor: 'placeholder', height: '100%', width: bar }} />}
    </Box>
  );
}

const topicGrid = {
  gap: 2,
  gridTemplateColumns: { xs: '1fr auto', sm: 'minmax(120px, 1.3fr) minmax(140px, 2fr) 72px 96px' },
};

export function TopicShapes({ row = topicGrid }: { row?: SystemStyleObject<Theme> }) {
  return (
    <Stack aria-hidden="true" divider={<Divider />}>
      {TOPIC_ROWS.map((topic, index) => (
        <Box key={index} sx={[{ display: 'grid', alignItems: 'center', opacity: topic.opacity, py: 1.5 }, row]}>
          <QuietBar width={topic.label} height={11} />
          <TrackShape height={componentTokens.analytics.barThickness} bar={topic.bar} />
          {[0, 1].map((column) => (
            <Typography
              key={column}
              variant="body2"
              sx={{ color: 'text.disabled', display: { xs: 'none', sm: 'block' }, textAlign: 'end' }}
            >
              —
            </Typography>
          ))}
        </Box>
      ))}
    </Stack>
  );
}

const appear = keyframes({ from: { opacity: 0 }, to: { opacity: 1 } });

// What opens within the delay never shows a shape.
const LateShapes = styled(Stack)({
  animation: `${appear} ${effectTokens.motion.duration.standard} ${effectTokens.motion.easing.enter} 300ms both`,
  gap: 8,
  '@media (prefers-reduced-motion: reduce)': { animationDuration: '1ms' },
});

const { fanCard } = componentTokens.inbox;

export function SubjectShapes() {
  return (
    <LateShapes aria-hidden="true">
      {[1, 0.85, 0.65, 0.45].map((opacity, index) => (
        <Skeleton
          key={opacity}
          variant="rounded"
          height={index ? 75 : 149}
          sx={(theme) => ({
            bgcolor: theme.vars.palette.surface.recency.older.fill,
            borderRadius: `${fanCard.tileRadius}px`,
            mx: index ? 0.5 : 0,
            opacity,
          })}
        />
      ))}
    </LateShapes>
  );
}

export function MessageShapes() {
  return (
    <LateShapes aria-hidden="true">
      {['70%', '55%', '80%', '45%'].map((width, index) => (
        <Skeleton
          key={width}
          variant="rounded"
          height={44}
          width={width}
          sx={(theme) => ({
            bgcolor: theme.vars.palette.surface.recency.older.fill,
            borderRadius: `${componentTokens.inbox.bubbleRadius}px`,
            ml: index % 2 ? 'auto' : 0,
          })}
        />
      ))}
    </LateShapes>
  );
}

export function AnalyticsSummarySkeleton({ message }: { message?: string }) {
  return (
    <Stack spacing={2} role="status" aria-live="polite" aria-label={message ?? 'Loading analytics'}>
      <Box
        sx={{
          display: 'grid',
          gap: 2,
          gridTemplateColumns: { xs: 'minmax(0, 1fr)', md: 'minmax(0, 2fr) minmax(17rem, 1fr)' },
        }}
      >
        <Panel
          emphasis="dominant"
          data-visual="analytics-loading-primary"
          sx={{ gap: 2, p: 2.5 }}
        >
          <Stack spacing={0.5}>
            <Stack direction="row" spacing={1.5} sx={{ alignItems: 'center', justifyContent: 'space-between' }}>
              <Typography component="h2" variant="h6">
                Message tone over time
              </Typography>
              <LoadingCaption variant="caption">Loading…</LoadingCaption>
            </Stack>
            <Typography variant="body2" sx={{ color: 'text.secondary' }}>
              {message ?? 'Average tone of messages each day, from −1 (negative) to +1 (positive).'}
            </Typography>
          </Stack>
          <ChartShape />
        </Panel>
        <Panel data-visual="analytics-loading-replies" sx={{ gap: 2, p: 2.5 }}>
          <Stack spacing={0.5}>
            <Typography component="h2" variant="h6">
              Your replies
            </Typography>
            <Typography variant="body2" sx={{ color: 'text.secondary' }}>
              How often and how quickly you reply.
            </Typography>
          </Stack>
          <Stack divider={<Divider />} spacing={2} sx={{ pt: 0.5 }}>
            <Stack spacing={0.5}>
              <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                Average reply time
              </Typography>
              <ValueShape variant="h4" />
            </Stack>
            <Stack spacing={1}>
              <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                Messages you replied to
              </Typography>
              <ValueShape variant="h4" />
              <TrackShape height={6} />
            </Stack>
            <Stack spacing={0.5}>
              <Typography variant="body2" sx={{ color: 'text.secondary' }}>
                Turns per conversation
              </Typography>
              <ValueShape variant="h4" />
            </Stack>
          </Stack>
        </Panel>
        <Panel
          data-visual="analytics-loading-topics"
          sx={{ gap: 2, gridColumn: { md: '1 / -1' }, p: 2.5 }}
        >
          <Stack spacing={0.5}>
            <Typography component="h2" variant="h6">
              Topics
            </Typography>
            <Typography variant="body2" sx={{ color: 'text.secondary' }}>
              What conversations are about.
            </Typography>
          </Stack>

          <Stack divider={<Divider />}>
            <Box sx={{ ...topicGrid, display: 'grid', color: 'text.secondary', pb: 1.25 }}>
              <Typography variant="caption">Topic</Typography>
              <Typography variant="caption">Messages</Typography>
              <Typography variant="caption" sx={{ display: { xs: 'none', sm: 'block' }, textAlign: 'end' }}>
                Share
              </Typography>
              <Typography variant="caption" sx={{ display: { xs: 'none', sm: 'block' }, textAlign: 'end' }}>
                Change from previous period
              </Typography>
            </Box>
            <TopicShapes />
          </Stack>
        </Panel>
      </Box>
    </Stack>
  );
}
