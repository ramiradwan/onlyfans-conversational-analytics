import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useStore } from 'zustand';

import { AnalyticsClientError, AnalyticsContractError, fetchAnalyticsUpdate, formatDateLabel, lastMonth, rangeDates, type AnalyticsDateRange } from '../src/analytics';
import { AnalyticsPresentation } from '../src/components/analytics';
import type { SystemStatePayload } from '../src/protocol/types';
import { acceptReadiness, startReadiness } from '../src/services/startupReadiness';
import { createAnalyticsStore } from '../src/store/analyticsStore';
import { createBridgeTransportStore } from '../src/store/transportStore';
import { theme } from '../src/theme';
import { analyticsUpdateFixture } from './analyticsFixture';
import { emptyHeader, PageHeader, pageStatus } from './pageHeader';
import { announcements, pass } from './renewal';

const TODAY = '2026-06-30';
const WAITING = 'Getting your analytics ready…';
const FULL = 'Disk full · free some space';
const at = (day: string) => `${day}T00:00:00.000Z`;
const back = (days: number) => new Date(Date.parse(at(TODAY)) - days * 86_400_000).toISOString().slice(0, 10);
/** Days with messages, newest first. The third day from today has none. */
const daysBack = (count: number) => Array.from({ length: count }, (_, index) => index).filter((index) => index !== 2).map(back);

type Service = ReturnType<typeof service>;
let store: ReturnType<typeof createAnalyticsStore>;
let stopReadiness = () => {};

/** Answers as the service does: a range it has not counted is refused with its first and last day. */
function service(messages: string[]) {
  const source = createBridgeTransportStore();
  source.bindAccount('creator-1');
  source.setConnection('connected');
  let marker = 0;
  let diskFull = false;
  let removals = 0;
  let findings = 0;
  /** False while the program can't say what a read would get. */
  let known = true;
  /** The day back to which every message is counted, null before the first, undefined at the end. */
  let counted: string | null | undefined = null;
  let days = messages;
  const trend = () => [...new Set(days)].sort().map((day) => ({ date: at(day), message_count: Number(day.slice(8)), sentiment_score: 0.5 }));
  const tell = (publications: SystemStatePayload['publications']) => act(() => source.setSystem({
    creator_account_id: source.getState().creatorAccountId!, processing_mode: 'realtime', readiness: 'ready', updated_at: new Date().toISOString(), detail: null, publications,
  }));
  const send = () => tell({
    findings: String(findings), ...(diskFull ? { disk_full: true as const } : {}), ...(known ? { metrics: String(marker) } : {}),
    ...(counted === undefined || !known ? {} : { counting: { removals, counted_from: counted && at(counted), days: trend().filter(({ date }) => counted && date >= at(counted)) } }),
  });
  const read = vi.fn(async ({ range = lastMonth }: { range?: AnalyticsDateRange }) => {
    const { startDate, endDate } = rangeDates(range);
    const inRange = trend().filter(({ date }) => (!startDate || date >= at(startDate)) && (!endDate || date <= at(endDate)));
    if (counted !== undefined && !(startDate && counted && counted <= startDate)) {
      throw new AnalyticsClientError({ status: 503, code: 'analytics_projection_building', message: 'Building', availability: 'building',
        days: inRange.length ? [inRange[0].date.slice(0, 10), inRange.at(-1)!.date.slice(0, 10)] : [] });
    }
    const update = analyticsUpdateFixture();
    update.sentiment_trend.trend = inRange;
    const count = days.filter((day) => inRange.some(({ date }) => date === at(day))).length;
    update.response_time_metrics = { ...update.response_time_metrics, average_handling_time_minutes: count || null, response_coverage: count ? 0.5 : null,
      responded_count: count, response_opportunity_count: count * 2, turns: count || null };
    update.topics = count ? [{ ...update.topics[0], volume: count }] : [];
    return update;
  });
  return {
    source, read,
    count: (day: string | null | undefined) => { if (day === undefined && counted !== undefined) marker++; counted = day; send(); },
    message: (day: string) => { days = [...days, day]; marker++; send(); },
    disk: (full: boolean) => { diskFull = full; send(); },
    know: (answers: boolean) => { known = answers; send(); },
    /** The newest messages are removed, and the count begins again. */
    start: (without: number, removed: number) => { days = days.slice(without); removals = removed; counted = null; marker++; },
    /** A message without a tone is removed. */
    remove: () => { removals++; send(); },
    /** While the rows can't answer, the program repeats what it told last beside its new findings. */
    repeat: () => tell({ ...source.getState().publications, findings: String(++findings) }),
    send,
  };
}

