import { ThemeProvider } from '@mui/material/styles';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';

import type { EvidenceContext } from '../src/analytics/questionContract';
import { formatMessageTime } from '../src/analytics/formatAnalytics';
import { MessageCard } from '../src/components/analytics/MessageCard';
import { findingsResponse, findingsSource } from '../src/story-only/findingsFixtures';
import { theme } from '../src/theme';

afterEach(() => { cleanup(); vi.restoreAllMocks(); });
const reference = findingsResponse().evidence_page.items[0].reference;
const card = (source: EvidenceContext | null) => <ThemeProvider theme={theme}>
  <MessageCard state={{ source, sourceLoading: !source, sourceFailure: null }} actions={{ closeSource: vi.fn() }} />
</ThemeProvider>;

it.each([true, false])('places the original first and inside the reply, nearby=%s', nearby => {
  const source = findingsSource(reference);
  const anchor = source.items[0];
  const original = { reference: { ...reference, message_ref: 'm1:' + '0'.repeat(64), span: null,
    sent_at: nearby ? reference.sent_at : '2025-01-03T08:13:00Z' },
    text: 'Synthetic <strong>original</strong>', browser_span: null, direction: 'outbound' as const, stored_version_kept: true };
  const later = { ...original, stored_version_kept: false, text: 'Later',
    reference: { ...original.reference, message_ref: 'm1:' + '4'.repeat(64), sent_at: reference.sent_at } };
  render(card({ ...source, reply_to: nearby ? 0 : original, anchor_index: nearby ? 1 : 0,
    items: nearby ? [original, anchor, later] : [anchor, later] }));
  const dialog = screen.getByRole('dialog', { name: 'Riley Morgan' });
  const messages = within(dialog).getAllByRole('article');
  expect(messages).toHaveLength(3);
  expect(messages[0].textContent).toContain('Synthetic original');
  expect(messages[0].contains(screen.getByRole('note'))).toBe(true);
  expect(messages[1].closest('li')?.getAttribute('aria-current')).toBe('true');
  expect(messages[1].querySelector('mark')?.textContent).toBe('item');
  const reply = within(messages[1]).getByRole('blockquote');
  expect(within(reply).getByText('You')).toBeTruthy();
  expect(within(reply).getByText('Synthetic original')).toBeTruthy();
  expect(dialog.querySelectorAll('time')).toHaveLength(3);
  expect(messages[0].querySelector('time')?.textContent).toMatch(/^\d\d:\d\d$/);
  expect(screen.getAllByRole('separator')).toHaveLength(nearby ? 1 : 2);
  expect(Boolean(screen.queryByLabelText('Gap in messages'))).toBe(!nearby);
});

it('keeps the card at its final size as a single quote arrives', () => {
  const { rerender } = render(card(null));
  const dialog = screen.getByRole('dialog', { name: 'Saved message' });
  const size = () => {
    const { width, height, maxWidth, maxHeight } = getComputedStyle(dialog);
    return { width, height, maxWidth, maxHeight };
  };
  const opening = size();
  expect(opening.height).toBe('660px');
  expect(screen.getByRole('status').textContent).toBe('Opening message…');
  expect(screen.queryByRole('link')).toBeNull();
  const source = findingsSource(reference, { stored_version_kept: true });
  source.location = { conversation_id: 'Chat & A', message_id: 'm+7' };
  rerender(card(source));
  expect(screen.getByRole('dialog', { name: 'Riley Morgan' })).toBe(dialog);
  expect(size()).toEqual(opening);
  expect(screen.getByRole('link', { name: 'Open chat' }).getAttribute('href')).toBe('/inbox?conversation=Chat+%26+A&message=m%2B7');
  expect(screen.getByRole('article').contains(screen.getByRole('note'))).toBe(true);
  expect(screen.getByText('The messages around this one aren’t available.')).toBeTruthy();
});

it('centres the marked words in a message taller than the reading area', () => {
  vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(320);
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    if (this.hasAttribute('aria-current')) return new DOMRect(0, 100, 300, 920);
    if (this.tagName === 'MARK') return new DOMRect(0, 740, 40, 20);
    return new DOMRect(0, 100, 300, 320);
  });
  render(card(findingsSource(reference)));
  expect(screen.getByRole('region', { name: 'Messages' }).scrollTop).toBe(490);
});

it('returns keyboard focus to the opener on Escape', async () => {
  function Example() {
    const [open, setOpen] = useState(false);
    return <>
      <button onClick={() => setOpen(true)}>View</button>
      <MessageCard state={{ source: open ? findingsSource(reference) : null, sourceLoading: false, sourceFailure: null }}
        actions={{ closeSource: () => setOpen(false) }} />
    </>;
  }
  render(<MemoryRouter><ThemeProvider theme={theme}><Example /></ThemeProvider></MemoryRouter>);
  const opener = screen.getByRole('button', { name: 'View' });
  opener.focus();
  fireEvent.click(opener);
  const close = screen.getByRole('button', { name: 'Close' });
  expect(screen.getByRole('link', { name: 'Open chat' }).tabIndex).toBe(0);
  expect(screen.getByRole('region', { name: 'Messages' }).tabIndex).toBe(0);
  close.focus();
  fireEvent.keyDown(close, { key: 'Escape' });
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(document.activeElement).toBe(opener);
});

it('leaves a missing message timestamp blank', () => {
  expect(formatMessageTime(null)).toBe('');
  expect(formatMessageTime(undefined)).toBe('');
  expect(formatMessageTime('')).toBe('');
});

it.each(['on arrival', 'after waking'])('clears expired preview text and surrounding messages %s', when => {
  const close = vi.fn();
  const deadline = Date.now() + 60_000;
  const source = findingsSource(reference);
  source.expires_at = new Date(deadline).toISOString();
  const clock = vi.spyOn(Date, 'now').mockReturnValue(when === 'on arrival' ? deadline : deadline - 60_000);
  function Preview() {
    const [active, setActive] = useState(true);
    return <MessageCard origin="preview" state={{ source: active ? source : null, sourceLoading: false, sourceFailure: null }}
      actions={{ closeSource: () => { close(); setActive(false); } }} />;
  }
  render(<ThemeProvider theme={theme}><Preview /></ThemeProvider>);
  if (when === 'after waking') {
    expect(screen.getByRole('article')).toBeTruthy();
    clock.mockReturnValue(deadline);
    fireEvent.focus(window);
  }
  expect(close).toHaveBeenCalledOnce();
  expect(document.body.textContent).not.toMatch(/Riley Morgan|item/u);
  expect(screen.queryByRole('link', { name: 'Open chat' })).toBeNull();
});
