import { Box } from '@mui/material';
import { useEffect, useState } from 'react';

import { FreshnessStatus } from '../components/ui/FreshnessStatus';
import type { CatchupFreshness } from '../protocol';
import type { BridgeConnectionState } from '../store/transportStore';
import { missingStatus, viewerTimeZone } from '../utils/freshnessPresentation';

interface Frame { freshness: CatchupFreshness | null; bridge: BridgeConnectionState; snapshotUsable: boolean }
export function FreshnessFixture() {
  const [frame, setFrame] = useState<Frame>({ freshness: null, bridge: 'connected', snapshotUsable: true });
  useEffect(() => {
    const update = (event: Event) => setFrame((event as CustomEvent<Frame>).detail);
    window.addEventListener('freshness-fixture', update);
    return () => window.removeEventListener('freshness-fixture', update);
  }, []);
  // These frames show the settled header, after the app bar's connection grace.
  const lost = frame.bridge !== 'connected' && { answer: 'no_connection', shown: null };
  const status = <FreshnessStatus {...frame} override={lost ? missingStatus(lost, new Date(), viewerTimeZone()) : undefined} />;
  return <Box sx={{ p: 2 }}>
    <Box data-reserved-region="toolbar" sx={{ height: 72, display: 'flex', alignItems: 'center', justifyContent: 'flex-end' }}>
      <Box sx={{ display: { xs: 'none', sm: 'block' } }}>{status}</Box>
    </Box>
    <Box data-reserved-region="status-row" sx={{ display: { xs: 'flex', sm: 'none' }, alignItems: 'center', height: 40 }}>{status}</Box>
    <Box data-reserved-region="following-content" sx={{ height: 128, bgcolor: 'background.paper' }}><span data-region-content>Messages</span></Box>
  </Box>;
}
