import DesktopWindowsOutlined from '@mui/icons-material/DesktopWindowsOutlined';
import ExtensionOutlined from '@mui/icons-material/ExtensionOutlined';
import { Box, Button, Stack, Typography } from '@mui/material';
import type { ReactNode } from 'react';
import { Link as RouterLink } from 'react-router-dom';

import { Panel } from './ui';
import type { BrowserSurfacePayload } from '../protocol';
import { componentTokens } from '../theme';
import { browserSummary, EXTENSION_LABELS, type ExtensionConnection } from '../utils/statusCopy';
import { OnboardingCard, OnboardingPill, OnboardingSpot } from './ui/OnboardingCard';

const textInset = componentTokens.MuiButton.textInset.small;
// Both rows reserve every label either can show, so their statuses share one width.
const CONNECTION_LABELS = [...EXTENSION_LABELS, 'Paused', 'Off'] as const;

/** Connection summary for the dashboard. */
export function DashboardConnection({ browser, connection, desktopConnected, canViewSettings, current, action }: {
  browser: BrowserSurfacePayload | null;
  connection: ExtensionConnection;
  desktopConnected: boolean;
  current: boolean;
  action?: ReactNode;
  canViewSettings: boolean;
}) {
  const browserLabel = browserSummary(connection, browser, current);
  return <Panel component="section" aria-labelledby="empty-connection-title"
    sx={{ maxWidth: 760, flexDirection: { xs: 'column', md: 'row' }, alignItems: { md: 'center' },
      justifyContent: 'space-between', gap: { xs: 1.5, md: 3 }, px: { xs: 2.5, md: 3 }, py: 2 }}>
    <Typography component="h2" id="empty-connection-title" variant="subtitle1" sx={{ width: { md: '8rem' } }}>{browserLabel === 'Paused' && action ? 'Paused by you' : 'Connection'}</Typography>
    <Stack useFlexGap sx={{ gap: 1, minWidth: 0 }}>
      {[
        { label: 'Desktop app', status: desktopConnected ? 'Connected' : 'Reconnecting…', Icon: DesktopWindowsOutlined },
        { label: 'Browser extension', status: browserLabel, Icon: ExtensionOutlined },
      ].map(({ label, status, Icon }) => <Stack key={label} direction="row" useFlexGap
        sx={{ gap: 1, justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap' }}>
        <Stack direction="row" useFlexGap sx={{ gap: 0.75, alignItems: 'center', color: 'text.secondary' }}>
          <Icon aria-hidden focusable="false" sx={{ fontSize: '1.125rem' }} />
          <Typography variant="body2" sx={{ color: 'inherit' }}>{label}</Typography>
        </Stack>
        <OnboardingPill labels={CONNECTION_LABELS} tone={status === 'Connected' ? 'progress' : 'neutral'}>{status}</OnboardingPill>
      </Stack>)}
    </Stack>
    <Box sx={{ display: 'flex', alignItems: 'center', width: { md: '12rem' }, minHeight: 36, typography: 'body2' }}>
      {action ?? (canViewSettings && <Button component={RouterLink} to="/settings#browser-extension" size="small"
        aria-label="Manage browser extension" sx={{
          marginInlineStart: { xs: `-${textInset}px`, sm: 0 }, marginInlineEnd: { sm: `-${textInset}px` } }}>Manage</Button>)}
    </Box>
  </Panel>;
}

export function OnboardingEmptyActivity({ unverified, waitingForMessages = false, collectionOn = false }: {
  unverified?: boolean;
  waitingForMessages?: boolean;
  collectionOn?: boolean;
}) {
  return <Box data-journey-state={unverified ? undefined : waitingForMessages ? 'desktop.waiting_for_messages' : 'desktop.no_messages_yet'} sx={{ maxWidth: 760 }}>
    <OnboardingCard title={unverified ? 'Checking for messages' : waitingForMessages ? 'Waiting for messages' : 'No messages to show yet'}
      spot={<OnboardingSpot icon="history" />}
      body={unverified ? null : collectionOn && 'Results will appear when the app receives messages.'} />
  </Box>;
}
