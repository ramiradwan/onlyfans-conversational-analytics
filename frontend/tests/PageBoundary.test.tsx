import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { PageBoundary } from '../src/components/ui/PageBoundary';
import { AppShell } from '../src/layouts/AppShell';
import { theme } from '../src/theme';

const reload = vi.fn();
let broken: boolean;
let stack: string | undefined;

function Inbox() {
  if (broken) throw Object.assign(new TypeError('Private name, account 98765'), stack && { stack });
  return <h1>Inbox workspace</h1>;
}
function Menu() {
  const navigate = useNavigate();
  return <>{['/inbox', '/analytics'].map(path => <button key={path} onClick={() => {
    window.history.replaceState(null, '', path);
    void navigate(path);
  }}>{path}</button>)}</>;
}
const show = () => render(<ThemeProvider theme={theme}>
  <MemoryRouter initialEntries={['/inbox']}>
    <Menu />
    <Routes><Route element={<AppShell />}>
      <Route path="inbox" element={<Inbox />} />
      <Route path="analytics" element={<h1>Analytics workspace</h1>} />
    </Route></Routes>
  </MemoryRouter>
</ThemeProvider>);
/** The browser loads the page again: a new page with the same storage. */
const loadAgain = () => { cleanup(); return show(); };

beforeEach(() => {
  broken = true;
  stack = undefined;
  vi.useFakeTimers();
  vi.stubGlobal('location', { ...window.location, get pathname() { return new URL(document.URL).pathname; }, reload });
  vi.spyOn(console, 'error').mockImplementation(() => {});
  window.history.replaceState(null, '', '/inbox');
});
afterEach(() => {
  cleanup();
  reload.mockReset();
  sessionStorage.clear();
  window.history.replaceState(null, '', '/');
  Reflect.deleteProperty(navigator, 'clipboard');
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it('loads a page again once after an error, and it is back', () => {
  show();
  expect(reload).toHaveBeenCalledOnce();
  expect(screen.queryByText('This page couldn’t load.')).toBeNull();
  broken = false;
  loadAgain();
  expect(screen.getByRole('heading', { name: 'Inbox workspace' })).toBeTruthy();
  expect(reload).toHaveBeenCalledOnce();
});

const copies = () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  return writeText;
};

it('then says what couldn’t load, with its details, while the other pages keep working', async () => {
  const writeText = copies();
  stack = 'TypeError: Private name\n    at Inbox (http://bridge.localhost:17871/assets/inbox-4f2a.js:3:5)';
  show();
  loadAgain();
  expect(reload).toHaveBeenCalledOnce();
  expect(screen.getByRole('heading', { name: 'This page couldn’t load.' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'This page couldn’t load. Show details' }));
  // The title stands on the page already. The card has it only as its name.
  const dialog = screen.getByRole('dialog', { name: 'This page couldn’t load.' });
  expect(dialog.textContent).toMatch(/^The app ran into an error\.page_failed · \d\d:\d\d/);
  await act(async () => { fireEvent.click(within(dialog).getByRole('button', { name: 'Copy details' })); });
  const text: string = writeText.mock.calls[0]![0];
  expect(text.split('\n')[0]).toBe('Conversation Analytics: page_failed TypeError inbox-4f2a.js:3:5');
  expect(document.body.textContent + text).not.toMatch(/Private|98765/);
  fireEvent.click(screen.getByText('/analytics'));
  expect(screen.getByRole('heading', { name: 'Analytics workspace' })).toBeTruthy();
  expect(screen.queryByText('This page couldn’t load.')).toBeNull();
  // The page that failed is drawn anew when she comes back to it.
  broken = false;
  fireEvent.click(screen.getByText('/inbox'));
  expect(screen.getByRole('heading', { name: 'Inbox workspace' })).toBeTruthy();
});

it('copies the place of an error only from a script, never from the address of a page', async () => {
  const writeText = copies();
  stack = ['TypeError: Private name', 'at http://bridge.localhost:17871/inbox/Private-98765:1:7',
    'at run (http://bridge.localhost:17871/inbox?conversation=98765:2:9)', 'at Inbox (http://bridge.localhost:17871/assets/index-77aa.js:12:34)'].join('\n    ');
  show();
  loadAgain();
  fireEvent.click(screen.getByRole('button', { name: 'This page couldn’t load. Show details' }));
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Copy details' })); });
  const text: string = writeText.mock.calls[0]![0];
  expect(text.split('\n')[0]).toBe('Conversation Analytics: page_failed TypeError index-77aa.js:12:34');
  expect(text).not.toMatch(/Private|98765/);
});

it('loads a page again after a later, separate error, and never in a circle', () => {
  show();
  loadAgain();
  vi.advanceTimersByTime(9 * 60_000);
  loadAgain();
  expect(reload).toHaveBeenCalledOnce();
  vi.advanceTimersByTime(60_000);
  loadAgain();
  expect(reload).toHaveBeenCalledTimes(2);
});

it('shows the failure at once where the page can’t remember that it was loaded again', () => {
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new DOMException('Denied', 'SecurityError'); });
  render(<ThemeProvider theme={theme}><PageBoundary><Inbox /></PageBoundary></ThemeProvider>);
  expect(reload).not.toHaveBeenCalled();
  expect(screen.getByRole('heading', { name: 'This page couldn’t load.' })).toBeTruthy();
});
