import ExtensionOutlined from '@mui/icons-material/ExtensionOutlined';
import { Box, Button, Typography } from '@mui/material';
import type { ReactNode } from 'react';
import { Link as RouterLink } from 'react-router-dom';

import { Panel, StatusText } from './ui';
import type { BrowserSurfacePayload } from '../protocol';
import { componentTokens } from '../theme';
import { browserSummary, EXTENSION_LABELS, type ExtensionConnection } from '../utils/statusCopy';
import { OnboardingCard, OnboardingSpot } from './ui/OnboardingCard';

const textInset = componentTokens.MuiButton.textInset.small;
const CONNECTION_LABELS = [...EXTENSION_LABELS, 'Paused', 'Off'] as const;

/** Browser extension row for the dashboard. While the app itself is not connected the row shows no status,
 * because the header names that loss and the extension's state is not known. */
export function DashboardConnection({ browser, connection, desktopConnected, canViewSettings, checkingMessages, action }: {
  browser: BrowserSurfacePayload | null;
  connection: ExtensionConnection;
  desktopConnected: boolean;
  checkingMessages: boolean;
  action?: ReactNode;
  canViewSettings: boolean;
}) {
  const status = desktopConnected ? browserSummary(connection, browser, checkingMessages) : null;
  return <Panel component="section" aria-labelledby="empty-connection-title"
    sx={{ maxWidth: 560, display: 'grid', alignItems: 'center', columnGap: 2, px: { xs: 2.5, md: 3 }, py: 2,
      // The status follows its name, and the action takes the rest, so neither moves when the other changes.
      gridTemplateColumns: { xs: 'auto minmax(0, 1fr)', sm: 'auto auto minmax(0, 1fr)' } }}>
    <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.75, color: 'text.secondary' }}>
      <ExtensionOutlined aria-hidden focusable="false" sx={{ fontSize: '1.125rem' }} />
      <Typography component="h2" id="empty-connection-title" variant="body2" sx={{ color: 'inherit' }}>Browser extension</Typography>
    </Box>
    <StatusText label={status} labels={CONNECTION_LABELS} tone={status === 'Connected' ? 'success' : 'default'}
      sx={{ '--status-align': 'start', gridRow: { xs: 2, sm: 1 }, gridColumn: { xs: 1, sm: 2 },
        paddingInlineStart: { xs: 'calc(1.125rem + 6px)', sm: 0 } }} />
    <Box sx={{ gridRow: { xs: '1 / 3', sm: 1 }, gridColumn: { xs: 2, sm: 3 }, display: 'flex', alignItems: 'center',
      justifyContent: 'flex-end', minHeight: '2.5rem', typography: 'body2' }}>
      {action ?? (canViewSettings && <Button component={RouterLink} to="/settings#browser-extension" size="small"
        aria-label="Manage browser extension" sx={{ marginInlineEnd: `-${textInset}px` }}>Manage</Button>)}
    </Box>
  </Panel>;
}

export function OnboardingEmptyActivity({ unverified, waitingForMessages = false, collectionOn = false, shows = 'Results' }: {
  unverified?: boolean;
  waitingForMessages?: boolean;
  collectionOn?: boolean;
  shows?: 'Results' | 'Conversations';
}) {
  return <Box data-journey-state={unverified ? undefined : waitingForMessages ? 'desktop.waiting_for_messages' : 'desktop.no_messages_yet'} sx={{ maxWidth: 760 }}>
    <OnboardingCard title={unverified ? 'Checking for messages' : waitingForMessages ? 'Waiting for messages' : 'No messages to show yet'}
      spot={<OnboardingSpot icon="history" />}
      body={unverified ? null : collectionOn && `${shows} will appear when the app receives messages.`} />
  </Box>;
}
