import { ThemeProvider } from '@mui/material/styles';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { analyticsWindowLabel, formatCount } from '../src/analytics';
import { GraphSummaryPanel } from '../src/components/graph';
import {
  storyAnalyticsModel,
  storyWindowSources,
} from '../src/story-only/analyticsFixtures';
import { GraphExplorerPresentation } from '../src/views/GraphExplorerView';
import { theme } from '../src/theme';
import { renderedText } from './renderedText';

afterEach(() => cleanup());

describe('relationship graph presentation', () => {
  it.each([[null, 'Analytics couldn’t load.'], [storyAnalyticsModel, 'Analytics couldn’t update.']] as const)(
    'names a failed graph read according to the visible summary (%s)', (data, title) => {
      render(<ThemeProvider theme={theme}>
        <GraphExplorerPresentation windowSource={storyWindowSources.graph} queryGate={{ enabled: false, reason: 'Unavailable' }}
          state={{ status: 'error', data, previousStatus: data ? 'model' : null, isRefreshing: false, message: null,
            failure: { recovery: 'repeats', since: Date.now(), next: null, answer: '500' } }} />
      </ThemeProvider>);
      expect(screen.getByRole('button', { name: title + ' Show details' })).toBeTruthy();
    },
  );

  it('keeps the estimate warning with the failed update', () => {
    render(<ThemeProvider theme={theme}>
      <GraphExplorerPresentation windowSource={storyWindowSources.graph} queryGate={{ enabled: false, reason: 'Unavailable' }}
        state={{ status: 'error', data: storyAnalyticsModel, previousStatus: 'baseline', isRefreshing: false, message: null,
          failure: { recovery: 'invalid', since: Date.now(), next: null, answer: '422' } }} />
    </ThemeProvider>);
    expect(screen.getByText('Early estimates')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Analytics details' })).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Analytics couldn’t update. Show details' }));
    expect(screen.getByRole('dialog').textContent).toContain('app_error_422');
    expect(screen.getByRole('dialog').textContent).not.toContain('early estimates');
  });

  it('shows canonical summary counts and gates unavailable query controls', () => {
    render(
      <ThemeProvider theme={theme} defaultMode="light">
        <GraphSummaryPanel
          summary={storyAnalyticsModel.graph}
          queryGate={{ enabled: false, reason: 'Bounded query API is not integrated.' }}
          windowSource={storyWindowSources.graph}
        />
      </ThemeProvider>,
    );

    expect(screen.getByText(formatCount(84))).toBeTruthy();
    expect(screen.getByText(formatCount(126))).toBeTruthy();
    expect(
      screen.getAllByText(renderedText(analyticsWindowLabel(storyWindowSources.graph))).length,
    ).toBe(4);
    expect(screen.getByText('Bounded query API is not integrated.')).toBeTruthy();
    expect((screen.getByLabelText('Relationship question') as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: 'Ask' }) as HTMLButtonElement).disabled).toBe(true);
  });
});
