import { ThemeProvider } from '@mui/material/styles';
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it } from 'vitest';
import { SetupPrompt } from '../src/components/SetupPrompt';
import { theme } from '../src/theme';

afterEach(cleanup);
it('shows the setup prompt with the browser connection handoff', () => {
  render(<ThemeProvider theme={theme}><MemoryRouter><SetupPrompt title="Set up your browser to see your message counts" /></MemoryRouter></ThemeProvider>);
  expect(screen.getByRole('heading', { name: 'Set up your browser to see your message counts' })).toBeTruthy();
  expect(screen.getByText('New messages appear in this app once the extension is connected. Full analytics is optional.')).toBeTruthy();
  expect(screen.getByRole('link', { name: 'Continue in browser' }).getAttribute('href')).toBe('/settings#browser-extension');
  expect(screen.queryByRole('list')).toBeNull();
});
