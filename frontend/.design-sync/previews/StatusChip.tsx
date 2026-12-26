import { Stack, StatusChip } from 'onlyfans-analytics-frontend';

import './card.module.css';

export function Tones() {
  return (
    <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
      <StatusChip label="Up to date" tone="success" />
      <StatusChip label="Updating" tone="info" />
      <StatusChip label="Not connected" tone="default" />
      <StatusChip label="Reconnecting…" tone="warning" />
      <StatusChip label="Not available" tone="error" />
    </Stack>
  );
}
