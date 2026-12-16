// @vitest-environment jsdom
import { webcrypto } from 'node:crypto';
import { ThemeProvider } from '@mui/material';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { LiteralsClient } from '../src/analytics/literalsClient';
import { parseLiterals } from '../src/analytics/literalsContract';
import { LiteralFindings } from '../src/components/analytics/LiteralFindings';
import { createLiteralsStore, type LiteralsStore } from '../src/store/literalsStore';
import { findingsBaselineFixture as baseline, findingsSource } from '../src/story-only/findingsFixtures';
import { literalsResponse } from '../src/story-only/literalsFixtures';
import { theme } from '../src/theme';
import { context } from './questionFixture';

let store: LiteralsStore;
beforeEach(() => vi.stubGlobal('crypto', webcrypto));
afterEach(() => { cleanup(); store?.actions.dispose(); vi.unstubAllGlobals(); });
function setup(overrides: Partial<LiteralsClient> = {}, filtered = false) {
  const api: LiteralsClient = { read: vi.fn(async (r) => parseLiterals(literalsResponse(r), r)), evidence: vi.fn(async (r) => findingsSource(r)), ...overrides };
  store = createLiteralsStore(api); const state = context();
  render(<ThemeProvider theme={theme}><LiteralFindings baseline={baseline} direction="all" conversation={null} controller={store}
    category={filtered ? { task: 'message_topics', category_id: 'synthetic-topic' } : null}
    transport={{ getState: () => state, subscribe: () => () => undefined }} /></ThemeProvider>);
  return api;
}
describe('LiteralFindings', () => {
  it('loads on demand, preserves spelling safely and separates normalization coverage', async () => {
    const api = setup(); expect(api.read).not.toHaveBeenCalled();
    expect(screen.getByText(/Quotes keep the original spelling/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Show phrases' }));
    const table = await screen.findByRole('table', { name: 'Phrases in messages' });
    expect(within(table).getByText('item')).toBeTruthy(); expect(within(table).getByText('<img>')).toBeTruthy();
    expect(table.querySelector('img')).toBeNull();
    expect(within(table).queryByRole('columnheader', { name: 'Type' })).toBeNull();
    expect(screen.queryByText(/3 of 4 mentions/)).toBeNull();
    expect(screen.queryByText(/Filtering by topic shows phrases and quotes/)).toBeNull();
    expect(within(table).getByRole('columnheader', { name: 'Read' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Report details' }));
    expect(screen.getByText(/3 of 4 mentions grouped.*1 could not be grouped/)).toBeTruthy();
    expect(screen.getByText(/2 read in full.*1 partly read/)).toBeTruthy();
    expect(screen.queryByText(/normalization|extraction|literal|refresh/i)).toBeNull();
  });
  it('explains topic scope when a topic is selected', async () => {
    setup({}, true);
    fireEvent.click(screen.getByRole('button', { name: 'Show phrases' }));
    expect(await screen.findByText(/Filtering by topic shows phrases and quotes/)).toBeTruthy();
  });

  it('selects and clears literal sources without changing the ranked values and opens exact highlights', async () => {
    const api = setup(); fireEvent.click(screen.getByRole('button', { name: 'Show phrases' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Show quotes for item · Row 1' }));
    await screen.findByRole('button', { name: 'Show all quotes' });
    expect(screen.getByRole('table', { name: 'Phrases in messages' }).textContent).toContain('<img>');
    expect(api.read).toHaveBeenLastCalledWith(expect.objectContaining({ subject_id: 2, category_id: 'synthetic-mention', evidence_offset: 0, expected_normalization_sha256: `sha256:${'4'.repeat(64)}` }), expect.any(AbortSignal));
    fireEvent.click(screen.getByRole('button', { name: 'Quote 1: message read in full' }));
    const dialog = await screen.findByRole('dialog', { name: 'Saved message' });
    expect(dialog.querySelector('mark')?.textContent).toBe('item'); expect(dialog.querySelector('img')).toBeNull();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: 'Show all quotes' }));
    await waitFor(() => expect(api.read).toHaveBeenLastCalledWith(expect.objectContaining({ subject_id: null, category_id: null, evidence_offset: 0 }), expect.any(AbortSignal)));
    expect(await screen.findByRole('button', { name: 'Quote 3: message read in full' })).toBeTruthy();
  });
  it('shows retained extraction coverage when normalization is not prepared', async () => {
    setup({ read: async (r) => {
      const value = literalsResponse(r); value.availability = 'unavailable'; value.unavailable_reason = 'not_prepared';
      value.normalization_sha256 = null; value.normalization_policy = null; value.normalization_coverage = null;
      value.row_page = { ...value.row_page, items: [], total: 0, has_more: false };
      value.evidence_page = { ...value.evidence_page, items: [], total: 0, has_more: false };
      return parseLiterals(value, r);
    } });
    fireEvent.click(screen.getByRole('button', { name: 'Show phrases' }));
    expect(await screen.findByText(/Phrases could not be grouped/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Report details' }));
    expect(screen.getByText(/read in full/)).toBeTruthy();
    expect(screen.queryByRole('table', { name: 'Phrases in messages' })).toBeNull();
  });
});

it('names the phrases being loaded', () => {
  setup({ read: () => new Promise(() => {}) });
  fireEvent.click(screen.getByRole('button', { name: 'Show phrases' }));
  expect(screen.getByRole('status', { name: 'Loading saved phrases' })).toBeTruthy();
});
