import { formatMessageTime } from '../src/analytics/formatAnalytics';
import { ThemeProvider } from '@mui/material/styles';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { MentionEvidenceDialog } from '../src/components/analytics/MentionEvidenceDialog';
import { findingsResponse, findingsSource } from '../src/story-only/findingsFixtures';
import { theme } from '../src/theme';

afterEach(cleanup);
it.each([true, false])('focuses one verified original and returns to the reply, nearby=%s', nearby => {
  const source = findingsSource(findingsResponse().evidence_page.items[0].reference);
  const anchor = { reference: source.reference, text: source.text, direction: source.direction, browser_span: source.browser_span };
  const target = { ...anchor, reference: { ...anchor.reference, message_ref: `m1:${'0'.repeat(64)}`, span: null },
    text: 'Synthetic original', browser_span: null, stored_version_kept: true };
  render(<ThemeProvider theme={theme}><MentionEvidenceDialog state={{ source, sourceLoading: false, sourceError: null, sourceContext: {
    schema_version: 'analytics-evidence-context.v2', reference: source.reference, checked_at: source.checked_at,
    anchor_index: nearby ? 1 : 0, items: nearby ? [target, anchor] : [anchor],
    reply_to: nearby ? 0 : target, has_earlier_stored_items: true, has_later_stored_items: false,
  } }} actions={{ closeSource: vi.fn() }} /></ThemeProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'Go to original message' }));
  expect(document.activeElement?.contains(screen.getByText('Synthetic original'))).toBe(true);
  expect(document.activeElement?.contains(screen.getByRole('note'))).toBe(true);
  if (!nearby) expect(document.activeElement?.textContent).toContain('The message this replied to');
  fireEvent.click(screen.getByRole('button', { name: 'Back to reply' }));
  expect(document.activeElement?.getAttribute('aria-current')).toBe('true');
});

it('opens saved context and renders its cited highlight and retained-history indicators', () => {
  const source = findingsSource(findingsResponse().evidence_page.items[0].reference);
  const showContext = vi.fn();
  const scroll = vi.fn();
  const original = HTMLElement.prototype.scrollIntoView;
  HTMLElement.prototype.scrollIntoView = scroll;
  try {
    render(<ThemeProvider theme={theme}><MentionEvidenceDialog state={{ source, sourceLoading: false, sourceError: null, sourceContext: {
      schema_version: 'analytics-evidence-context.v2', reference: source.reference, checked_at: source.checked_at, anchor_index: 0,
      items: [{ reference: source.reference, text: source.text, direction: source.direction,
        browser_span: source.browser_span, stored_version_kept: true }],
      has_earlier_stored_items: true, has_later_stored_items: false,
    } }} actions={{ closeSource: vi.fn(), showContext }} /></ThemeProvider>);
    expect(scroll).toHaveBeenCalledWith({ block: 'nearest' });
  } finally { HTMLElement.prototype.scrollIntoView = original; }
  expect(screen.queryByRole('button', { name: 'Show surrounding messages' })).toBeNull();
  expect(screen.queryByRole('button', { name: 'Go to original message' })).toBeNull();
  expect(screen.queryByText(/Checked against the saved message/)).toBeNull();
  expect(screen.queryByText(/messages after this|[Ll]ater messages/)).toBeNull();
  expect(screen.queryByText(/Some messages may be missing/)).toBeNull();
  const neighborhood = screen.getByLabelText('Surrounding saved messages');
  expect(within(neighborhood).getByText('Earlier messages aren’t shown, and some in between may be missing.')).toBeTruthy();
  expect(neighborhood.closest('[tabindex]')?.getAttribute('tabindex')).toBe('0');
  const label = within(neighborhood).getByText(/^This quote · Received · /);
  expect(within(neighborhood).getByRole('note').closest('[aria-current="true"]')).toBe(label.parentElement);
  expect(label.textContent).toBe('This quote · Received · ' + formatMessageTime(source.reference.sent_at));
  expect(label.textContent).not.toMatch(/\d+:\d+:\d+/);
  expect(neighborhood.querySelector('mark')?.textContent).toBe(source.text.slice(source.browser_span!.start, source.browser_span!.end));
});

