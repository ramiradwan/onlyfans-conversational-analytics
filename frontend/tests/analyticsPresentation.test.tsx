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
  toneDays,
  type AnalyticsReadState,
  type AnalyticsToneDays,
  type AnalyticsWindowSource,
} from '../src/analytics';
import {
  AnalyticsFilterRow,
  AnalyticsPresentation,
  SentimentEngagementTrend,
} from '../src/components/analytics';
import {
  storyAnalyticsModel,
  storyAnalyticsState,
  storyCountingState,
  storyAvailableState,
  storyBaselineState,
  storyDateRange,
  storyWindowSources,
} from '../src/story-only/analyticsFixtures';
import { theme } from '../src/theme';
import { RecurringMentionsAcquisition } from '../src/components/analytics/RecurringMentionsAcquisition';
import { PageHeader, pageStatus } from './pageHeader';
import { announcements, longGap, pass } from './renewal';
import { expectedCalendarDate, expectedCalendarRange, renderedText } from './renderedText';

const PANELS = ['Message tone over time', 'Your replies', 'Topics'] as const;
const line = () => pageStatus().label;
const cards = () => PANELS.map((name) => screen.getByRole('region', { name }).outerHTML).join('');

function withTheme(content: React.ReactNode) {
  return render(
    <ThemeProvider theme={theme} defaultMode="light">
      {content}
    </ThemeProvider>,
  );
}

