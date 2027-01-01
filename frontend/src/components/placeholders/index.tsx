import { Box, Paper, Stack } from '@mui/material';
import { useId } from 'react';

import { ChartShape, ReadShape } from '../ui/ReadShape';

export function ChartPlaceholder({ height = 300 }: { height?: number }) {
  const gradient = useId();
  return <Box sx={theme => ({ height, width: '100%', ...theme.effects.chartFrame(theme) })}>
    <svg aria-hidden="true" width="100%" height="100%" viewBox="0 0 700 300" preserveAspectRatio="none">
      <ChartShape id={gradient} x={0} y={150} width={700} />
    </svg>
  </Box>;
}

export function KpiPlaceholder() {
  return <Paper elevation={0} sx={theme => ({ display: 'flex', flexDirection: 'column', p: 2, gap: 1, height: '100%', ...theme.effects.cardBorder(theme) })}>
    <ReadShape kind="text" width="60%" />
    <ReadShape kind="number" width="80%" step={1} />
  </Paper>;
}

const sizes = [
  { name: '52%', preview: '78%' },
  { name: '44%', preview: '66%' },
  { name: '58%', preview: '72%' },
  { name: '46%', preview: '56%' },
] as const;

export function ChatListPlaceholder({ rows = sizes.length }: { rows?: number }) {
  return <>{Array.from({ length: rows }, (_, index) => {
    const row = sizes[index % sizes.length]!;
    return <Stack key={index} direction="row" spacing={2} sx={{
      alignItems: 'center', borderBottom: '1px solid', borderColor: 'divider', minHeight: 72, px: 2, py: 1.5,
    }}>
      <ReadShape kind="picture" width={38} height={38} step={index} />
      <Stack spacing={1} sx={{ flex: 1, minWidth: 0 }}>
        <ReadShape kind="text" width={row.name} step={index} />
        <ReadShape kind="text" width={row.preview} step={index} />
      </Stack>
    </Stack>;
  })}</>;
}

const messageShapes = [[52, 92], [44, 88], [36, 80], [58, 94, 62], [62, 95, 48], [40, 86], [50, 90]];

export function MessageStreamPlaceholder({ bubbles = messageShapes.length }: { bubbles?: number }) {
  return <Box sx={{
    height: '100%', display: 'flex', flexDirection: 'column', justifyContent: 'flex-end',
    alignItems: 'flex-start', gap: 1.5, maxWidth: 656, mx: 'auto', p: 1,
    maskImage: 'linear-gradient(0deg, black 55%, transparent 98%)',
  }}>
    {messageShapes.slice(0, bubbles).map(([width, ...lines], index) => <ReadShape key={index} kind="message" outgoing={index % 2 === 1}
      step={index} height={lines.length === 2 ? 100 : 76} width={width + '%'} lines={lines} />)}
  </Box>;
}
