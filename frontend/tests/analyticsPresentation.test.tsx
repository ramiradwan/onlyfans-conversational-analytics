import { ThemeProvider } from '@mui/material/styles';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  analyticsWindowLabel,
  formatCount,
  formatDecimal,
  formatPercentValue,
  formatRatioPercent,
  formatSentimentScore,
  sentimentLabel,
  type AnalyticsReadState,
  type AnalyticsWindowSource,
  type AnalyticsWindowSources,
} from '../src/analytics';
import {
  AnalyticsFilterRow,
  AnalyticsPresentation,
  SentimentEngagementTrend,
} from '../src/components/analytics';
import {
  storyAnalyticsModel,
  storyAnalyticsState,
  storyAvailableState,
  storyBaselineState,
  storyDateRange,
  storyWindowSources,
} from '../src/story-only/analyticsFixtures';
import { theme } from '../src/theme';
import { RecurringMentionsAcquisition } from '../src/components/analytics/RecurringMentionsAcquisition';
import { announcements, longGap, pass } from './renewal';
import { expectedCalendarDate, expectedCalendarRange, renderedText } from './renderedText';

const PANELS = ['Message tone over time', 'Your replies', 'Topics'] as const;

function withTheme(content: React.ReactNode) {
  return render(
    <ThemeProvider theme={theme} defaultMode="light">
      {content}
    </ThemeProvider>,
  );
}

function analytics(
  state: AnalyticsReadState,
  windowSources: AnalyticsWindowSources = storyWindowSources,
) {
  return withTheme(
    <AnalyticsPresentation
      state={state}
      dateRange={storyDateRange}
      onDateRangeChange={() => undefined}
      windowSources={windowSources}
    />,
  );
}

function withEffectiveWindow(
  source: AnalyticsWindowSource,
  start: string | null,
  end: string | null,
): AnalyticsWindowSource {
  return {
    ...source,
    provenance: {
      ...source.provenance,
      effective_window: { scope: 'effective', start, end },
    },
  };
}

afterEach(() => { cleanup(); vi.useRealTimers(); });

describe('the summary while its results are renewed', () => {
  const view = (state: AnalyticsReadState) => <ThemeProvider theme={theme} defaultMode="light">
    <AnalyticsPresentation state={state} dateRange={storyDateRange} onDateRangeChange={() => {}} windowSources={storyWindowSources} />
  </ThemeProvider>;
  const slots = () => [...document.querySelectorAll('[data-result-slot]')];

  it('fills every empty slot at once with quiet shapes that hold nothing of the old results', () => {
    const page = render(view(storyAvailableState));
    const old = slots().flatMap(slot => slot.textContent!.split(/\s+/)).filter(word => /\d/.test(word) || storyAnalyticsModel.topics.some(topic => topic.label === word));
    expect(old.length).toBeGreaterThan(5);
    page.rerender(view(storyAnalyticsState('renewing')));
    expect(slots().length).toBeGreaterThan(5);
    for (const slot of slots()) {
      expect(slot.children).toHaveLength(1);
      expect(slot.firstElementChild!.getAttribute('aria-hidden')).toBe('true');
      expect(slot.firstElementChild!.childElementCount).toBeGreaterThan(0);
      for (const word of old) expect(slot.textContent).not.toContain(word);
      for (const shape of slot.querySelectorAll('*')) expect(getComputedStyle(shape).animationName || 'none').toBe('none');
    }
  });

  it('says what is coming after 2 seconds, without moving anything, and once', async () => {
    const page = render(view(storyAvailableState));
    vi.useFakeTimers();
    const { said, stop } = announcements();
    page.rerender(view(storyAnalyticsState('renewing')));
    await longGap('Updating your analytics…', said);
    expect(getComputedStyle(screen.getByRole('progressbar', { name: 'Refreshing analytics' }).parentElement!).visibility).toBe('visible');
    page.rerender(view(storyAvailableState));
    await pass(1000);
    expect(screen.queryByText('Updating your analytics…')).toBeNull();
    page.rerender(view(storyAnalyticsState('renewing')));
    await pass(1900);
    page.rerender(view(storyAvailableState));
    await pass(20_000);
    expect(said).toEqual(['Updating your analytics…']);
    stop();
  });

  it('shows the first loading state when it opens during a renewal', () => {
    const page = render(view(storyAnalyticsState('renewing')));
    expect(screen.getByText('Getting your analytics ready…').closest('[role="status"]')).toBeTruthy();
    expect(slots()).toEqual([]);
    page.rerender(view(storyAvailableState));
    page.rerender(view(storyAnalyticsState('renewing')));
    expect(screen.queryByText('Getting your analytics ready…')).toBeNull();
    expect(slots().length).toBeGreaterThan(5);
  });
});

