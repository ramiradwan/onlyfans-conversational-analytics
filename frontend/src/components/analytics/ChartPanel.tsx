import { Box, Typography, styled } from '@mui/material';
import { type ReactNode, useId } from 'react';

import { Panel, type PanelEmphasis } from '../ui/Panel';

const Root = styled(Panel)(({ theme }) => ({
  backgroundColor: theme.vars.palette.background.paper,
  display: 'flex',
  flexDirection: 'column',
  gap: theme.spacing(2),
  height: '100%',
  minWidth: 0,
  padding: theme.spacing(2.5),
}));

const Header = styled(Box)(({ theme }) => ({
  columnGap: theme.spacing(2),
  display: 'grid',
  gridTemplateColumns: 'minmax(0, 1fr) auto',
}));

export interface ChartPanelProps {
  title: string;
  emphasis?: PanelEmphasis;
  description?: string;
  /** Takes the place of the description. */
  notice?: string | null;
  /** Beside the title. It can come and go, because it takes no height of its own. */
  action?: ReactNode;
  children: ReactNode;
  labelledBy?: string;
  busy?: boolean;
}

export function ChartPanel({
  title,
  emphasis = 'secondary',
  description,
  notice,
  action,
  children,
  labelledBy,
  busy = false,
}: ChartPanelProps) {
  const generatedTitleId = useId().replace(/:/g, '');
  const titleId = labelledBy ?? `analytics-panel-${generatedTitleId}-title`;
  return (
    <Root data-read-glow={busy && emphasis === 'dominant' || undefined} arrivalStep={emphasis === 'dominant' ? 0 : 1} emphasis={emphasis} role="region" aria-labelledby={titleId} aria-busy={busy || undefined}>
      <Header>
        <Typography id={titleId} component="h2" variant="h6">
          {title}
        </Typography>
        <Box sx={{ alignItems: 'center', alignSelf: 'center', display: 'flex', height: 0 }}>{action}</Box>
        {description && <>
          <Typography component="p" variant="body2" sx={{ color: 'text.secondary', gridArea: '2 / 1 / 3 / 3', visibility: notice ? 'hidden' : undefined }}>
            {description}
          </Typography>
          <Typography role="status" variant="body2" sx={{ gridArea: '2 / 1 / 3 / 3' }}>{notice}</Typography>
        </>}
      </Header>
      {children}
    </Root>
  );
}