function Page() {
  const state = useStore(store);
  return <><PageHeader /><AnalyticsPresentation state={state.state} dateRange={state.dateRange} diskFull={state.diskFull}
    onDateRangeChange={(range) => void state.actions.setDateRange(range)} /></>;
}

async function open(world: Service) {
  store = createAnalyticsStore({ source: world.source, fetchUpdate: world.read, readPublication: async () => null });
  render(<ThemeProvider theme={theme}><Page /></ThemeProvider>);
  await act(() => store.getState().actions.activate());
}

/** The connection tells the page how many removals there were. */
function startup() {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' })));
  stopReadiness = startReadiness(vi.fn(), 'scope');
  const ready = (removals: number) => act(() => { acceptReadiness({ binding: 'scope', inbox: 'ready', findings: 'ready', analytics: 'ready', removals }); });
  ready(0);
  return ready;
}

async function choose(name: string) {
  fireEvent.click(screen.getByRole('button', { name: 'Change dates' }));
  await act(async () => { fireEvent.click(screen.getByRole('button', { name })); });
  await pass(300);
}

const line = () => pageStatus().label;
const region = (name: string) => screen.getByRole('region', { name });
const replies = () => [...document.querySelectorAll('[data-visual="reply-metric-value"]')].map((value) => value.textContent);
/** While a value is still coming, a block stands in its place and no dash, which says that there is none. */
const coming = ['', '', ''];
/** Each reply value of a finished range of so many days with messages. */
const finished = (days: number) => [expect.stringContaining(String(days)), expect.stringContaining('50'), String(days)];
const topics = () => screen.queryAllByRole('list', { name: 'Topics' }).map((list) => list.textContent);
const range = () => screen.getByText('Date range').nextElementSibling!.textContent;
/** What stands in the place of the average tone. */
const tone = () => region('Message tone over time').querySelector('[data-visual="average-tone"] > p')?.textContent ?? '';
const marks = () => new Map([...region('Message tone over time').querySelectorAll<HTMLElement>('[data-hit-target]')]
  .map((mark) => [mark.getAttribute('aria-label')!, mark.getAttribute('style')]));
const extent = () => [...region('Message tone over time').querySelectorAll('[aria-hidden="true"] > .MuiTypography-caption')].map((label) => label.textContent);
const shade = () => {
  const { x, width } = document.querySelector<SVGRectElement>('[data-visual="uncounted-days"]')!.attributes as unknown as Record<string, Attr>;
  const zero = document.querySelector('[data-visual="tone-baseline"]')!;
  // The zero line begins where the shade ends.
  expect(Number(zero.getAttribute('x2'))).toBe(Number(x.value) + Number(width.value));
  return Number(width.value);
};
/** Every value on the page, with where it stands. */
const values = () => new Map<string, unknown>([
  ...marks(), ['first and last day', extent().join()],
  ...replies().flatMap((value, index) => value ? [[`reply ${index}`, value] as const] : []),
  ...topics().map((text) => ['topics', text] as const),
  ...[tone()].filter(Boolean).map((text) => ['tone', text] as const),
]);

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(`${TODAY}T15:00:00Z`);
});
afterEach(() => {
  store.getState().actions.deactivate();
  cleanup();
  stopReadiness();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  vi.unstubAllEnvs();
});

