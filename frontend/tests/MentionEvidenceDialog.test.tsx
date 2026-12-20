import { formatMessageTime } from '../src/analytics/formatAnalytics';
import { ThemeProvider } from '@mui/material/styles';
import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { MentionEvidenceDialog } from '../src/components/analytics/MentionEvidenceDialog';
import { findingsResponse, findingsSource } from '../src/story-only/findingsFixtures';
import { theme } from '../src/theme';

afterEach(cleanup);
it('opens saved context and renders its cited highlight and retained-history indicators', () => {
  const source = findingsSource(findingsResponse().evidence_page.items[0].reference);
  const showContext = vi.fn();
  const scroll = vi.fn();
  const original = HTMLElement.prototype.scrollIntoView;
  HTMLElement.prototype.scrollIntoView = scroll;
  try {
    render(<ThemeProvider theme={theme}><MentionEvidenceDialog state={{ source, sourceLoading: false, sourceError: null, sourceContext: {
      schema_version: 'analytics-evidence-context.v2', reference: source.reference, checked_at: source.checked_at, anchor_index: 0,
      items: [{ reference: source.reference, text: source.text, direction: source.direction, browser_span: source.browser_span }],
      has_earlier_stored_items: true, has_later_stored_items: false,
    } }} actions={{ closeSource: vi.fn(), showContext }} /></ThemeProvider>);
    expect(scroll).toHaveBeenCalledWith({ block: 'nearest' });
  } finally { HTMLElement.prototype.scrollIntoView = original; }
  expect(screen.queryByRole('button', { name: 'Show surrounding messages' })).toBeNull();
  expect(screen.queryByText(/Checked against the saved message/)).toBeNull();
  expect(screen.queryByText(/messages after this|Later messages not shown/)).toBeNull();
  expect(screen.getByText(/Some messages may be missing/)).toBeTruthy();
  const neighborhood = screen.getByLabelText('Surrounding saved messages');
  expect(within(neighborhood).getByText('Earlier messages not shown.')).toBeTruthy();
  expect(neighborhood.closest('[tabindex]')?.getAttribute('tabindex')).toBe('0');
  const label = within(neighborhood).getByText(/^This quote · Received · /);
  expect(screen.getByText(/^Received · /).textContent).toBe(label.textContent?.replace('This quote · ', ''));
  expect(label.textContent).not.toMatch(/\d+:\d+:\d+/);
  expect(neighborhood.querySelector('mark')?.textContent).toBe(source.text.slice(source.browser_span!.start, source.browser_span!.end));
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