describe('analytics presentation states', () => {
  it('opens the paid card when it becomes available, without adopting a purchase', () => {
    window.history.replaceState(null, '', '/analytics#unlock');
    let adoptions = 0;
    const view = (available: boolean) => <ThemeProvider theme={theme}>
      <AnalyticsPresentation state={storyAvailableState} dateRange={storyDateRange} onDateRangeChange={() => {}}
        recurringMentions={<RecurringMentionsAcquisition kind="paid" account="fixture" scope="fixture"
          canAcquire={available} acquired={false} onAdopt={() => { adoptions++; }} />} />
    </ThemeProvider>;
    try {
      const mounted = render(view(false));
      expect(screen.getByRole('tab', { name: 'Recurring mentions' }).getAttribute('aria-selected')).toBe('true');
      expect(window.location.hash).toBe('#unlock');
      mounted.rerender(view(true));
      expect(document.activeElement).toBe(screen.getByRole('region', { name: 'Full report purchase' }));
      expect(window.location.hash).toBe('');
      expect(adoptions).toBe(0);
    } finally {
      window.history.replaceState(null, '', '/');
    }
  });
  it('requires the optional recurring mentions entry and leaves the other free analytics tabs available', () => {
    const view = (pilot = false) => <ThemeProvider theme={theme}><AnalyticsPresentation state={storyAvailableState} dateRange={storyDateRange}
      onDateRangeChange={() => {}} findings={<div>Saved findings</div>} recurringMentions={pilot ? <div>Recurring report contents</div> : null} /></ThemeProvider>;
    const mounted = render(view());
    expect(screen.queryByRole('tab', { name: 'Recurring mentions' })).toBeNull();
    mounted.rerender(view(true)); fireEvent.click(screen.getByRole('tab', { name: 'Recurring mentions' }));
    expect(screen.getByRole('tabpanel').textContent).toBe('Recurring report contents');
    fireEvent.click(screen.getByRole('tab', { name: 'Topics' }));
    expect(screen.getByRole('tabpanel').textContent).toBe('Saved findings');
    fireEvent.click(screen.getByRole('tab', { name: 'Recurring mentions' }));
    mounted.rerender(view());
    expect(screen.getByRole('tab', { name: 'Recurring mentions', selected: true })).toBeTruthy();
    expect(within(screen.getByRole('tabpanel')).getByRole('status').textContent)
      .toBe('Reports aren’t enabled for this account on this computer.');
    expect(screen.queryByText('Recurring report contents')).toBeNull();
    fireEvent.click(screen.getByRole('tab', { name: 'Summary' }));
    expect(screen.getByRole('tab', { name: 'Summary', selected: true })).toBeTruthy();
    expect(screen.queryByRole('tab', { name: 'Recurring mentions' })).toBeNull();
  });
  it('renders loading', () => {
    analytics({
      status: 'loading',
      data: null,
      isRefreshing: false,
      message: 'Loading your analytics…',
    });
    expect(screen.getByRole('status').textContent).toContain('Loading your analytics');
  });

  it('renders unavailable', () => {
    analytics({
      status: 'unavailable',
      data: null,
      isRefreshing: false,
      message: 'Analytics aren’t available for this account yet.',
    });
    expect(screen.getByText('Analytics are unavailable')).toBeTruthy();
  });

  it('labels baseline output explicitly', () => {
    analytics(storyBaselineState);
    expect(screen.getByText('Early estimates')).toBeTruthy();
    expect(screen.getByText(/early estimates\./)).toBeTruthy();
  });

  it('renders available output without a baseline label', () => {
    analytics(storyAvailableState);
    expect(screen.queryByText('Early estimates')).toBeNull();
    expect(screen.getAllByText(formatCount(12)).length).toBeGreaterThan(0);
  });

  it('keeps the prior frame visible while a filtered refetch is in progress', () => {
    const { container } = analytics({ status: 'model', data: storyAnalyticsModel, message: null, isRefreshing: true });
    expect(container.querySelector('[aria-busy="true"]')).toBeTruthy();
    expect(screen.getByRole('progressbar', { name: 'Refreshing analytics' })).toBeTruthy();
    expect(screen.getAllByText(formatCount(12)).length).toBeGreaterThan(0);
  });

  it('renders error and preserves a prior complete frame when supplied', () => {
    analytics({
      status: 'error',
      data: storyAnalyticsModel,
      isRefreshing: false,
      message: 'The app keeps trying.',
      previousStatus: 'model',
    });
    expect(screen.getByRole('alert').textContent).toContain('Couldn’t refresh');
    expect(screen.getAllByText(formatCount(12)).length).toBeGreaterThan(0);
  });

  it('keeps the baseline disclosure when a failed refresh retains baseline data', () => {
    analytics({
      status: 'error',
      data: storyAnalyticsModel,
      isRefreshing: false,
      message: 'The app keeps trying.',
      previousStatus: 'baseline',
    });
    const alert = screen.getByRole('alert');
    expect(alert.textContent).toContain('Couldn’t refresh');
    expect(alert.textContent).toContain('The early estimates below are still available.');
    expect(screen.queryByText('Early estimates')).toBeNull();
  });
});