it.each([
  [false, false, 'Some messages may be missing.'],
  [false, true, 'Later messages aren’t shown, and some in between may be missing.'],
  [true, true, 'Earlier and later messages aren’t shown, and some in between may be missing.'],
] as const)('shows one history notice and dates only the quote row (earlier=%s, later=%s)', (earlier, later, notice) => {
  const source = findingsSource(findingsResponse().evidence_page.items[0].reference);
  render(<ThemeProvider theme={theme}><MentionEvidenceDialog state={{ source, sourceLoading: false, sourceError: null,
    sourceContext: { schema_version: 'analytics-evidence-context.v2', reference: source.reference,
      checked_at: source.checked_at, anchor_index: 0, items: [source],
      has_earlier_stored_items: earlier, has_later_stored_items: later } }}
    actions={{ closeSource: vi.fn(), showContext: vi.fn() }} /></ThemeProvider>);
  expect(screen.getAllByText(/may be missing/).map(item => item.textContent)).toEqual([notice]);
  expect(screen.getAllByText(formatMessageTime(source.reference.sent_at), { exact: false })).toHaveLength(1);
});

it('blocks repeat requests only while the surrounding messages are unavailable', () => {
  const source = findingsSource(findingsResponse().evidence_page.items[0].reference);
  const showContext = vi.fn();
  const view = (contextError: string) => <ThemeProvider theme={theme}><MentionEvidenceDialog
    actions={{ closeSource: vi.fn(), showContext }}
    state={{ source, sourceLoading: false, sourceError: null, contextError }} /></ThemeProvider>;
  const { rerender } = render(view('Surrounding messages aren’t available.'));
  const button = screen.getByRole('button', { name: 'Show surrounding messages' });
  fireEvent.click(button);
  expect(showContext).not.toHaveBeenCalled();
  expect(button.getAttribute('aria-disabled')).toBe('true');
  rerender(view('We couldn’t open the surrounding messages. Try again.'));
  fireEvent.click(button);
  expect(showContext).toHaveBeenCalledOnce();
});

it('keeps a version notice out of the saved quotation', () => {
  const source = { ...findingsSource(findingsResponse().evidence_page.items[0].reference), stored_version_kept: true };
  render(<ThemeProvider theme={theme}><MentionEvidenceDialog state={{ source, sourceLoading: false, sourceError: null }}
    actions={{ closeSource: vi.fn() }} /></ThemeProvider>);
  expect(screen.getByRole('note').textContent).toBeTruthy();
  expect(screen.getByRole('blockquote').textContent).toBe(source.text);
});

it('puts an overflowing ordinary quote before the action in forward tab order', () => {
  const saved = findingsSource(findingsResponse().evidence_page.items[0].reference);
  const showContext = vi.fn();
  const view = (text: string) => <ThemeProvider theme={theme}><MentionEvidenceDialog
    state={{ source: { ...saved, text }, sourceLoading: false, sourceError: null }}
    actions={{ closeSource: vi.fn(), showContext }} /></ThemeProvider>;
  const height = vi.spyOn(Element.prototype, 'scrollHeight', 'get').mockImplementation(function (this: Element) {
    return this.querySelector('blockquote')?.textContent?.includes('\n') ? 620 : 120;
  });
  const visible = vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(240);
  try {
    const { rerender } = render(view(saved.text));
    const firstStop = () => screen.getByRole('dialog').querySelector('[tabindex="0"],button');
    const action = screen.getByRole('button', { name: 'Show surrounding messages' });
    expect(firstStop() === action).toBe(true);
    rerender(view(saved.text + '\nMore details'.repeat(18)));
    const reading = screen.getByRole('blockquote').closest('.MuiDialogContent-root');
    expect(firstStop() === reading).toBe(true);
    rerender(view(saved.text));
    expect(firstStop() === action).toBe(true);
    expect(showContext).not.toHaveBeenCalled();
  } finally { height.mockRestore(); visible.mockRestore(); }
});

it('keeps progress and errors together with the action outside a long scrolling quote', () => {
  const saved = findingsSource(findingsResponse().evidence_page.items[0].reference);
  const source = { ...saved, text: saved.text + '\nMore details'.repeat(18) };
  const actions = { closeSource: vi.fn(), showContext: vi.fn() };
  const view = (contextLoading: boolean, contextError?: string) =>
    <ThemeProvider theme={theme}><MentionEvidenceDialog actions={actions}
      state={{ source, sourceLoading: false, sourceError: null, contextLoading, contextError }} /></ThemeProvider>;
  const { rerender } = render(view(false));
  const action = screen.getByRole('button', { name: 'Show surrounding messages' });
  const scroller = screen.getByRole('blockquote').closest('.MuiDialogContent-root')!;
  expect(scroller.contains(action)).toBe(false);
  for (const loading of [true, false, true]) {
    rerender(view(loading, loading ? undefined : 'Try again.'));
    const feedback = screen.getByRole(loading ? 'status' : 'alert');
    expect(action.parentElement?.contains(feedback)).toBe(true);
    expect(scroller.contains(feedback)).toBe(false);
    expect(screen.getByRole('button', { name: 'Show surrounding messages' })).toBe(action);
  }
});