function analytics(state: AnalyticsReadState) {
  return withTheme(
    <>
      <PageHeader />
      <AnalyticsPresentation
        state={state}
        dateRange={storyDateRange}
        onDateRangeChange={() => undefined}
      />
    </>,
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
  const view = (state: AnalyticsReadState, dateRange = storyDateRange) => <ThemeProvider theme={theme} defaultMode="light">
    <PageHeader />
    <AnalyticsPresentation state={state} dateRange={dateRange} onDateRangeChange={() => {}} />
  </ThemeProvider>;
  const slots = () => [...document.querySelectorAll('[data-result-slot]')];

  it('puts a block in place of every value at once and holds nothing of the old results', () => {
    const page = render(view(storyAvailableState));
    const old = slots().flatMap(slot => slot.textContent!.split(/\s+/)).filter(word => /\d/.test(word) || storyAnalyticsModel.topics.some(topic => topic.label === word));
    expect(old.length).toBeGreaterThan(5);
    page.rerender(view(storyAnalyticsState('renewing')));
    expect(slots().length).toBeGreaterThan(5);
    for (const slot of slots()) {
      expect(slot.getAttribute('aria-busy')).toBe('true');
      for (const word of old.filter(value => value !== '+1' && value !== '-1')) expect(slot.textContent).not.toContain(word);
    }
    for (const name of PANELS) expect(screen.getByRole('region', { name }).textContent).not.toContain('—');
    expect(screen.queryAllByRole('button', { name: /tone, / })).toEqual([]);
    expect(document.querySelector('[data-visual="tone-baseline"]')!.getAttribute('x2'))
      .not.toBe(document.querySelector('[data-visual="tone-baseline"]')!.getAttribute('x1'));
    expect(document.querySelector('[data-placeholder="chart"]')).toBeTruthy();
  });

  it('says what is coming after 2 seconds, without moving anything, and once', async () => {
    const page = render(view(storyAvailableState));
    vi.useFakeTimers();
    const { said, stop } = announcements();
    page.rerender(view(storyAnalyticsState('renewing')));
    await longGap('Getting your analytics ready…', said, cards);
    page.rerender(view(storyAvailableState));
    await pass(1000);
    expect(line()).toBe('');
    page.rerender(view(storyAnalyticsState('renewing')));
    await pass(1900);
    page.rerender(view(storyAvailableState));
    await pass(20_000);
    expect(said).toEqual(['Getting your analytics ready…', 'Your analytics are ready']);
    stop();
  });

  it('names a read of newly chosen dates at once, and never a read that only brings the shown ones up to date', async () => {
    const page = render(view(storyAvailableState));
    vi.useFakeTimers();
    const { said, stop } = announcements();
    const shown = storyAvailableState.data!.range!;
    page.rerender(view({ ...storyAvailableState, isRefreshing: true }, shown));
    await pass(20_000);
    expect([line(), said]).toEqual(['', []]);
    const chosen = { ...storyDateRange };
    const before = cards();
    page.rerender(view({ ...storyAvailableState, isRefreshing: true }, chosen));
    expect(pageStatus()).toEqual({ label: 'Updating your analytics…', sentence: 'Your last results are shown below.', icon: 'ring' });
    expect(cards()).toBe(before);
    await pass(20_000);
    page.rerender(view({ ...storyAvailableState, data: { ...storyAnalyticsModel, range: chosen } }, chosen));
    await pass(20_000);
    expect(line()).toBe('');
    expect(said).toEqual(['Updating your analytics…']);
    stop();
  });

  it('shows the same cards when it opens during a renewal', () => {
    const page = render(view(storyAnalyticsState('renewing')));
    const opened = cards();
    page.rerender(view(storyAnalyticsState('loading')));
    expect(cards()).toBe(opened);
    expect(line()).toBe('');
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
      expect(screen.getByRole('tab', { name: 'What fans keep saying' }).getAttribute('aria-selected')).toBe('true');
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
    expect(screen.queryByRole('tab', { name: 'What fans keep saying' })).toBeNull();
    mounted.rerender(view(true)); fireEvent.click(screen.getByRole('tab', { name: 'What fans keep saying' }));
    expect(screen.getByRole('tabpanel').textContent).toBe('Recurring report contents');
    fireEvent.click(screen.getByRole('tab', { name: 'Topics' }));
    expect(screen.getByRole('tabpanel').textContent).toBe('Saved findings');
    fireEvent.click(screen.getByRole('tab', { name: 'What fans keep saying' }));
    mounted.rerender(view());
    expect(screen.getByRole('tab', { name: 'What fans keep saying', selected: true })).toBeTruthy();
    expect(within(screen.getByRole('tabpanel')).getByRole('status').textContent)
      .toBe('Reports aren’t enabled for this account on this computer.');
    expect(screen.queryByText('Recurring report contents')).toBeNull();
    fireEvent.click(screen.getByRole('tab', { name: 'Summary' }));
    expect(screen.getByRole('tab', { name: 'Summary', selected: true })).toBeTruthy();
    expect(screen.queryByRole('tab', { name: 'What fans keep saying' })).toBeNull();
  });
  it('opens with every card in its place, a block for each value and no words', () => {
    analytics(storyAnalyticsState('loading'));
    for (const name of PANELS) {
      const card = screen.getByRole('region', { name });
      expect(card.getAttribute('aria-busy')).toBe('true');
      expect(within(card).queryByText('—')).toBeNull();
      const blocks = card.querySelectorAll('[data-placeholder]');
      expect(blocks.length).toBeGreaterThan(0);
      for (const block of blocks) expect(block.closest('[aria-hidden="true"]')).toBeTruthy();
    }
    expect(line()).toBe('');
    expect(screen.queryByRole('progressbar')).toBeNull();
  });

  it('renders unavailable', () => {
    analytics({
      status: 'unavailable',
      data: null,
      isRefreshing: false,
    });
    // The service answers so until the first message, which is no failure.
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('heading', { name: 'No messages to show yet' })).toBeTruthy();
    expect(line()).toBe('');
  });

  it('says in the descriptions that tone and topics are estimates', () => {
    analytics(storyBaselineState);
    expect(screen.getByText('Estimated average tone each day.')).toBeTruthy();
    expect(screen.getByText('An estimate of what conversations are about.')).toBeTruthy();
    expect(line()).toBe('');
    expect(screen.getAllByText(formatCount(12)).length).toBeGreaterThan(0);
  });

  it('keeps the prior frame visible while a filtered refetch is in progress', () => {
    const { container } = analytics({ status: 'model', data: storyAnalyticsModel, message: null, isRefreshing: true });
    expect(container.querySelector('[aria-busy="true"]')).toBeNull();
    expect(screen.queryByRole('progressbar')).toBeNull();
    expect(screen.getAllByText(formatCount(12)).length).toBeGreaterThan(0);
  });

  it('renders error and preserves a prior complete frame when supplied', () => {
    analytics({
      status: 'error',
      data: storyAnalyticsModel,
      isRefreshing: false,
      message: null,
      failure: { recovery: 'repeats', since: Date.now(), next: null, answer: '500' },
      previousStatus: 'model',
    });
  expect(pageStatus().label).toBe('');
  expect(screen.getByRole('button', { name: /Analytics couldn’t update/ })).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getAllByText(formatCount(12)).length).toBeGreaterThan(0);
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
    const end = screen.getByLabelText('End date');
    fireEvent.change(screen.getByLabelText('Start date'), { target: { value: '2026-02-02' } });
    fireEvent.change(end, { target: { value: '2026-02-01' } });
    const error = screen.getByText('Choose a valid date range.');
    expect(document.getElementById(end.getAttribute('aria-describedby')!)).toBe(error);
    expect(getComputedStyle(error).visibility).toBe('visible');
    fireEvent.change(end, { target: { value: '2026-02-03' } });
    expect(end.hasAttribute('aria-describedby')).toBe(false);
    expect(error.isConnected).toBe(true);
    expect(getComputedStyle(error).visibility).toBe('hidden');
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

  it('names the first and last day with messages under the chart', () => {
    analytics(storyAvailableState);
    const tone = within(screen.getByRole('region', { name: 'Message tone over time' }));
    expect(tone.getByText(renderedText(expectedCalendarDate('2026-06-02')))).toBeTruthy();
    expect(tone.getByText(renderedText(expectedCalendarDate('2026-06-28')))).toBeTruthy();
    expect(screen.queryByText(/^Covers/)).toBeNull();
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
    const none = within(screen.getByRole('region', { name: 'Message tone over time' })).getByText('No results for these dates.');
    // It stands in the place of the big number, without its narrow letter spacing.
    expect(getComputedStyle(none).letterSpacing).toBe('normal');
    expect(line()).toBe('');
    expect(screen.getByText('No topics found for these dates.')).toBeTruthy();
    expect(document.querySelector('[data-visual="uncounted-days"]')!.getAttribute('width')).toBe('0');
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

    const topicView = screen.getByRole('list', { name: 'Topics' });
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
    // The average of the 48 messages, not the 0.35 of the last day.
    expect(within(sentimentPanel).getByText(`${formatSentimentScore(7.83 / 48)} on average`)).toBeTruthy();
    expect(screen.queryByText(renderedText(formatPercentValue(3750)))).toBeNull();
    expect(topicView.textContent).not.toContain('Unavailable');
    expect(screen.queryByText(/bounded projection/)).toBeNull();
  });

  it('shows chart values on hover and keyboard focus and exposes a table view', () => {
    withTheme(<SentimentEngagementTrend days={toneDays(storyAvailableState)} none={null} />);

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
    const rows = within(screen.getByRole('table', { name: 'Message tone over time data' })).getAllByRole('row');
    expect(rows[1].textContent).toContain(expectedCalendarDate('2026-06-28'));
    expect(rows.at(-1)!.textContent).toContain(expectedCalendarDate('2026-06-02'));
    expect(screen.queryByRole('img', { name: /Message tone over time/ })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Chart' }));
    expect(screen.queryByRole('table')).toBeNull();
    expect(screen.getByRole('img', { name: /Message tone over time/ })).toBeTruthy();
  });
});

describe('the average tone', () => {
  const day = (value: number, sampleCount: number, date = '2026-06-28') => ({ at: date + 'T00:00:00.000Z', value, sampleCount });
  const trend = (points: AnalyticsToneDays['points'], countedFrom = -Infinity) => <ThemeProvider theme={theme}>
    <SentimentEngagementTrend days={{ first: '2026-06-01T00:00:00.000Z', last: '2026-06-28T00:00:00.000Z', points, countedFrom }} none={null} />
  </ThemeProvider>;
  const said = () => document.querySelector('[data-visual="average-tone"]')?.textContent;

  it.each([
    ['positive', '+', 0.35], ['neutral', '•', 0.02], ['negative', '−', -0.35],
  ] as const)('is one %s word with its sign, whatever the last day was', (polarity, sign, value) => {
    render(trend([day(value, 30, '2026-06-02'), day(-value, 1)]));
    const average = (value * 30 - value) / 31;
    expect(said()).toBe(sign + sentimentLabel(average) + formatSentimentScore(average) + ' on average');
    const mark = screen.getByText(sign, { selector: '[data-visual="average-tone"] [aria-hidden]' });
    expect(getComputedStyle(mark).color).toBe(`var(--bridge-palette-sentiment-${polarity})`);
  });

  it.each([
    [0.05, 'Neutral', '+0.05'], [0.054, 'Neutral', '+0.05'], [0.056, 'Positive', '+0.06'],
    [-0.05, 'Neutral', '−0.05'], [-0.056, 'Negative', '−0.06'], [-0.001, 'Neutral', '0.00'], [0.004, 'Neutral', '0.00'],
  ])('gives %s the same word and number for a day and for the average of its messages', (value, word, score) => {
    render(trend([day(value, 3)]));
    const plain = (text: string | null | undefined) => text!.replace(/(?<=\d),(?=\d)/g, '.');
    expect(plain(screen.getByRole('button', { name: /3 messages$/ }).getAttribute('aria-label'))).toContain(`: ${word} tone, ${score}, `);
    expect(plain(said()).slice(1)).toBe(word + score + ' on average');
  });

  it('counts every message once and waits until all days are counted', () => {
    const { rerender } = render(trend([day(0.4, 3), day(-0.2, 1, '2026-06-20')], Date.parse('2026-06-20')));
    expect(said()).toBeUndefined();
    rerender(trend([day(0.4, 3), day(-0.2, 1, '2026-06-20')]));
    expect(said()).toContain(formatSentimentScore(0.25));
  });

  it('gives the area the colours of the words and the line none of them', () => {
    render(trend([day(-0.3, 4, '2026-06-02'), day(0.3, 4)]));
    const stroke = document.querySelector('[data-visual="tone-line"]')!.getAttribute('stroke');
    const stops = [...document.querySelectorAll('[gradientUnits] stop')].map((stop) => [stop.getAttribute('offset'), stop.getAttribute('stop-color')]);
    expect(stroke).toContain('chart-neutral');
    expect(stops).toEqual([['0', expect.stringContaining('chart-positive')], ['0', expect.stringContaining('chart-negative')]]);
    // The colour changes on the zero line.
    const [area, zero] = ['[gradientUnits]', '[data-visual="tone-baseline"]'].map((name) => document.querySelector(name)!.getAttribute('y1'));
    expect(area).toBe(zero);
  });
});

it('keeps results legible while updating and leaves the date row in place', () => {
  analytics({ ...storyAvailableState, isRefreshing: true });
  expect(screen.getByText('Your replies').closest('[aria-busy="true"]')).toBeNull();
  for (let node: HTMLElement | null = screen.getByText('Your replies'); node; node = node.parentElement) {
    expect(Number(getComputedStyle(node).opacity || 1)).toBe(1);
  }
  expect(screen.getByRole('region', { name: 'Scroll through topics' }).getAttribute('tabindex')).toBe('0');
});

it('takes its status out of the header with the Summary, and says it at once on the way back', () => {
  const { unmount } = withTheme(<><PageHeader /><AnalyticsPresentation state={storyCountingState} dateRange={storyDateRange}
    onDateRangeChange={() => {}} findings={<div>Saved findings</div>} /></>);
  expect(line()).toBe('Getting your analytics ready…');
  fireEvent.click(screen.getByRole('tab', { name: 'Topics' }));
  expect(line()).toBe('');
  fireEvent.click(screen.getByRole('tab', { name: 'Summary' }));
  expect(line()).toBe('Getting your analytics ready…');
  unmount();
  withTheme(<PageHeader />);
  expect(line()).toBe('');
});

it('shows five topics on their way in rows as high as the finished ones', () => {
  analytics(storyAnalyticsState('loading'));
  const card = screen.getByRole('region', { name: 'Topics' });
  expect(card.querySelectorAll('li')).toHaveLength(5);
  expect([...card.querySelectorAll('thead th')].map((cell) => cell.textContent)).toEqual(expect.arrayContaining(['Topic', 'Messages', 'Share']));
  expect(card.querySelectorAll('tbody tr')).toHaveLength(5);
  expect([...card.querySelectorAll('li, tbody tr')].map((row) => row.textContent!.trim())).toEqual(Array(10).fill(''));
  // Nothing of them is a topic for a screen reader or the keyboard.
  expect(screen.queryByRole('list', { name: 'Topics' })).toBeNull();
});

it('describes a first count without implying there were previous results', () => {
  analytics(storyCountingState);
  expect(line()).toBe('Getting your analytics ready…');
});
