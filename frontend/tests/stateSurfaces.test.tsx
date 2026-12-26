import { Popover } from '@mui/material';
import { ThemeProvider } from '@mui/material/styles';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState, type ReactElement, type ReactNode } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';

import { emptyHeader, PageHeader, pageStatus } from './pageHeader';
import { startWith } from './programFixture';
import { DashboardConnection } from '../src/components/OnboardingEmptyActivity';
import { Covered, useOpenUncovered } from '../src/components/ui/Covered';
import { StartupState, StateCard } from '../src/components/ui/StateCard';
import { StatusText } from '../src/components/ui/StatusText';
import type { BrowserSurfacePayload } from '../src/protocol';
import { startupCopy } from '../src/services/startupCopy';
import { theme } from '../src/theme';
import { EXTENSION_LABELS } from '../src/utils/statusCopy';
import AnalyticsView from '../src/views/AnalyticsView';

const show = (ui: ReactElement) => render(ui, {
  wrapper: ({ children }: { children: ReactNode }) => <ThemeProvider theme={theme}><MemoryRouter><PageHeader />{children}</MemoryRouter></ThemeProvider>,
});
const noStatus = { label: '', sentence: '', icon: undefined };

afterEach(cleanup);

it('leaves the header empty beside a failure and offers a retry only where one can help', () => {
  const retry = vi.fn();
  const { rerender } = show(<StateCard title="It couldn’t load" body="Something is missing." onRetry={retry} />);
  expect(screen.getByRole('alert').querySelector('h2')!.textContent).toBe('It couldn’t load');
  expect(pageStatus()).toEqual(emptyHeader);
  fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
  expect(retry).toHaveBeenCalledOnce();
  rerender(<StateCard title="It couldn’t load" body="The app keeps trying." />);
  expect(screen.queryByRole('button')).toBeNull();
});

it('leaves the header as it is beside content that is not there yet', () => {
  show(<StateCard kind="empty" title="Nothing yet" body="It will appear here." />);
  expect(screen.queryByRole('alert')).toBeNull();
  expect(pageStatus()).toEqual(noStatus);
});

it('shows a start as a line while it runs and as the card once it failed', () => {
  const { rerender } = show(<StartupState message={startupCopy.report.starting} />);
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.getByText(startupCopy.report.starting)).toBeTruthy();
  rerender(<StartupState message={startupCopy.report.retrying} />);
  expect([...screen.getByRole('alert').querySelectorAll('h2, p')].map((line) => line.textContent))
    .toEqual(['We couldn’t open your report.', 'The app keeps trying.']);
});

it('shows one card and leaves the header empty on each analytics tab whose content failed to open', async () => {
  const stop = startWith({ findings: 'unavailable', analytics: 'unavailable' });
  try {
    show(<AnalyticsView />);
    const tabs = screen.getAllByRole('tab');
    expect(tabs.map((tab) => tab.textContent)).toEqual(['Summary', 'Conversation questions', 'Topics']);
    for (const tab of tabs) {
      fireEvent.click(tab);
      expect([tab.textContent, screen.queryAllByRole('alert').length, pageStatus()]).toEqual([tab.textContent, 1, emptyHeader]);
    }
  } finally { cleanup(); stop(); }
});

it('keeps the content under its cover and takes the focus from it', () => {
  function Counter() {
    const [count, setCount] = useState(0);
    return <button onClick={() => setCount(count + 1)}>Count {count}</button>;
  }
  const page = (cover: ReactNode) => <Covered cover={cover}><Counter /></Covered>;
  const { rerender } = show(page(null));
  const button = screen.getByRole('button');
  fireEvent.click(button);
  button.focus();
  rerender(page(<p>Covered</p>));
  expect(screen.queryByRole('button')).toBeNull();
  expect(button.closest('[inert]')).toBeTruthy();
  expect(document.activeElement!.textContent).toBe('Covered');
  rerender(page(null));
  expect(screen.getByRole('button', { name: 'Count 1' })).toBe(button);
  expect(button.closest('[inert]')).toBeNull();
  expect(document.activeElement).toBe(button);
});

it('leaves the focus where someone put it while the content was covered', () => {
  const page = (cover: ReactNode) => <><button>Elsewhere</button><Covered cover={cover}><button>Inside</button></Covered></>;
  const { rerender } = show(page(null));
  screen.getByRole('button', { name: 'Inside' }).focus();
  rerender(page(<p>Covered</p>));
  const elsewhere = screen.getByRole('button', { name: 'Elsewhere' });
  elsewhere.focus();
  rerender(page(null));
  expect(document.activeElement).toBe(elsewhere);
  // Without the focus in the content, a cover takes none.
  rerender(page(<p>Covered</p>));
  rerender(page(null));
  expect(document.activeElement).toBe(elsewhere);
});

it('closes a menu of the content under the cover and opens it again after it', async () => {
  function Menu() {
    const [anchor, setAnchor] = useState<HTMLElement | null>(null);
    return <>
      <button onClick={event => setAnchor(event.currentTarget)}>More</button>
      <Popover open={useOpenUncovered(Boolean(anchor))} anchorEl={anchor} transitionDuration={0} slotProps={{ paper: { role: 'dialog' } }}><button>Item</button></Popover>
    </>;
  }
  // The inner cover stands for shapes under the card of a failure.
  const page = (cover: ReactNode) => <Covered cover={cover}><Covered cover={cover && 'Shapes'}><Menu /></Covered></Covered>;
  const { rerender } = show(page(null));
  const more = screen.getByRole('button', { name: 'More' });
  more.focus();
  fireEvent.click(more);
  screen.getByRole('button', { name: 'Item' }).focus();
  rerender(page(<p>Covered</p>));
  expect(screen.queryByRole('dialog')).toBeNull();
  await waitFor(() => expect(document.activeElement!.textContent).toBe('Covered'));
  rerender(page(null));
  expect(screen.getByRole('dialog').contains(document.activeElement)).toBe(true);
});

it('shows a status as text in a place that holds every label', () => {
  const { container, rerender } = show(<StatusText data-testid="status" label="On" labels={EXTENSION_LABELS} tone="success" />);
  const place = screen.getByTestId('status');
  expect(place.textContent).toBe('On');
  expect(place.querySelectorAll('[aria-hidden="true"]')).toHaveLength(EXTENSION_LABELS.length);
  expect(container.querySelector('.MuiChip-root')).toBeNull();
  rerender(<StatusText data-testid="status" label={null} labels={EXTENSION_LABELS} />);
  expect(place.textContent).toBe('');
  expect(place.querySelectorAll('[aria-hidden="true"]')).toHaveLength(EXTENSION_LABELS.length);
});

it('shows no status of the browser extension while the app itself has no connection', () => {
  const browser: BrowserSurfacePayload = { capture: 'active', legal_review_required: false, site_access: 'granted', history_permission: 'granted', reported_at: '2026-06-28T00:00:00.000Z' };
  const row = (desktopConnected: boolean) => <DashboardConnection browser={browser} canViewSettings connection="connected" current
    desktopConnected={desktopConnected} />;
  const { rerender } = show(row(true));
  expect(screen.getByText('Connected')).toBeTruthy();
  rerender(row(false));
  for (const label of EXTENSION_LABELS) expect(screen.queryByText(label)).toBeNull();
  expect(screen.getByRole('heading', { name: 'Browser extension' })).toBeTruthy();
});