it('grows by whole days, shows the averages once at the end and changes no value it has shown', async () => {
  const world = service(daysBack(45));
  world.send();
  const { said, stop } = announcements();
  await open(world);
  expect(range()).toBe('Last 30 days');
  expect(extent()).toEqual([formatDateLabel(back(29), 'UTC'), formatDateLabel(TODAY, 'UTC')]);
  expect([replies(), topics(), marks().size]).toEqual([coming, [], 0]);
  expect(document.querySelector('[data-placeholder="chart"]')).toBeTruthy();
  const axis = document.querySelector('[data-visual="tone-baseline"]')!;
  const all = Number(axis.getAttribute('x1')) - Number(axis.getAttribute('x2'));
  expect(all).toBeGreaterThan(0);
  expect(pageStatus()).toEqual({ label: WAITING, sentence: 'A value appears when all its messages are counted.', icon: 'ring' });

  let before = values();
  let covered = all;
  for (let day = 0; day < 29; day++) {
    world.count(back(day));
    await pass(1000);
    const now = values();
    for (const [name, value] of before) expect([name, now.get(name)]).toEqual([name, value]);
    expect(now.size).toBeGreaterThan(day === 2 ? before.size - 1 : before.size);
    // Neither an average nor a topic stands beside days that are missing.
    expect([replies(), topics()]).toEqual([coming, []]);
    expect(region('Your replies').getAttribute('aria-busy')).toBe('true');
    // The newest day stands at the right edge, so the shade gives way from the second day on.
    if (day) expect(shade()).toBeLessThan(covered);
    covered = shade();
    before = now;
  }
  expect(world.read).toHaveBeenCalledOnce();

  world.count(back(29));
  await pass(300);
  const shown = values();
  for (const [name, value] of before) expect([name, shown.get(name)]).toEqual([name, value]);
  expect(replies()).toEqual(finished(29));
  expect([topics().length, shade(), line()]).toEqual([1, 0, '']);
  expect(region('Your replies').getAttribute('aria-busy')).not.toBe('true');
  expect(world.read).toHaveBeenCalledTimes(2);

  // The older messages are counted behind the finished page.
  world.count(back(40));
  await pass(5000);
  expect(world.read).toHaveBeenCalledTimes(2);
  world.count(undefined);
  await pass(5000);
  expect(world.read).toHaveBeenCalledTimes(3);
  expect(values()).toEqual(shown);
  expect(said).toEqual([WAITING, 'Your analytics are ready']);
  stop();
});

it('says that it counts also when that is soon over', async () => {
  const world = service(daysBack(5));
  world.send();
  const { said, stop } = announcements();
  await open(world);
  await pass(1500);
  world.count(undefined);
  await pass(5000);
  expect(replies()).toEqual(finished(4));
  expect(marks().size).toBe(4);
  expect([line(), said]).toEqual(['', [WAITING, 'Your analytics are ready']]);
  stop();
});

it('shows the counted days of other dates at once and their averages only when all of them are counted', async () => {
  const world = service(daysBack(80));
  world.send();
  await open(world);
  world.count(back(2));
  await pass(1000);
  // No message is from that day, and it is counted: the zero line covers it, the shade ends there.
  expect(marks().size).toBe(2);
  expect(shade()).toBeCloseTo((27 / 29) * 548, 5);
  world.count(back(35));
  await pass(1000);
  const month = values();
  expect(replies()).toEqual(finished(29));

  await choose('Last 90 days');
  expect(range()).toBe('Last 90 days');
  expect(extent()[0]).toBe(formatDateLabel(back(79), 'UTC'));
  expect(marks().size).toBe(35);
  expect([replies(), topics(), line()]).toEqual([coming, [], WAITING]);

  await choose('Last 30 days');
  expect(values()).toEqual(month);
  expect(line()).toBe('');

  await choose('Last 90 days');
  world.count(undefined);
  await pass(1000);
  expect(replies()).toEqual(finished(79));
});

