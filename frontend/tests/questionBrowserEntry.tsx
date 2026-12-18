import { Box, CssBaseline } from '@mui/material';
import { ThemeProvider } from '@mui/material/styles';
import { createRoot } from 'react-dom/client';

import { ConversationQuestions } from '../src/components/analytics/ConversationQuestions';
import type { BridgeTransportState } from '../src/store/transportStore';
import { theme } from '../src/theme';
import { context } from './questionFixture';

let state: BridgeTransportState = context();
const listeners = new Set<() => void>();
const transport = {
  getState: () => state,
  subscribe(listener: () => void) { listeners.add(listener); return () => { listeners.delete(listener); }; },
};
window.addEventListener('synthetic-question-offline', () => {
  state = { ...state, connection: 'reconnecting', readModelState: 'degraded' };
  listeners.forEach((listener) => listener());
});
window.addEventListener('synthetic-question-online', () => {
  state = { ...state, connection: 'connected', readModelState: 'realtime' };
  listeners.forEach((listener) => listener());
});
window.addEventListener('synthetic-question-resync', () => {
  state = { ...state, readModelState: 'resyncing' };
  listeners.forEach((listener) => listener());
});
window.addEventListener('synthetic-question-switch', () => {
  state = { ...state, creatorAccountId: 'other' };
  listeners.forEach((listener) => listener());
});
window.addEventListener('synthetic-question-change', () => {
  state = { ...state, projection: { ...state.projection, canonical_revision: state.projection.canonical_revision + 1 } };
  listeners.forEach((listener) => listener());
});
createRoot(document.getElementById('root')!).render(
  <ThemeProvider theme={theme} defaultMode="light">
    <CssBaseline />
    <Box component="main" sx={{ maxWidth: 1200, mx: 'auto', p: { xs: 1, sm: 3 } }}>
      <ConversationQuestions transport={transport} />
    </Box>
  </ThemeProvider>,
);
