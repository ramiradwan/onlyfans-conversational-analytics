import { keyframes } from '@emotion/react';
import { Box, Divider, Paper, Stack, Typography } from '@mui/material';
import type { ReactNode } from 'react';

import { Panel } from './Panel';
import { ReadShape } from './ReadShape';
import { SettingRow } from './SettingsSection';
import { componentTokens } from '../../theme';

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

function QuietBar({ height, width }: { height: number; width: number | string }) {
  return <ReadShape kind="text" height={height} width={width} />;
}

export function WorkspaceRouteSkeleton() {
  return (
    <Box
      role="status"
      aria-live="polite"
      aria-label="Loading…"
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
            Loading…
          </Typography>
        </Stack>
      </Stack>
    </Box>
  );
}

const RECENT_ROWS = [118, 102, 128, 110];

/** The place of the recent conversations, with their number and height. */
export function RecentConversationsSkeleton({ action }: { action: ReactNode }) {
  const row = componentTokens.RecentConversations;
  return (
    <Paper
      component="section"
      aria-busy="true"
      aria-label="Loading recent conversations…"
      elevation={0}
      sx={(theme) => ({
        bgcolor: 'background.paper',
        overflow: 'hidden',
        position: 'relative',
        width: '100%',
        ...theme.effects.cardBorder(theme),
      })}
    >
      <Box
        sx={{
          alignItems: 'center',
          borderBottom: '1px solid',
          borderColor: 'divider',
          columnGap: 2,
          display: 'flex',
          flexWrap: 'wrap',
          justifyContent: 'space-between',
          px: { xs: 2.5, md: 3 },
          py: 1.75,
        }}
      >
        <Typography component="h2" variant="h6">
          Recent conversations
        </Typography>
        {action}
      </Box>
      <Stack divider={<Divider />}>
        {RECENT_ROWS.map((width, index) => (
          <Stack
            key={index}
            direction="row"
            data-recent-placeholder-row
            spacing={2}
            sx={{ alignItems: 'center', minHeight: '4.6rem', px: { xs: 2.5, md: 3 }, py: 1.5 }}
          >
            <ReadShape kind="picture" width={row.avatarSize} height={row.avatarSize} radius={row.avatarRadius} step={index + 4} />
            <Stack spacing={1} sx={{ flex: 1, minWidth: 0 }}>
              <ReadShape kind="text" width={width} step={index + 4} />
              <ReadShape kind="text" width="min(230px, 85%)" step={index + 4} />
            </Stack>
            <ReadShape kind="text" width="9%" reverse step={index + 4} />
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

export function FindingsTableSkeleton({ failed }: { failed: boolean }) {
  return (
    <Stack role={failed ? undefined : 'status'} aria-label={failed ? undefined : 'Loading saved phrases'} spacing={1.5} divider={<Divider />}>
      {['58%', '45%', '51%'].map((width, step) => (
        <Stack key={width} direction="row" spacing={2} sx={{ alignItems: 'center', py: 1 }}>
          <ReadShape kind="text" width={width} height={12} step={step} />
          <ReadShape kind="number" width="6ch" height={12} step={step} />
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

const { fanCard } = componentTokens.inbox;

export function SubjectShapes() {
  return <Stack aria-hidden="true" spacing={1}>
    {[218, 71, 71, 71].map((height, index) => <Stack key={index} spacing={1.5} sx={{ height, p: 2, borderRadius: fanCard.tileRadius + 'px', bgcolor: 'background.default' }}>
      <ReadShape kind="text" width="66%" step={index} />
      <ReadShape kind="bar" step={index} />
      {!index && <ReadShape kind="message" height={100} lines={[92, 48]} step={1} />}
    </Stack>)}
  </Stack>;
}

export function MessageShapes({ nextDays }: { nextDays: readonly ('none' | 'same' | 'other')[] }) {
  return <Stack aria-hidden="true" spacing={1}>
    {nextDays.map((day, index) => <ReadShape key={index} kind="message" step={index}
      height={{ none: 94, same: 146, other: 172 }[day]} lines={[85, 46]} />)}
  </Stack>;
}

export function GraphSummarySkeleton({ message }: { message?: string }) {
  return <Box role={message ? 'status' : undefined} aria-label={message}
    sx={{ display: 'grid', gap: 2, gridTemplateColumns: { sm: 'repeat(2, minmax(0, 1fr))' } }}>
    {['Graph nodes', 'Graph edges', 'Node kinds', 'Relation kinds'].map((label, index) =>
      <Panel key={label} sx={{ gap: 2 }}>
        <Typography component="h2" variant="h6">{label}</Typography>
        {index < 2 ? <ReadShape kind="number" width={112} /> :
          [0, 1, 2].map(step => <Stack key={step} direction="row" sx={{ justifyContent: 'space-between', alignItems: 'center' }}>
            <ReadShape kind="text" width="56%" step={step + 1} />
            <ReadShape kind="number" width="20%" height={14} step={step + 1} />
          </Stack>)}
      </Panel>)}
  </Box>;
}