it('opens on all messages when the last 30 days have none, and decides that once', async () => {
  vi.stubEnv('TZ', 'America/Los_Angeles');
  expect(new Intl.DateTimeFormat().resolvedOptions().timeZone).toBe('America/Los_Angeles');
  const world = service([back(40), back(50)]);
  world.send();
  await open(world);
  expect(world.read.mock.calls.map(([{ range }]) => range)).toEqual([{ days: 30 }, { startDate: '', endDate: '' }]);
  expect([range(), line(), tone()]).toEqual(['All time', WAITING, '']);
  // Chosen dates stay, also when nothing is counted yet and they have no messages. Nothing on the page waits for the count then.
  await choose('Last 30 days');
  const panels = () => ['Message tone over time', 'Your replies', 'Topics'].map((name) => region(name).outerHTML);
  const empty = panels();
  expect([range(), line(), tone(), replies()]).toEqual(['Last 30 days', '', 'No results for these dates.', ['—', '—', '—']]);
  expect(within(region('Topics')).getByText('No topics found for these dates.')).toBeTruthy();
  for (const panel of empty) expect(panel).not.toMatch(/aria-busy="true"|data-placeholder/);
  await choose('All time');
  world.count(back(40));
  await pass(1000);
  const newest = formatDateLabel(back(40), 'UTC');
  expect(newest).toContain('21');
  expect(extent()).toEqual([formatDateLabel(back(50), 'UTC'), newest]);
  // The average waits for every day, so it doesn't change with each one that is counted.
  expect(tone()).toBe('');
  expect([...marks().keys()]).toEqual([expect.stringContaining(newest)]);
  fireEvent.click(screen.getByRole('button', { name: 'Table' }));
  expect(within(screen.getByRole('table', { name: 'Message tone over time data' })).getAllByRole('cell')[0].textContent).toBe(newest);
  fireEvent.click(screen.getByRole('button', { name: 'Chart' }));

  await choose('Last 30 days');
  expect([line(), tone()]).toEqual(['', 'No results for these dates.']);
  world.count(undefined);
  await choose('Last 90 days');
  await choose('Last 30 days');
  expect(panels()).toEqual(empty);
  await choose('All time');
  // A new message changes the values and not the dates.
  world.message(TODAY);
  await pass(1000);
  expect([range(), replies()[2]]).toEqual(['All time', '3']);
});

it('says once that there are no messages at all', async () => {
  const world = service([]);
  world.count(undefined);
  const { said, stop } = announcements();
  await open(world);
  await pass(5000);
  expect([range(), line(), tone(), topics()]).toEqual(['All time', '', 'No results yet.', []]);
  expect(screen.getByText('No topics found for these dates.')).toBeTruthy();
  expect(said).toEqual(['No results yet.']);
  stop();
});

it('says that the disk is full during the first count and beside complete results', async () => {
  const world = service(daysBack(40));
  world.send();
  const { said, stop } = announcements();
  await open(world);
  world.count(back(10));
  await pass(2000);
  const before = values();
  world.disk(true);
  await pass(5000);
  expect(pageStatus()).toEqual({ label: FULL, sentence: 'Messages can’t be counted until there’s more space.', icon: 'dot' });
  expect([values(), replies()]).toEqual([before, coming]);
  await choose('Last 90 days');
  expect(line()).toBe(FULL);
  await choose('Last 30 days');

  world.disk(false);
  await pass(300);
  expect(line()).toBe(WAITING);
  world.count(back(29));
  await pass(1000);
  const finished = values();
  world.disk(true);
  await pass(5000);
  expect([line(), values()]).toEqual([FULL, finished]);
  world.count(undefined);
  await pass(5000);
  expect([line(), values()]).toEqual([FULL, finished]);
  expect(said.filter((text) => text === FULL)).toHaveLength(2);
  stop();
});

it('takes no day from before a removal and shows nothing old beside a new count', async () => {
  const ready = startup();
  const world = service(daysBack(40));
  world.send();
  await open(world);
  world.count(back(20));
  await pass(1000);
  expect(marks().size).toBe(20);

  // The frame of the removal says nothing yet about the count, and neither does the next connection.
  ready(1);
  world.start(1, 1);
  act(() => { world.source.setConnection('disconnected'); world.source.setConnection('connected'); });
  await act(() => store.getState().actions.refresh());
  await pass(1000);
  expect([marks().size, replies()]).toEqual([0, coming]);
  world.count(back(1));
  await pass(1000);
  expect([...marks().keys()]).toEqual([expect.stringContaining(formatDateLabel(back(1), 'UTC'))]);
  world.count(undefined);
  await pass(1000);
  expect(replies()[2]).toBe('28');

  ready(2);
  world.start(2, 2);
  world.send();
  await pass(3000);
  expect([marks().size, replies(), line()]).toEqual([0, coming, WAITING]);
});

