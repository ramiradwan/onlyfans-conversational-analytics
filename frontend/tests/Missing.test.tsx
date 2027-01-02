import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { Missing, ReadSign } from '../src/components/ui/Missing';
import { bridgeTransportStore as store } from '../src/store/transportStore';
import { theme } from '../src/theme';
import { connectionGrace } from '../src/utils/connectionGrace';
import { missingStatus } from '../src/utils/freshnessPresentation';

const now = Date.parse('2026-07-01T14:57:00Z');
const failure = { missing: 'messages', recovery: 'repeats', since: now - 60_000, next: now + 7000, answer: 'private value' } as const;

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(now);
  store.setConnection('connected');
  history.replaceState(null, '', '/inbox/private-name?chat=98765');
});
afterEach(() => {
  cleanup();
  store.reset();
  connectionGrace.dispose();
  history.replaceState(null, '', '/');
  Reflect.deleteProperty(navigator, 'clipboard');
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

function open(writeText: (text: string) => Promise<void>, next: number | null = failure.next, answer: string | null = failure.answer) {
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  render(<ThemeProvider theme={theme}>
    <ReadSign failure={{ ...failure, next, answer }} />
    <Missing failure={{ ...failure, next, answer }}><span>private message</span></Missing>
  </ThemeProvider>);
  const mark = screen.getByRole('button', { name: 'Messages couldn’t load. Show details' });
  mark.focus();
  fireEvent.click(mark);
  const dialog = screen.getByRole('dialog', { name: 'Messages couldn’t load.' });
  return { mark, dialog, copy: () => act(async () => { fireEvent.click(within(dialog).getByRole('button', { name: 'Copy details' })); }) };
}

it.each([
  [null, 'no_answer', 'Loading took too long.'],
  ['unreadable', 'answer_unreadable', 'The app ran into an error.'],
  ['no_connection', 'no_connection', 'The app isn’t answering.'],
  ['503', 'app_busy', 'The app wasn’t ready.'],
  ['starting', 'app_starting', 'The app wasn’t ready.'],
] as const)('shows and copies the same cause for %s', async (answer, code, cause) => {
  const write = vi.fn().mockResolvedValue(undefined);
  const { dialog, copy } = open(write, null, answer);
  expect(within(dialog).getByText(cause)).toBeTruthy();
  expect(dialog.textContent).not.toContain('Inbox');
  await copy();
  expect(write.mock.calls[0][0].split('\n').slice(0, 3)).toEqual(['Conversation Analytics: ' + code, cause, 'Where: Inbox, Messages']);
});

it('counts down only in the open details, copies safe facts and gives focus back on Escape', async () => {
  const write = vi.fn().mockResolvedValue(undefined);
  const { mark, dialog, copy } = open(write);
  expect(within(dialog).getByText('Messages couldn’t load.')).toBeTruthy();
  expect(dialog.textContent).toContain('The app ran into an error. Next try in 7 s.');
  expect(within(dialog).getByText(/^unknown · \d\d:\d\d$/)).toBeTruthy();
  expect(mark.querySelector('svg')?.getAttribute('width')).toBe('28');
  expect(mark.dataset.phase).toBe('waiting');
  expect(within(dialog).getByText(/Next try in 7 s/).closest('[aria-live], [role="status"]')).toBeNull();
  act(() => vi.advanceTimersByTime(6000));
  expect(within(dialog).getByText(/Next try in 1 s/)).toBeTruthy();
  act(() => vi.advanceTimersByTime(1000));
  expect(dialog.textContent).not.toContain('Next try');
  expect(mark.dataset.phase).toBe('trying');
  await copy();
  expect(write).toHaveBeenCalledWith(['Conversation Analytics: unknown', 'The app ran into an error.',
    'Where: Inbox, Messages', 'Since: 2026-07-01 14:56 UTC', 'Copied: 2026-07-01 14:57 UTC'].join('\n'));
  expect(within(dialog).getByRole('status').textContent).toBe('Copied');
  fireEvent.keyDown(dialog, { key: 'Escape' });
  act(() => vi.advanceTimersByTime(500));
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(document.activeElement).toBe(mark);
});

it.each([null, failure.next])('selects the safe text only once after copy failed, next %s', async next => {
  const write = vi.fn().mockRejectedValue(new Error('private error'));
  const { dialog, copy } = open(write, next);
  if (!next) expect(within(dialog).queryByText(/Next try/)).toBeNull();
  await copy();
  const selected = write.mock.calls[0]![0];
  expect(getSelection()?.toString()).toBe(selected);
  getSelection()?.removeAllRanges();
  act(() => vi.advanceTimersByTime(60_000));
  expect(getSelection()?.rangeCount).toBe(0);
  expect(dialog.querySelector('pre')?.textContent).toBe(selected);
});

it('shows and copies the version that Windows shows and the last failures, which only the window of the app has', async () => {
  const entries = ['2026-07-01T14:50:01Z 1.0.13.0 inbox inbox_damaged ProjectionDamaged app.transport.manager:1158 x1 4f2a9c01',
    '2026-07-01T14:50:09Z 1.0.13.0 app child_stopped - - x1 77aa0102'];
  const invoke = vi.fn(async (..._call: unknown[]): Promise<unknown> => ({ failure: null, version: '1.0.13.0', entries }));
  vi.stubGlobal('__TAURI__', { core: { invoke } });
  store.bindAccount('private-account');
  store.acceptSession({ creator_account_id: 'private-account', bridge_session_id: 'private-session', connection_id: 'private-connection',
    negotiated_protocol_version: '2', server_version: '0.7.5' });
  const write = vi.fn().mockResolvedValue(undefined);
  const { dialog, copy } = open(write);
  const above = within(dialog).getByRole('button', { name: 'Copy details' });
  await act(async () => {});
  expect(invoke.mock.calls).toEqual([['desktop_window', { action: 'details' }]]);
  expect(within(dialog).getByText(/^unknown · \d\d:\d\d · version 1\.0\.13\.0$/)).toBeTruthy();
  const shown = dialog.querySelector('pre')!;
  expect(shown.textContent).toBe(entries.join('\n'));
  // The entries arrive later, so they come below everything that is already there.
  expect(above.compareDocumentPosition(shown) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  await copy();
  const text: string = write.mock.calls[0]![0];
  expect(text).not.toContain('private');
  expect(text).not.toContain('0.7.5');
  expect(text.split('\n').slice(-4)).toEqual(['Version: 1.0.13.0', 'Last entries:', ...entries]);
});

it.each([undefined, { core: { invoke: async () => { throw new Error('refused'); } } }, { core: { invoke: async () => ({ version: 1 }) } }])(
  'leaves the version out where the window does not give it (%#)', async shell => {
    vi.stubGlobal('__TAURI__', shell);
    const write = vi.fn().mockResolvedValue(undefined);
    const { dialog, copy } = open(write);
    await copy();
    expect(dialog.textContent + write.mock.calls[0]![0]).not.toMatch(/version|entries/i);
  });

it.each([
  ['conversations', 'Conversations'], ['dashboard', 'Your numbers'], ['analytics', 'Analytics'],
  ['topics', 'Topics'], ['phrases', 'Phrases'], ['report', 'Your report'], ['messages', 'Messages'],
  ['topicMessages', 'Messages'], ['subjects', 'Subjects'],
] as const)('changes the title in the open details as the visible %s change', (missing, name) => {
  const view = (retained: boolean) => <ThemeProvider theme={theme}>
    <ReadSign failure={{ ...failure, missing }} retained={retained} />
  </ThemeProvider>;
  const { rerender } = render(view(false));
  const sign = screen.getByRole('button', { name: name + ' couldn’t load. Show details' });
  fireEvent.click(sign);
  expect(screen.getByRole('dialog', { name: name + ' couldn’t load.' })).toBeTruthy();
  rerender(view(true));
  const title = name + ' couldn’t update.';
  expect(sign.getAttribute('aria-label')).toBe(title + ' Show details');
  expect(within(screen.getByRole('dialog', { name: title })).getByText(title)).toBeTruthy();
});

it('leaves each slot empty while the program is away', () => {
  render(<ThemeProvider theme={theme}>
    <ReadSign failure={failure} />
    <ReadSign failure={{ ...failure, missing: 'topics' }} />
    <ReadSign failure={null} />
  </ThemeProvider>);
  act(() => { store.setConnection('reconnecting'); connectionGrace.observe(false, true); vi.advanceTimersByTime(2999); });
  expect(screen.getAllByRole('button')).toHaveLength(2);
  act(() => vi.advanceTimersByTime(1));
  expect(screen.queryAllByRole('button')).toHaveLength(0);
  act(() => store.setConnection('connected'));
  expect(screen.getAllByRole('button')).toHaveLength(2);
});

it('keeps the time of the last connection in the header', () => {
  expect(missingStatus({ shown: now - 120_000 }, new Date(now), 'UTC').label).toBe('Updated 14:55');
  expect(missingStatus({}, new Date(now), 'UTC').label).toBe('Some things couldn’t load');
});

it('uses a closed ring for counts without a scheduled attempt', () => {
  render(<ThemeProvider theme={theme}><ReadSign failure={{ missing: 'dashboard', recovery: 'repeats' }} /></ThemeProvider>);
  const button = screen.getByRole('button', { name: 'Your numbers couldn’t load. Show details' });
  expect(button.dataset.phase).toBe('closed');
  expect(button.querySelector('path')).toBeTruthy();
  fireEvent.click(button);
  expect(screen.getByRole('dialog').textContent).toMatch(/app_error · \d+:\d+/);
  expect(screen.getByRole('dialog').textContent).not.toContain('Next try');
});

it.each(['repeats', 'invalid', 'none'] as const)('uses the shared ending for %s', recovery => {
  const problem = { ...failure, recovery, next: recovery === 'repeats' ? failure.next : null };
  const { container } = render(<ThemeProvider theme={theme}>
    <ReadSign failure={problem} />
    <Missing failure={problem}><i data-placeholder="text" /></Missing>
  </ThemeProvider>);
  const button = screen.queryByRole('button');
  if (recovery === 'none') {
    expect(button).toBeNull();
    expect(screen.getByText('This conversation is no longer available.').closest('[role="alert"], [data-read]')).toBeNull();
    return;
  }
  expect(button?.dataset.phase).toBe(recovery === 'repeats' ? 'waiting' : 'closed');
  expect(container.querySelector('[data-read="resting"] [data-placeholder]')).toBeTruthy();
  const title = screen.getByText('Messages couldn’t load.');
  expect(title.getAttribute('role')).toBe('status');
  fireEvent.click(button!);
  expect(within(screen.getByRole('dialog')).getByRole('button', { name: 'Copy details' })).toBeTruthy();
});

it('announces one failure while the light changes through earlier tries', () => {
  const view = (next: number) => <ThemeProvider theme={theme}>
    <ReadSign failure={{ ...failure, next }} />
    <Missing failure={{ ...failure, next }}><i /></Missing>
  </ThemeProvider>;
  const { rerender, container } = render(view(now + 30_000));
  const status = screen.getByRole('status');
  const changes = new MutationObserver(() => {});
  changes.observe(status, { subtree: true, childList: true, characterData: true });
  for (const [next, phase, light] of [[now, 'trying', 'lit'], [now + 4000, 'waiting', 'resting']] as const) {
    rerender(view(next));
    expect(screen.getByRole('button').dataset.phase).toBe(phase);
    expect(container.querySelector('[data-read]')?.getAttribute('data-read')).toBe(light);
    expect(screen.getByRole('status')).toBe(status);
    expect(status.textContent).toBe('Messages couldn’t load.');
  }
  expect(changes.takeRecords()).toHaveLength(0);
  changes.disconnect();
});

it.each([true, false])('keeps focus in the returning part with details open = %s', async details => {
  const view = (missing: boolean) => <ThemeProvider theme={theme}>
    <section aria-label="Messages"><ReadSign failure={missing ? failure : null} /></section>
  </ThemeProvider>;
  const { rerender } = render(view(true));
  const button = screen.getByRole('button');
  button.focus();
  if (details) fireEvent.click(button);
  rerender(view(false));
  await act(async () => {});
  expect(screen.getByRole('region').contains(document.activeElement)).toBe(true);
});