describe('analytics dates, units and accessible trend detail', () => {
  it('keeps date fields as native editable date controls', () => {
    withTheme(
      <AnalyticsFilterRow
        value={storyDateRange}
        onApply={() => undefined}
      />,
    );

    expect(screen.getByText('Date range')).toBeTruthy();
    const summary = screen.getByText('Date range').nextElementSibling?.textContent ?? '';
    expect(summary).not.toContain(storyDateRange.startDate);
    expect(summary).toBe(expectedCalendarRange(storyDateRange.startDate, storyDateRange.endDate));

    fireEvent.click(screen.getByRole('button', { name: 'Change dates' }));
    for (const label of ['Start date', 'End date']) {
      const fields = screen.getAllByLabelText(label);
      expect(fields.length).toBeGreaterThan(0);
      for (const field of fields) {
        expect(field.getAttribute('type')).toBe('date');
        expect(field.closest('.MuiTextField-root')).toBeTruthy();
      }
    }
  });

  it('describes message dates in plain words', () => {
    const source = storyWindowSources.topics;
    const sameMonth = analyticsWindowLabel(
      withEffectiveWindow(source, '2026-06-02T08:00:00Z', '2026-06-28T20:00:00Z'),
    );
    expect(sameMonth).toBe(`Covers ${expectedCalendarRange('2026-06-02', '2026-06-28')}`);
    const sameDay = analyticsWindowLabel(
      withEffectiveWindow(source, '2026-06-02T08:00:00Z', '2026-06-02T20:00:00Z'),
    );
    expect(sameDay).toBe(`Covers ${expectedCalendarDate('2026-06-02')}`);
    expect(analyticsWindowLabel(withEffectiveWindow(source, null, null))).toBe('No results for these dates');
    expect(
      analyticsWindowLabel(withEffectiveWindow(storyWindowSources.graph, null, null)),
    ).toBe('No results yet');
  });

  it('shows a shared date label once when every panel covers the same messages', () => {
    analytics(storyAvailableState);

    const label = renderedText(analyticsWindowLabel(storyWindowSources.topics));
    expect(screen.getAllByText(label)).toHaveLength(1);
    for (const name of PANELS) {
      expect(within(screen.getByRole('region', { name })).queryByText(label)).toBeNull();
    }
    expect(screen.queryByText(/Data window/)).toBeNull();
  });

  it('labels each panel when the panels cover different messages', () => {
    const topics = withEffectiveWindow(
      storyWindowSources.topics,
      '2026-06-10T00:00:00.000Z',
      '2026-06-20T00:00:00.000Z',
    );
    analytics(storyAvailableState, { ...storyWindowSources, topics });

    const sharedLabel = renderedText(analyticsWindowLabel(storyWindowSources.sentimentTrend));
    const topicsLabel = renderedText(analyticsWindowLabel(topics));
    expect(topicsLabel).not.toBe(sharedLabel);
    const regions = {
      'Message tone over time': sharedLabel,
      'Your replies': sharedLabel,
      Topics: topicsLabel,
    };
    for (const [name, label] of Object.entries(regions)) {
      expect(within(screen.getByRole('region', { name })).getByText(label)).toBeTruthy();
    }
    expect(screen.getAllByText(sharedLabel)).toHaveLength(2);
  });

  it('keeps zero values visible and uses plain empty states', () => {
    const zeroModel = {
      ...storyAnalyticsModel,
      topics: [],
      sentimentTrend: [],
      response: {
        ...storyAnalyticsModel.response,
        averageHandlingMinutes: 0,
        silencePercent: 0,
        turns: 0,
        responseCoverage: 0,
        responseOpportunityCount: 0,
        respondedCount: 0,
      },
    };
    analytics({ ...storyAvailableState, data: zeroModel });

    const repliesPanel = screen.getByRole('region', { name: 'Your replies' });
    const replies = within(repliesPanel);
    expect(replies.getByText('Messages you replied to').parentElement?.querySelector('dd')?.textContent).toBe(formatRatioPercent(0));
    expect(replies.getByText(`${formatCount(0)} of ${formatCount(0)} messages`, { exact: true })).toBeTruthy();
    expect(replies.getByText('Turns per conversation').parentElement?.querySelector('dd')?.textContent).toBe(formatDecimal(0, 0));
    expect(screen.getByText('Nothing to show for these dates.')).toBeTruthy();
    expect(screen.getByText('No topics found for these dates.')).toBeTruthy();
  });

  it('shows a dash for reply numbers that have no data', () => {
    analytics({
      ...storyAvailableState,
      data: {
        ...storyAnalyticsModel,
        response: {
          ...storyAnalyticsModel.response,
          averageHandlingMinutes: null,
          responseCoverage: null,
          turns: null,
        },
      },
    });

    const replies = within(screen.getByRole('region', { name: 'Your replies' }));
    expect(replies.getAllByText('—', { exact: true })).toHaveLength(3);
    expect(replies.queryByText(/Unavailable/)).toBeNull();
  });

  it('preserves percent units and displays sentiment on its signed range', () => {
    analytics(storyAvailableState);

    const topicView = screen.getByRole('list', { name: 'Topics and trend' });
    const responsePanel = screen.getByRole('region', { name: 'Your replies' });
    const sentimentPanel = screen.getByRole('region', {
      name: 'Message tone over time',
    });
    expect(topicView.textContent).toContain(formatPercentValue(37.5));
    expect(topicView.textContent).toContain(formatPercentValue(12.5));
    const response = within(responsePanel);
    expect(response.getByText('Messages you replied to').parentElement?.querySelector('dd')?.textContent).toBe(formatRatioPercent(0.75));
    expect(response.getByText(`${formatCount(15)} of ${formatCount(20)} messages`, { exact: true })).toBeTruthy();
    expect(responsePanel.textContent).not.toContain('Silence');
    expect(sentimentPanel.textContent).toContain(formatSentimentScore(0.35));
    expect(screen.queryByText(renderedText(formatPercentValue(3750)))).toBeNull();
    expect(topicView.textContent).not.toContain('Unavailable');
    expect(screen.queryByText(/bounded projection/)).toBeNull();
  });

  it('shows chart values on hover and keyboard focus and exposes a table view', () => {
    const engagement = storyAnalyticsModel.sentimentTrend.map((point, index) => ({
      ...point,
      value: 0.5 + index * 0.08,
    }));
    withTheme(
      <SentimentEngagementTrend
        sentiment={storyAnalyticsModel.sentimentTrend}
        engagement={engagement}
      />,
    );

    const latest = storyAnalyticsModel.sentimentTrend.at(-1)?.value ?? 0;
    expect(screen.getByLabelText('Chart legend').textContent).toContain(
      `Tone: ${sentimentLabel(latest)} ${formatSentimentScore(latest)}`,
    );
    const negativeMark = screen.getByRole('button', { name: /Negative tone/ });
    expect(negativeMark.getAttribute('data-hit-target')).toBe('24');
    fireEvent.focus(negativeMark);
    expect(screen.getByRole('tooltip').textContent).toContain('Negative tone');
    fireEvent.blur(negativeMark);

    const positiveMarks = screen.getAllByRole('button', { name: /Positive tone/ });
    fireEvent.mouseEnter(positiveMarks[0]);
    expect(screen.getByRole('tooltip').textContent).toContain('Positive tone');
    fireEvent.mouseLeave(positiveMarks[0]);

    expect(screen.queryByRole('table')).toBeNull();
    const tableToggle = screen.getByRole('button', { name: 'Table' });
    expect(tableToggle.getAttribute('aria-pressed')).toBe('false');
    fireEvent.click(tableToggle);
    expect(tableToggle.getAttribute('aria-pressed')).toBe('true');
    expect(
      screen.getByRole('table', { name: 'Message tone over time data' }),
    ).toBeTruthy();
    expect(screen.queryByRole('img', { name: /Message tone over time/ })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Chart' }));
    expect(screen.queryByRole('table')).toBeNull();
    expect(screen.getByRole('img', { name: /Message tone over time/ })).toBeTruthy();
  });
});

it('keeps results legible while updating and leaves the date row in place', () => {
  analytics({ ...storyAvailableState, isRefreshing: true });
  expect(screen.getByRole('progressbar', { name: 'Refreshing analytics' })).toBeTruthy();
  expect(screen.queryByText('Updating…')).toBeNull();
  expect(screen.getByText('Your last results are shown below.').closest('[aria-busy="true"]')).toBeNull();
  expect(screen.getByText('Your replies').closest('[aria-busy="true"]')).toBeTruthy();
  expect(screen.getByText('Your last results are shown below.').closest('[role="status"]')?.getAttribute('role')).toBe('status');
  expect(screen.getByText('Your last results are shown below.').closest('[data-reserved-region]')?.getAttribute('data-reserved-region')).toBe('analytics-notice');
  for (let node: HTMLElement | null = screen.getByText('Your replies'); node; node = node.parentElement) {
    expect(Number(getComputedStyle(node).opacity || 1)).toBe(1);
  }
  expect(screen.getByRole('region', { name: 'Scroll through topics' }).getAttribute('tabindex')).toBe('0');
});

it('describes a first build without implying there were previous results', () => {
  analytics({ status: 'building', data: null, isRefreshing: false, previousStatus: null, message: 'Preparing' });
  expect(screen.queryByText('Updating your analytics')).toBeNull();
  expect(screen.getByText('Getting your analytics ready…')).toBeTruthy();
});