it.each([['days', 20], ['a whole period', 29]])('takes %s counted before a removal back only from a count that reflects it', async (_, counted) => {
  const ready = startup();
  const world = service(daysBack(80));
  world.count(back(counted));
  await open(world);
  const shown = values();
  expect(marks().size).toBe(counted);
  world.read.mockRejectedValueOnce(new AnalyticsClientError({ status: 503, code: 'analytics_projection_building', message: 'Building', availability: 'building',
    days: [back(29), TODAY] }));
  ready(1);
  await pass(1000);
  const reads = world.read.mock.calls.length;
  for (let index = 0; index < 3; index++) {
    world.repeat();
    await pass(20_000);
    expect([marks().size, replies(), world.read.mock.calls.length]).toEqual([0, coming, reads]);
  }
  // It is known by its number. The days and the marker are the same.
  world.remove();
  await pass(1000);
  expect(values()).toEqual(shown);
});

it('asks again when the connection says so, one read at a time, and never by itself', async () => {
  const world = service(daysBack(80));
  world.send();
  await open(world);
  await pass(120_000);
  expect(world.read).toHaveBeenCalledOnce();
  // 100 messages in the minute in which the last 30 days get complete.
  world.count(back(29));
  await pass(10);
  expect(world.read).toHaveBeenCalledTimes(2);
  let finish = () => {};
  const answer = world.read.getMockImplementation()!;
  world.read.mockImplementationOnce(async (options) => { await new Promise<void>((resolve) => { finish = resolve; }); return answer(options); });
  world.message(TODAY);
  await pass(10);
  for (let index = 0; index < 99; index++) world.message(TODAY);
  await pass(1000);
  expect(world.read).toHaveBeenCalledTimes(3);
  finish();
  await pass(10);
  expect(world.read).toHaveBeenCalledTimes(4);
  await pass(120_000);
  expect(world.read).toHaveBeenCalledTimes(4);
});

it('asks once while the program can’t say yet what is counted', async () => {
  const world = service(daysBack(40));
  world.know(false);
  await open(world);
  await pass(1500);
  expect(line()).toBe('');
  await pass(120_000);
  expect(world.read).toHaveBeenCalledOnce();
  expect(line()).toBe(WAITING);
  world.know(true);
  await pass(120_000);
  expect(world.read).toHaveBeenCalledTimes(2);
  world.count(undefined);
  await pass(1000);
  expect(replies()).toEqual(finished(29));
});

it('reads dates that the turn of the day makes complete', async () => {
  vi.setSystemTime(`${TODAY}T23:59:30Z`);
  const world = service(daysBack(40));
  world.count(back(28));
  await open(world);
  await pass(20_000);
  expect([replies(), world.read.mock.calls.length]).toEqual([coming, 1]);
  await pass(20_000);
  // The count stands still, and its next word is the same as the last one.
  world.send();
  await pass(1000);
  expect(replies()).toEqual(finished(28));
});

it('leaves the header alone while 100 messages a minute arrive and each read takes 3 seconds', async () => {
  const world = service(daysBack(40));
  world.count(undefined);
  await open(world);
  const answer = world.read.getMockImplementation()!;
  world.read.mockImplementation(async (options) => { await new Promise((resolve) => { setTimeout(resolve, 3000); }); return answer(options); });
  const { said, stop } = announcements();
  for (let index = 0; index < 25; index++) { world.message(TODAY); await pass(600); }
  expect(world.read.mock.calls.length).toBeGreaterThan(4);
  expect([line(), said]).toEqual(['', []]);
  stop();
});

it('marks a failed renewal, and takes it back with the next answer', async () => {
  const world = service(daysBack(40));
  world.count(undefined);
  await open(world);
  const shown = values();
  const answer = world.read.getMockImplementation()!;
  world.read.mockRejectedValue(new AnalyticsClientError({ status: 500, code: 'failed', message: 'Failure' }));
  world.message(TODAY);
  await pass(2500);
  await pass(2000);
  const failing = { label: '', sentence: '', icon: undefined };
  expect(screen.getByRole('button', { name: /Analytics couldn’t update/ })).toBeTruthy();
  expect([pageStatus(), values()]).toEqual([failing, shown]);
  // It is true: the page asks again. And it stays while that goes on.
  const reads = world.read.mock.calls.length;
  await pass(60_000);
  expect(world.read.mock.calls.length).toBeGreaterThan(reads);
  expect(pageStatus()).toEqual(failing);
  world.read.mockImplementation(answer);
  await pass(31_000);
  expect([line(), replies()]).toEqual(['', finished(30)]);
});

