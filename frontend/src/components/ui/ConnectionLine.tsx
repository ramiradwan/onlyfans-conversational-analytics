import { Typography } from '@mui/material';
import { useSyncExternalStore } from 'react';

import { readiness, subscribeReadiness } from '../../services/startupReadiness';
import { connectionGrace } from '../../utils/connectionGrace';

export function useInterruption() {
  const phase = useSyncExternalStore(connectionGrace.subscribe, connectionGrace.getSnapshot);
  const startup = useSyncExternalStore(subscribeReadiness, readiness);
  return phase === 'interrupted' && (!startup || startup.inbox === 'ready') ? 'Connection interrupted' : null;
}

export function ConnectionLine({ subtitle }: { subtitle?: string }) {
  const notice = useInterruption();
  return <Typography data-reserved-region="issue-band" role={notice ? 'status' : undefined}
    variant="body2" color="text.secondary" sx={{ display: 'grid', minHeight: '1lh', flexShrink: 0 }}>
    {subtitle && <span style={{ gridArea: '1 / 1', visibility: notice ? 'hidden' : 'visible' }}>{subtitle}</span>}
    {notice && <span style={{ gridArea: '1 / 1' }}>{notice}</span>}
  </Typography>;
}