it.each([
  [null, null],
  ['We couldn’t open the surrounding messages. Try again.', "Couldn't open these messages. Try again."],
  ['Surrounding messages aren’t available.', 'Surrounding messages aren’t available.'],
])('keeps the narrow status line padded like the sides for %s', (contextError, expected) => {
  vi.stubGlobal('matchMedia', (media: string) => ({ matches: media.includes('max-width'), media,
    addListener: vi.fn(), removeListener: vi.fn(), addEventListener: vi.fn(), removeEventListener: vi.fn() }));
  try {
    const source = findingsSource(findingsResponse().evidence_page.items[0].reference);
    render(<ThemeProvider theme={theme}><MentionEvidenceDialog actions={{ closeSource: vi.fn(), showContext: vi.fn() }}
      state={{ source, sourceLoading: false, sourceError: null, contextError }} /></ThemeProvider>);
    const footer = screen.getByRole('button', { name: 'Show surrounding messages' }).parentElement!;
    const style = getComputedStyle(footer);
    expect(style.paddingBottom).toBe(style.paddingLeft);
    if (expected) expect(screen.getByRole('alert').textContent).toBe(expected);
  } finally { vi.unstubAllGlobals(); }
});

it.each([false, true])('starts tall quotes at their label and reveals a distant highlight when needed (%s)', distant => {
  const source = findingsSource(findingsResponse().evidence_page.items[0].reference);
  const original = HTMLElement.prototype.scrollIntoView;
  const scroll = vi.fn();
  HTMLElement.prototype.scrollIntoView = scroll;
  const bounds = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    if (this.hasAttribute('aria-current')) return new DOMRect(0, 0, 300, 800);
    if (this.tagName === 'MARK') return new DOMRect(0, distant ? 640 : 60, 40, 20);
    return new DOMRect(0, 0, 300, 320);
  });
  try {
    render(<ThemeProvider theme={theme}><MentionEvidenceDialog state={{ source, sourceLoading: false, sourceError: null,
      sourceContext: { schema_version: 'analytics-evidence-context.v2', reference: source.reference,
        checked_at: source.checked_at, anchor_index: 0, items: [source],
        has_earlier_stored_items: false, has_later_stored_items: false } }}
    actions={{ closeSource: vi.fn(), showContext: vi.fn() }} /></ThemeProvider>);
    const row = screen.getByLabelText('Surrounding saved messages').querySelector('[aria-current]')!;
    expect(scroll.mock.contexts[0]).toBe(row);
    expect(scroll).toHaveBeenNthCalledWith(1, { block: 'start' });
    expect(scroll.mock.contexts.at(-1)).toBe(distant ? row.querySelector('mark') : row);
  } finally {
    bounds.mockRestore();
    HTMLElement.prototype.scrollIntoView = original;
  }
});

it('keeps the same reading area while a quote opens', () => {
  const { rerender } = render(<ThemeProvider theme={theme}><MentionEvidenceDialog state={{ source: null, sourceError: null, sourceLoading: true }}
    actions={{ closeSource: vi.fn() }} /></ThemeProvider>);
  expect(screen.getByRole('dialog', { name: 'Saved message' })).toBeTruthy();
  expect(screen.getByRole('status').textContent).toBe('Opening message…');
  function bounds() {
    const style = getComputedStyle(screen.getByRole('dialog'));
    expect(style.minHeight).toBe('min(31rem, calc(100% - 64px))');
    expect(style.maxHeight).toBe('calc(100% - 64px)');
    expect(style.height).toBe('auto');
  }
  bounds();
  const source = findingsSource(findingsResponse().evidence_page.items[0].reference);
  rerender(<ThemeProvider theme={theme}><MentionEvidenceDialog state={{ source, sourceError: null, sourceLoading: false }}
    actions={{ closeSource: vi.fn() }} /></ThemeProvider>);
  expect(screen.getByRole('blockquote')).toBeTruthy();
  bounds();
});

it('leaves a missing message timestamp blank', () => {
  expect(formatMessageTime(null)).toBe('');
  expect(formatMessageTime(undefined)).toBe('');
  expect(formatMessageTime('')).toBe('');
});