it('keeps no results of the earlier dates when the chosen ones can’t be read', async () => {
  const world = service(daysBack(80));
  world.count(undefined);
  await open(world);
  world.read.mockRejectedValue(new AnalyticsClientError({ status: 500, code: 'failed', message: 'Failure' }));
  await choose('Last 90 days');
  expect([marks().size, replies(), topics()]).toEqual([0, coming, []]);
  await pass(13_000);
  expect(pageStatus().label).toBe('');
  expect(screen.getAllByRole('button', { name: /couldn’t load/ })).toHaveLength(1);
  expect(replies()).toEqual(coming);
});

it('doesn’t promise another try when there is none', async () => {
  const world = service(daysBack(40));
  world.count(undefined);
  await open(world);
  world.read.mockRejectedValue(new AnalyticsClientError({ status: 422, code: 'range', message: 'Choose a valid date range.' }));
  world.message(TODAY);
  await pass(1000);
  expect(pageStatus().label).toBe('');
  expect(screen.getByRole('button', { name: /Analytics couldn’t update/ })).toBeTruthy();
  expect(screen.queryByText('Choose a valid date range.')).toBeNull();
  const reads = world.read.mock.calls.length;
  await pass(120_000);
  expect(world.read).toHaveBeenCalledTimes(reads);
});

it('keeps the numbers when a refresh can’t be read, and asks again automatically', async () => {
  const world = service(daysBack(40));
  const answer = world.read.getMockImplementation()!;
  world.count(undefined);
  await open(world);
  const shown = range();
  world.read.mockRejectedValue(new AnalyticsContractError());
  world.message(TODAY);
  await pass(4000);
  expect(pageStatus().label).toBe('');
  expect(screen.getByRole('button', { name: /Analytics couldn’t update/ })).toBeTruthy();
  expect(range()).toBe(shown);
  const reads = world.read.mock.calls.length;
  await pass(60_000);
  expect(world.read.mock.calls.length).toBeGreaterThan(reads);
  world.read.mockImplementation(answer);
  await pass(30_000);
  expect(screen.queryByRole('button', { name: /Analytics couldn’t update/ })).toBeNull();
});

it('offers no other try for dates that are refused', async () => {
  const world = service(daysBack(40));
  world.read.mockRejectedValue(new AnalyticsClientError({ status: 422, code: 'range', message: 'Choose a valid date range.' }));
  await open(world);
  expect(screen.getByRole('button', { name: /Analytics couldn’t load/ })).toBeTruthy();
  expect(screen.queryByText('Choose a valid date range.')).toBeNull();
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  const reads = world.read.mock.calls.length;
  await pass(60_000);
  expect(world.read).toHaveBeenCalledTimes(reads);
});

it.each([
  ['a refusal', 403, 'Analytics aren’t available for this account.'],
  ['a service that can’t answer', 503, null],
])('offers no button for %s', async (_, status, words) => {
  const world = service(daysBack(40));
  world.read.mockImplementation(() => fetchAnalyticsUpdate({ fetcher: async () => new Response(null, { status }) }));
  await open(world);
  await pass(13_000);
  if (words) expect(screen.getByText(words).closest('[role="alert"]')).toBeNull();
  else expect(screen.getAllByRole('button', { name: /couldn’t load/ })).toHaveLength(1);
});

it('repeats the read when an answer couldn’t be read', async () => {
  const world = service(daysBack(40));
  const answer = world.read.getMockImplementation()!;
  world.read.mockRejectedValue(new AnalyticsContractError());
  await open(world);
  await pass(3100);
  expect(screen.getAllByRole('button', { name: /couldn’t load/ })).toHaveLength(1);
  const reads = world.read.mock.calls.length;
  await pass(60_000);
  expect(world.read.mock.calls.length).toBeGreaterThan(reads);
  world.read.mockImplementation(answer);
  await pass(30_000);
  expect(screen.queryByRole('alert')).toBeNull();
  expect(world.read.mock.calls.length).toBeGreaterThan(reads);
});

it('decides the opening dates again for another account', async () => {
  const world = service([back(40)]);
  world.count(undefined);
  await open(world);
  expect(range()).toBe('All time');
  act(() => {
    world.source.setConnection('disconnected');
    world.source.bindAccount('creator-2');
    world.source.setConnection('connected');
  });
  world.message(TODAY);
  await pass(2000);
  expect(range()).toBe('Last 30 days');
});
