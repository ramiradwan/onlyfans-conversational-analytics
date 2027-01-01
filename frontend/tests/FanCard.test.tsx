import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { createHash } from 'node:crypto';
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { ConversationSubjectsPage, FanSubject } from '../src/analytics/conversationSubjects';
import type { FindingsPublication } from '../src/analytics/findingsPublication';
import { expectedAccountRef, type ReportEvidence } from '../src/analytics/questionContract';
import { ConversationSubjectsPane } from '../src/components/inbox/ConversationSubjectsPane';
import { inOrder, keepPlaces, subjectTitle, todayLabel, wantedWords, withoutMessages } from '../src/components/inbox/fanSubjects';
import type { SavedWords } from '../src/components/inbox/useSavedWords';
import { analyticsStoreActions } from '../src/store/analyticsStore';
import { bridgeTransportStore } from '../src/store/transportStore';
import { findingsBaselineFixture, findingsSource } from '../src/story-only/findingsFixtures';
import { theme } from '../src/theme';
import { PageHeader, pageStatus } from './pageHeader';
import { pass } from './renewal';

const ACCOUNT = 'creator-account';
const { requested_window: _, ...baseline } = findingsBaselineFixture;
const publication = { ...baseline, account_ref: await expectedAccountRef(ACCOUNT) } as FindingsPublication;
const at = (day: string, hour = 9) => `2026-${day}T${String(hour).padStart(2, '0')}:00:00Z`;
const NOW = at('06-30', 12);
const FAN = 'Riley Morgan';

const texts = new Map<string, { text: string; direction: 'inbound' | 'outbound' }>();
function saved(text: string, sent_at: string, phrase?: string): ReportEvidence {
  const message_ref = 'm1:' + createHash('sha256').update(text + sent_at).digest('hex');
  texts.set(message_ref, { text, direction: phrase === undefined ? 'outbound' : 'inbound' });
  return { account_ref: publication.account_ref, conversation_ref: 'c1:' + 'a'.repeat(64), message_ref,
    source_revision: publication.source_revision, source_version_digest: 'sha256:' + 'c'.repeat(64), sent_at,
    span: phrase === undefined ? null : { start: text.indexOf(phrase), end: text.indexOf(phrase) + phrase.length },
    report_publication: publication.publication_id } as ReportEvidence;
}

type Mention = FanSubject['mentions'][number];
/** A message about a subject, with what the creator wrote after it. */
const mention = (label: string, sent_at: string, after?: string | null, text = `What about ${label}?`, afterAt = sent_at.replace(':00:00', ':30:00')): Mention => ({ literal_key: label, sent_at,
  reference: saved(text, sent_at, label), next: after
    ? { state: 'found', reference: saved(after, afterAt) }
    : { state: after === null ? 'not_within' : 'none_yet', reference: null } } as Mention);

function subject(subject_id: number, label: string, times: number, mentions: Mention[], more: Partial<FanSubject> = {}): FanSubject {
  return { subject_id, label, occurrences: times, messages: Math.max(mentions.length, Math.min(times, 9)), earlier: null, mentions,
    last_seen: mentions[0].sent_at, first_seen: mentions.at(-1)!.sent_at, ...more } as FanSubject;
}

const ALL = { complete: true, unread: 0, messages: null, paused: false };

function answer(items: FanSubject[], more: Partial<ConversationSubjectsPage> = {}) {
  return { schema_version: 'analytics-conversation-subjects.v1', conversations: ['alice'], publication, normalization_sha256: 'sha256:' + 'a'.repeat(64),
    availability: 'available', unavailable_reason: null, expires_at: null, effective_window: { scope: 'effective', start: at('01-10'), end: NOW },
    reading: ALL,
    row_page: { items, next_cursor: null, has_more: false }, ...more } as ConversationSubjectsPage;
}

/** The subjects on pages of two. */
const paged = (items: FanSubject[], reading = ALL) => (params: URLSearchParams) => {
  const from = Number(params.get('row_cursor') ?? 0), to = from + 2, has_more = to < items.length;
  return Response.json(answer([], { reading: from ? null : reading,
    row_page: { items: items.slice(from, to), next_cursor: has_more ? String(to) : null, has_more } }));
};

const SIX = [
  subject(1, 'full set', 4, [mention('full set', at('06-30')), mention('full set', at('06-12'), 'Almost! I’ll post it on Sunday.')]),
  subject(2, 'garden', 2, [mention('garden', at('06-28'))]),
  subject(3, 'morning posts', 9, [mention('morning posts', at('06-20')), mention('morning posts', at('03-02'))]),
  subject(4, 'red dress', 3, [mention('red dress', at('06-11')), mention('red dress', at('04-02'))]),
  subject(5, 'beach', 2, [mention('beach', at('05-14')), mention('beach', at('04-02'))]),
  subject(6, 'birthday', 1, [mention('birthday', at('02-03'))]),
];

type Answer = Response | Promise<Response>;
const reads = vi.fn<(params: URLSearchParams) => Answer>();
const words = vi.fn<(reference: ReportEvidence) => Answer>();
const showInChat = vi.fn<(words: SavedWords) => void>();
const evidence = (reference: ReportEvidence) => Response.json({
  ...findingsSource(reference, { ...texts.get(reference.message_ref)!, browser_span: reference.span }), checked_at: NOW,
  location: { conversation_id: 'alice', message_id: reference.message_ref } });
type Served = ConversationSubjectsPage | ((params: URLSearchParams) => Answer);
const publish = (report: Served) => reads.mockImplementation(typeof report === 'function' ? report : () => Response.json(report));

function Card({ id, fan = FAN, readiness = 'available' }: { id: string; fan?: string; readiness?: 'pending' | 'unavailable' | 'available' }) {
  const [opened, setOpened] = useState<string | null>(null);
  return <ThemeProvider theme={theme}><PageHeader /><ConversationSubjectsPane account={ACCOUNT} conversationId="alice" fan={fan} readiness={readiness}
    baseline={readiness === 'available' ? { ...publication, publication_id: id } : null} close={null} opened={opened} onOpen={setOpened} onShowInChat={showInChat} /></ThemeProvider>;
}

const card = () => screen.getByRole('region', { name: 'What you’ve talked about' });
const area = () => card().querySelector<HTMLElement>('[data-reading-viewport]')!;
/** The text that is drawn. Parts that are only read out are left away. */
const drawn = (item: Node): string => item instanceof Element && getComputedStyle(item).width === '1px' ? ''
  : item instanceof Element ? [...item.childNodes].map(drawn).join('') : item.textContent!;
const rows = () => [...card().querySelectorAll<HTMLElement>('[data-subject]')];
const row = (label: RegExp) => rows().find(item => label.test(item.textContent!))!;
const order = () => rows().map(item => SIX.find(({ label }) => item.textContent!.toLowerCase().includes(label))?.subject_id);
const messages = () => [...card().querySelectorAll<HTMLElement>('[data-mention]')];
const shapes = () => card().querySelectorAll('[data-placeholder="bar"], [data-placeholder="message"]:not([data-placeholder="bar"] ~ *)');
const openSubject = async (label: RegExp) => { fireEvent.click(within(row(label)).getByRole('button')); await pass(0); };
const press = async (name: string | RegExp) => { fireEvent.click(screen.getByRole('button', { name })); await pass(0); };
/** The answer for a removed message. Without the limit, a card that asks for it forever never lets the test end. */
const gone = () => {
  if (words.mock.calls.length > 99) throw new Error('The card asks for a removed message again and again.');
  return Response.json({}, { status: 404 });
};
const tabTo = (target: HTMLElement) => act(() => {
  fireEvent.keyDown(document.body, { key: 'Tab' });
  target.focus();
});

function show(report?: Served) {
  if (report) publish(report);
  let revision = 0;
  const view = render(<Card id={String(revision)} />);
  return async (next?: Served) => {
    if (next) {
      publish(next);
      view.rerender(<Card id={String(++revision)} />);
    }
    await pass(0);
  };
}

beforeEach(() => {
  vi.useFakeTimers({ now: new Date(NOW) });
  reads.mockReset();
  words.mockReset().mockImplementation(evidence);
  showInChat.mockReset();
  vi.spyOn(analyticsStoreActions, 'refreshFindings').mockResolvedValue(undefined);
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => init?.method === 'POST'
    ? words(JSON.parse(String(init.body)).reference) : reads(new URL(url, document.baseURI).searchParams));
  document.head.insertAdjacentHTML('beforeend', '<meta name="csrf-token" content="test">');
});

afterEach(() => {
  cleanup();
  document.querySelector('meta[name="csrf-token"]')?.remove();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('the list', () => {
  it('has one order, a leading tile with the last words of both sides, three tiles and rows', async () => {
    await show(answer(SIX))();
    expect(order()).toEqual([1, 2, 3, 4, 5, 6]);
    expect(rows().map(drawn)).toEqual([
      'Came up again todayFull setRaised 4 times12 JunWhat about full set?You wrote nextAlmost! I’ll post it on Sunday.',
      '28 JunGarden×2', '20 JunMorning posts×9', '11 JunRed dress×3', 'Beach14 May×2', 'Birthday3 Feb×1',
    ]);
    // Only the words that are on the screen are read, and nothing is read again without a reason.
    await pass(600_000);
    expect(words).toHaveBeenCalledTimes(2);
    expect(reads).toHaveBeenCalledOnce();
  });

  it.each([
    ['today with an earlier day', [at('06-30'), at('06-30', 8), at('06-12')], 'Came up again today', '12 Jun', at('06-12')],
    ['today and yesterday', [at('06-30'), at('06-29')], 'Came up again today', 'Yesterday', at('06-29')],
    ['only today', [at('06-30'), at('06-30', 8)], 'New today', '', at('06-30')],
    ['not today', [at('06-28'), at('06-12')], '28 Jun', '', at('06-28')],
    ['twice on the same earlier day', [at('06-30'), at('06-12', 18), at('06-12')], 'Came up again today', '12 Jun', at('06-12', 18)],
  ])('quotes both sides about a subject that came up %s, and writes a day only once', async (_case, days, label, day, quoted) => {
    await show(answer([subject(1, 'full set', 4, days.map(day => mention('full set', day, 'Almost!')))]))();
    expect(drawn(rows()[0])).toBe(`${label}Full setRaised 4 times${day}What about full set?You wrote nextAlmost!`);
    expect(words.mock.calls.map(([{ sent_at }]) => sent_at)).toEqual([quoted, quoted.replace(':00:00', ':30:00')]);
  });

  it('gives the message of the creator its day when that is another one', async () => {
    await show(answer([subject(1, 'full set', 2, [mention('full set', at('06-12'), 'Almost!', undefined, at('06-14'))])]))();
    expect(drawn(rows()[0])).toBe('12 JunFull setRaised 2 timesWhat about full set?You wrote next, 14 JunAlmost!');
  });

  const alone = '28 JunGardenRaised 2 timesWhat about garden?';
  it.each([
    ['nothing came next', undefined],
    ['the next one is too far away', null],
    ['the next one has no text', '<img src="photo.jpg">'],
  ])('shows only the message of the fan when %s', async (_case, after) => {
    await show(answer([subject(2, 'garden', 2, [mention('garden', at('06-28'), after)])]))();
    expect(drawn(rows()[0])).toBe(alone);
  });

  it('shows only the message of the fan when the next one can’t be read', async () => {
    const [found] = [mention('garden', at('06-28'), 'Soon!')];
    const update = show(answer([subject(2, 'garden', 2, [found])]));
    await update();
    expect(drawn(rows()[0])).toBe(alone + 'You wrote nextSoon!');
    await update(answer([subject(2, 'garden', 2, [{ ...found, next: { state: 'unreadable', reference: null } }])]));
    expect(drawn(rows()[0])).toBe(alone);
  });

  it('says how often a subject was raised, also when that was once', async () => {
    const update = show(answer([subject(1, 'full set', 1, [mention('full set', at('06-28'))]), subject(2, 'garden', 1, [mention('garden', at('06-20'))])]));
    await update();
    expect(rows().map(drawn)).toEqual(['28 JunFull setRaised onceWhat about full set?', '20 JunGarden×1']);
    await openSubject(/Full set/);
    expect(drawn(area())).toMatch(/^All subjectsFull setRaised once28 Jun/);
  });

  it('is read out as sentences', async () => {
    const many = [subject(7, 'live stream', 1_204, [mention('live stream', at('06-28'))]), ...SIX.slice(2)];
    const names = () => rows().map(item => within(item).getByRole('button'));
    const update = show(answer([SIX[0], ...many]));
    await update();
    const said = ['Came up again today, Full set, Raised 4 times, Riley Morgan, 12 Jun, What about full set? You wrote next, Almost! I’ll post it on Sunday.',
      '28 Jun, Live stream, raised 1,204 times', '20 Jun, Morning posts, raised 9 times', '11 Jun, Red dress, raised 3 times',
      'Beach, 14 May, raised 2 times', 'Birthday, 3 Feb, raised once'];
    // The test page leaves out the space after some of the commas.
    const read = (name: string) => (heard: string) => heard.replaceAll(/,(?! |\d{3})/g, ', ') === name;
    said.forEach((name, index) => expect(within(card()).getByRole('button', { name: read(name) })).toBe(names()[index]));
    expect(drawn(rows()[1])).toBe('28 JunLive stream×1,204');
    await update(answer([SIX[0], ...many], { reading: { ...ALL, complete: false, unread: 17, messages: 48 } }));
    said.forEach((name, index) => expect(within(card()).getByRole('button', { name: read(name.replace(/raised (?=once|\S+ times)/i, '$&at least ')) })).toBe(names()[index]));
  });

  it('appears together with the words of the first tile, and none of them comes later', async () => {
    const waiting = SIX.slice(1, 3).map(({ mentions: [{ reference }] }) => reference).concat(SIX[0].mentions[1].next.reference!)
      .map(({ message_ref }) => ({ message_ref, ...Promise.withResolvers<Response>() }));
    words.mockImplementation(reference => waiting.find(({ message_ref }) => message_ref === reference.message_ref)?.promise ?? evidence(reference));
    const [garden, posts, hers] = waiting;
    const update = show(answer(SIX.slice(2)));
    await update();
    await pass(5000);
    expect(words).toHaveBeenCalledOnce();
    expect(rows()).toEqual([]);
    expect(shapes()).toHaveLength(4);
    await act(async () => posts.resolve(evidence(SIX[2].mentions[0].reference)));
    expect(rows()[0].textContent).toContain('What about morning posts?');
    // A new first tile waits for its words too, also when the creator leaves the list before they come.
    fireEvent.pointerEnter(area());
    await update(answer(SIX.slice(1)));
    fireEvent.pointerLeave(area());
    await pass(5000);
    expect(order()).toEqual([3, 4, 5, 6]);
    await act(async () => garden.resolve(evidence(SIX[1].mentions[0].reference)));
    await pass(0);
    expect(rows()[0].textContent).toContain('What about garden?');
    // The words of the fan don’t come before those of the creator.
    await update(answer(SIX));
    await pass(5000);
    expect(words.mock.calls.at(-1)![0].message_ref).toBe(hers.message_ref);
    expect(order()).toEqual([2, 3, 4, 5, 6]);
    await act(async () => hers.resolve(evidence(SIX[0].mentions[1].next.reference!)));
    await pass(0);
    expect(rows()[0].textContent).toContain('Almost! I’ll post it on Sunday.');
  });

  it.each(['the next report', 'the way back from a subject'])('leaves out words that come late, so that nothing below them moves, until %s', async next => {
    words.mockImplementation(() => new Response(null, { status: 500 }));
    const update = show(answer(SIX.slice(1)));
    await update();
    const shown = card().textContent;
    expect(drawn(rows()[0])).toBe('28 JunGardenRaised 2 times');
    words.mockImplementation(evidence);
    await pass(10_000);
    expect(words.mock.settledResults.at(-1)!.value).toHaveProperty('ok', true);
    expect(card().textContent).toBe(shown);
    if (next === 'the next report') await update(answer(SIX.slice(1)));
    else {
      await openSubject(/Red dress/);
      await press('All subjects');
    }
    expect(drawn(rows()[0])).toBe('28 JunGardenRaised 2 timesWhat about garden?');
  });

  it('keeps the list when a later read fails, and goes on trying', async () => {
    const update = show(answer(SIX.slice(1)));
    await update();
    const shown = card().textContent;
    await update(() => new Response(null, { status: 500 }));
    await pass(20_000);
    expect(reads.mock.calls.length).toBeGreaterThan(2);
    expect(card().textContent?.replace('Subjects couldn’t update.', '')).toBe(shown);
    expect(screen.getByRole('button', { name: /Subjects couldn’t update/ })).toBeTruthy();
    publish(answer(SIX));
    await pass(30_000);
    expect(order()).toEqual([1, 2, 3, 4, 5, 6]);
    expect(pageStatus().label).toBe('');
  });

  it('keeps the list when a later answer can’t be read, and asks again in the card', async () => {
    const update = show(answer(SIX.slice(1)));
    await update();
    const shown = card().textContent;
    await update(() => new Response('{'));
    expect(card().textContent).toBe(shown);
    expect(pageStatus().label).toBe('');
    await pass(60_000);
    expect(reads.mock.calls.length).toBeGreaterThan(2);
    await openSubject(/Red dress/);
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    await press('All subjects');
    publish(answer(SIX));
    await pass(30_000);
    expect(order()).toEqual([1, 2, 3, 4, 5, 6]);
    expect(screen.queryByText('Couldn’t refresh subjects.')).toBeNull();
  });

  it('says that it keeps trying when there is no list to keep', async () => {
    await show(() => new Response(null, { status: 500 }))();
    await pass(2000);
    expect(screen.queryByRole('button', { name: /couldn’t load/ })).toBeNull();
    await pass(1000);
    expect(screen.getByRole('button', { name: 'Subjects couldn’t load. Show details' })).toBeTruthy();
    publish(answer(SIX));
    await pass(30_000);
    expect(order()).toHaveLength(6);
  });

  it('reads again after a refusal only with the next report or connection', async () => {
    const connect = () => act(async () => bridgeTransportStore.acceptSession({ creator_account_id: ACCOUNT, connection_id: 'sample',
      bridge_session_id: 'session', negotiated_protocol_version: '2', server_version: 'example' }));
    bridgeTransportStore.bindAccount(ACCOUNT);
    await connect();
    try {
      const update = show(() => new Response(null, { status: 404 }));
      await update();
      await pass(600_000);
      expect(reads).toHaveBeenCalledOnce();
      expect(card().textContent).toBe('What you’ve talked aboutSubjects aren’t available for this account.');
      await update(answer(SIX));
      expect(order()).toHaveLength(6);
      await update(() => new Response(null, { status: 404 }));
      expect(order()).toHaveLength(0);
      act(() => bridgeTransportStore.markDisconnected());
      publish(answer(SIX));
      await connect();
      await pass(0);
      expect(order()).toHaveLength(6);
      expect(reads).toHaveBeenCalledTimes(4);
    } finally { bridgeTransportStore.reset(); }
  });

  it.each([
    ['a request that is refused', () => new Response(null, { status: 422 }), ''],
    ['an answer that can’t be read', () => new Response('{'), true],
  ])('follows the recovery for %s', async (_case, failed, offered) => {
    await show(failed)();
    await pass(3100);
    if (!offered) {
      expect(card().textContent).toBe('What you’ve talked aboutSubjects couldn’t load.');
      expect(reads).toHaveBeenCalledOnce();
      return;
    }
    expect(screen.getByRole('button', { name: /Subjects couldn’t load/ })).toBeTruthy();
    publish(answer(SIX));
    await pass(4000);
    expect(order()).toHaveLength(6);
  });

  it('ends when the words of a message are refused', async () => {
    words.mockImplementation(() => new Response(null, { status: 403 }));
    await show(answer(SIX))();
    await pass(600_000);
    expect(reads).toHaveBeenCalledOnce();
    expect(words).toHaveBeenCalledOnce();
    expect(card().textContent).toBe('What you’ve talked aboutSubjects aren’t available for this account.');
  });

  it('says that more subjects can’t be read, and shows them once they come', async () => {
    await show(paged(SIX))();
    publish(() => new Response(null, { status: 503 }));
    await press('Show more');
    await pass(2000);
    expect(screen.getByRole('button', { name: 'Loading…' })).toBeTruthy();
    await pass(1000);
    expect(screen.getByRole('button', { name: 'More subjects couldn’t load. Show details' })).toBeTruthy();
    expect(within(card()).queryByRole('button', { name: /Loading|Show more|Try again/ })).toBeNull();
    expect(pageStatus().label).toBe('');
    expect(order()).toEqual([1, 2]);
    publish(paged(SIX));
    await pass(30_000);
    expect(order()).toEqual([1, 2, 3, 4]);
    expect(screen.queryByText(/couldn’t load/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Show more' })).toBeTruthy();
  });

  it('asks for more subjects again automatically after an answer that can’t be read', async () => {
    await show(paged(SIX))();
    publish(() => new Response('{'));
    await press('Show more');
    await pass(3100);
    expect(screen.getByRole('button', { name: 'More subjects couldn’t load. Show details' })).toBeTruthy();
    const { length } = reads.mock.calls;
    await pass(60_000);
    expect(reads.mock.calls.length).toBeGreaterThan(length);
    publish(paged(SIX));
    await pass(30_000);
    expect(order()).toEqual([1, 2, 3, 4]);
  });

  it.each([409, 422])('starts at the first page again when the place in the list is refused (%i)', async status => {
    await show(paged(SIX))();
    const pages = paged(SIX);
    reads.mockImplementationOnce(() => new Response(null, { status })).mockImplementation(pages);
    await press('Show more');
    await pass(2000);
    expect(order()).toEqual([1, 2, 3, 4]);
    expect(reads.mock.calls.map(([params]) => params.get('row_cursor'))).toEqual([null, '2', null, '2']);
  });

  it('names the failed update when the first subject message stays visible', async () => {
    await show(answer(SIX))();
    words.mockImplementation(() => new Response(null, { status: 500 }));
    await openSubject(/Full set/);
    await pass(12_000);
    expect(messages()).toHaveLength(1);
    expect(screen.getByRole('button', { name: 'Messages couldn’t update. Show details' })).toBeTruthy();
  });

  it('says what follows when the messages of an opened subject can’t be read', async () => {
    await show(answer(SIX))();
    words.mockImplementation(() => new Response(null, { status: 500 }));
    await openSubject(/Red dress/);
    await pass(11_000);
    expect(shapes().length).toBeGreaterThan(0);
    await pass(1000);
    expect(screen.getByRole('button', { name: 'Messages couldn’t load. Show details' })).toBeTruthy();
    words.mockImplementation(() => new Response('{'));
    await pass(30_000);
    expect(screen.getByRole('button', { name: 'Messages couldn’t load. Show details' })).toBeTruthy();
    const { length } = words.mock.calls;
    await pass(60_000);
    expect(words.mock.calls.length).toBeGreaterThan(length);
    words.mockImplementation(evidence);
    await pass(30_000);
    expect(messages()).toHaveLength(2);
    expect(screen.queryByText(/couldn’t load/)).toBeNull();
  });

  it('keeps the first tile as it is after midnight until the next report', async () => {
    publish(answer(SIX));
    const view = render(<Card id="0" />);
    await pass(0);
    const { textContent } = rows()[0];
    vi.setSystemTime(at('07-01', 12));
    view.rerender(<Card id="0" />);
    await pass(0);
    expect(rows()[0].textContent).toBe(textContent);
    await openSubject(/Garden/);
    await press('All subjects');
    expect(rows()[0].textContent).toBe(textContent);
    view.rerender(<Card id="1" />);
    await pass(0);
    expect(drawn(rows()[0])).toBe('YesterdayFull setRaised 4 timesWhat about full set?');
  });

  const none = { availability: 'unavailable', unavailable_reason: 'assessment_incomplete', normalization_sha256: null,
    effective_window: { scope: 'effective', start: null, end: null } } as const;

  it('never counts all messages as checked for an incomplete assessment', async () => {
    const update = show(answer([], { ...none, reading: { ...ALL, complete: false, unread: 2, messages: 48 } }));
    await update();
    expect(drawn(card())).toContain('46 of 48 messages checked');
    for (const messages of [null, 48]) {
      await update(answer([], { ...none, reading: { ...ALL, messages } }));
      expect(drawn(card())).toContain('Some of this fan’s messages haven’t been checked.');
      expect(drawn(card())).not.toContain('messages checked');
      expect(screen.queryByRole('progressbar')).toBeNull();
    }
  });

  it('uses the waiting title for subjects that have not been prepared', async () => {
    const update = show(answer([], { ...none, unavailable_reason: 'not_prepared' }));
    await update();
    expect(card().textContent).toBe('What you’ve talked aboutSubjects aren’t ready yet.');
  });

  it('says that nothing was raised only after all messages of the fan have been checked', async () => {
    const update = show(answer([], { ...none, reading: { ...ALL, complete: false, unread: 44, messages: 48 } }));
    await update();
    expect(shapes()).toHaveLength(4);
    expect(card().textContent).toBe('What you’ve talked about4 of 48 messages checked');
    await update(answer([]));
    expect(shapes()).toHaveLength(0);
    expect(card().textContent).toBe('What you’ve talked aboutNothing raised yetSubjects show up here as this fan raises them.');
  });

  it('waits for nothing while the reading is paused', async () => {
    const reading = { ...ALL, complete: false, unread: 44, messages: 48 };
    const update = show(answer([], { ...none, reading: { ...reading, paused: true } }));
    await update();
    expect(shapes()).toHaveLength(0);
    expect(card().textContent).toBe('What you’ve talked aboutReading was pausedTo continue, go to Settings.4 of 48 messages checked');
    expect(screen.queryByRole('progressbar')).toBeNull();
    await update(answer([], { ...none, reading }));
    expect(shapes()).toHaveLength(4);
  });
});

describe('opening', () => {
  it('shows nothing for 300 ms, then the shapes, and words only in a long gap', async () => {
    reads.mockReturnValue(new Promise(() => {}));
    await show()();
    expect(shapes()).toHaveLength(4);
    expect(card().textContent).toBe('What you’ve talked about');
    await pass(2000);
    expect(card().textContent).toContain('Finding subjects…');
  });

  it('distinguishes a terminal connection failure from subjects that can still arrive', async () => {
    const view = render(<Card id="0" readiness="unavailable" />);
    try {
      act(() => bridgeTransportStore.setProtocolError({
        code: 'validation_failed', fatal: true, retryable: false, detail: '', related_message_id: null,
      }));
      expect(card().textContent).toBe('What you’ve talked aboutSubjects couldn’t load.');
      expect(reads).not.toHaveBeenCalled();
    } finally {
      view.unmount();
      bridgeTransportStore.reset();
    }
  });

  it('waits while it is unknown whether the account has results, and says when it has none yet', async () => {
    publish(answer(SIX));
    const view = render(<Card id="0" readiness="pending" />);
    await pass(5000);
    expect(shapes()).toHaveLength(4);
    expect(card().textContent).toContain('Finding subjects…');
    view.rerender(<Card id="0" readiness="unavailable" />);
    await pass(5000);
    expect(shapes()).toHaveLength(0);
    expect(card().textContent).toBe('What you’ve talked aboutSubjects aren’t ready yet.');
    expect(reads).not.toHaveBeenCalled();
    view.rerender(<Card id="0" />);
    await pass(0);
    expect(order()).toHaveLength(6);
  });
});

describe('the order', () => {
  const POTTERY = subject(7, 'pottery class', 1, [mention('pottery class', at('06-30', 11))]);
  const names = () => rows().map(item => /Pottery class|Full set|Garden|Morning posts/.exec(item.textContent!)![0]);

  it('starts with a subject to go back to when newer ones only came up today', async () => {
    await show(answer([POTTERY, ...SIX.slice(0, 3)]))();
    expect(names()).toEqual(['Full set', 'Pottery class', 'Garden', 'Morning posts']);
    expect(drawn(rows()[0])).toMatch(/^Came up again todayFull setRaised 4 times12 Jun/);
    expect(drawn(rows()[1])).toBe('TodayPottery class×1');
  });

  it('starts with the newest subject when none of today came up before', async () => {
    await show(answer([POTTERY, ...SIX.slice(1, 3)]))();
    expect(names()).toEqual(['Pottery class', 'Garden', 'Morning posts']);
    expect(drawn(rows()[0])).toBe('New todayPottery classRaised onceWhat about pottery class?');
  });

  it('leaves the shown subjects in place until the creator leaves the list', async () => {
    const update = show(answer([POTTERY, ...SIX.slice(1, 3)]));
    await update();
    fireEvent.pointerEnter(area());
    await update(answer([POTTERY, ...SIX.slice(0, 3)]));
    expect(names()).toEqual(['Pottery class', 'Garden', 'Morning posts']);
    fireEvent.pointerLeave(area());
    expect(names()).toEqual(['Full set', 'Pottery class', 'Garden', 'Morning posts']);
    expect(rows()[0].textContent).toContain('Almost! I’ll post it on Sunday.');
  });

  const [garden] = SIX[1].mentions;
  const added = mention('garden', at('06-30', 10));
  const wrote = { ...garden, next: { state: 'found', reference: saved('It’s lovely!', at('06-29')) } } as Mention;
  const list = (...mentions: Mention[]) => answer([subject(2, 'garden', 1 + mentions.length, mentions), ...SIX.slice(2)]);
  const quiet = (times: number) => `28 JunGardenRaised ${times} timesWhat about garden?`;
  const grown = 'Came up again todayGardenRaised 3 times28 JunWhat about garden?You wrote next, yesterdayIt’s lovely!';

  it.each(['pointer', 'keyboard focus'])('lets the first tile grow only when the %s has left the list', async inside => {
    const update = show(list(garden));
    await update();
    if (inside === 'pointer') fireEvent.pointerEnter(area());
    else tabTo(within(rows()[2]).getByRole('button'));
    await update(list(wrote));
    expect(drawn(rows()[0])).toBe(quiet(2));
    await update(list(added, wrote));
    expect(drawn(rows()[0])).toBe(quiet(3));
    if (inside === 'pointer') fireEvent.pointerLeave(area());
    else act(() => (document.activeElement as HTMLElement).blur());
    expect(drawn(rows()[0])).toBe(grown);
  });

  it('opens the first tile with the messages that it does not show yet', async () => {
    const update = show(list(garden));
    await update();
    fireEvent.pointerEnter(area());
    await update(list(added, wrote));
    expect(drawn(rows()[0])).toBe(quiet(3));
    await openSubject(/Garden/);
    expect(messages().map(item => item.textContent)).toEqual(['TodayWhat about garden?', '28 JunWhat about garden?You wrote next, YesterdayIt’s lovely!']);
  });

  it.each([
    ['the fan', list(added), /^New todayGardenRaised 2 timesWhat about garden[?]$/],
    ['the creator', list(added, garden), /^Came up again todayGardenRaised 3 times28 JunWhat about garden[?]$/],
  ])('takes a removed message of %s off the first tile at once, also under the pointer', async (_case, next, expected) => {
    const update = show(list(wrote));
    await update();
    fireEvent.pointerEnter(area());
    await update(next);
    expect(drawn(rows()[0])).toMatch(expected);
    expect(card().textContent).not.toContain('It’s lovely!');
  });

  it('shows a corrected message in the first tile at once, also under the pointer', async () => {
    const update = show(list(wrote));
    await update();
    fireEvent.pointerEnter(area());
    const reference = { ...wrote.next.reference!, source_version_digest: 'sha256:' + 'd'.repeat(64) };
    texts.set(reference.message_ref, { text: 'It’s in bloom!', direction: 'outbound' });
    await update(list({ ...wrote, next: { state: 'found', reference } } as Mention));
    expect(drawn(rows()[0])).toContain('You wrote next, yesterdayIt’s in bloom!');
  });

  it('goes on with the next subject to go back to when the first one lost its message', async () => {
    const posts = subject(3, 'morning posts', 9, [mention('morning posts', at('06-30', 7)), mention('morning posts', at('06-20'))]);
    const [{ message_ref }] = SIX[0].mentions.map(({ reference }) => reference).slice(1);
    words.mockImplementation(reference => reference.message_ref === message_ref ? gone() : evidence(reference));
    await show(answer([POTTERY, SIX[0], posts, SIX[1]]))();
    await pass(1000);
    expect(names()).toEqual(['Morning posts', 'Pottery class', 'Garden']);
    expect(rows()[0].textContent).toContain('What about morning posts?');
  });

  const days = (id: number, ...hours: string[]) => subject(id, 'subject ' + id, 9, hours.map(hour => mention('subject ' + id, hour)));
  const again = days(1, at('06-30', 9), at('06-12')), later = days(2, at('06-30', 10), at('05-12')), fresh = days(3, at('06-30', 11)),
    often = days(4, at('06-30', 11), at('06-30', 10), at('06-30', 9)), older = days(5, at('06-29'), at('06-12'));
  it.each([
    ['the newest of two subjects to go back to', [often, later, again, older], [2, 4, 1, 5]],
    ['the newest subject of an earlier day', [older, days(6, at('06-20'), at('06-12'))], [5, 6]],
    ['the newest when all of today are new', [fresh, often, older], [3, 4, 5]],
    ['the same one when it is already first', [again, fresh, older], [1, 3, 5]],
  ])('puts %s first', (_case, list, expected) => {
    expect(inOrder(list, new Date(NOW)).map(({ subject_id }) => subject_id)).toEqual(expected);
  });

  it('puts yesterday’s first subject back in its place', () => {
    expect(inOrder([again, fresh, older], new Date(at('07-01'))).map(({ subject_id }) => subject_id)).toEqual([3, 1, 5]);
  });
});

describe('the first reading of a fan', () => {
  const reading = (unread: number, messages: number | null) => ({ reading: { ...ALL, complete: false, unread, messages } });
  const bar = () => card().querySelector('[role="progressbar"]');

  it('counts the messages of this fan, adds subjects below and has only lower limits until it is complete', async () => {
    const update = show(answer(SIX.slice(0, 2), reading(17, 48)));
    await update();
    expect(card().textContent).toMatch(/31 of 48 messages checked$/);
    expect(['now', 'min', 'max', 'text'].map(name => bar()!.getAttribute('aria-value' + name))).toEqual(['31', '0', '48', '31 of 48']);
    const [first, second] = rows();
    expect(drawn(first)).toMatch(/^Came up again todayFull setRaised 4[+] times12 Jun/);
    expect(drawn(second)).toBe('28 JunGarden×2+');
    await update(answer(SIX.slice(0, 3), reading(12, 48)));
    expect(rows().slice(0, 2)).toEqual([first, second]);
    expect(drawn(row(/Morning/))).toBe('20 JunMorning posts×9+');
    // The service stops counting for the last few messages, and the line keeps its total.
    await update(answer(SIX, reading(3, null)));
    expect(card().textContent).toMatch(/45 of 48 messages checked$/);
    expect(rows().slice(3).map(drawn)).toEqual(['11 JunRed dress×3+', 'Beach14 May×2+', 'Birthday3 Feb×1+']);
    await update(answer(SIX));
    expect(bar()).toBeNull();
    expect(rows().slice(0, 2)).toEqual([first, second]);
    expect(card().textContent).not.toMatch(/[+]|at least/);
    expect(drawn(first)).toMatch(/^Came up again todayFull setRaised 4 times12 Jun/);
    expect(rows().slice(1).map(drawn)).toEqual(['28 JunGarden×2', '20 JunMorning posts×9', '11 JunRed dress×3', 'Beach14 May×2', 'Birthday3 Feb×1']);
  });

  it.each([false, true])('writes one mention as at least once, with a paused reading: %s', async paused => {
    const once = [subject(1, 'full set', 1, [mention('full set', at('06-28'))]), subject(2, 'garden', 1, [mention('garden', at('06-20'))])];
    const update = show(answer(once, { reading: { ...reading(17, 48).reading, paused } }));
    await update();
    expect(rows().map(drawn)).toEqual(['28 JunFull setRaised at least onceWhat about full set?', '20 JunGarden×1+']);
    await openSubject(/Full set/);
    expect(drawn(area())).toMatch(/^All subjectsFull setRaised at least once28 Jun/);
    await update(answer(once));
    expect(drawn(area())).toMatch(/^All subjectsFull setRaised once28 Jun/);
  });

  it('keeps the line over a subject of today while it is unknown whether it is new', async () => {
    const today = [subject(1, 'full set', 1, [mention('full set', at('06-30'))])];
    const update = show(answer(today));
    for (const [report, line] of [[{}, 'New today'], [reading(1, null), 'Today'], [{}, 'New today']] as const) {
      await update(answer(today, report));
      expect(drawn(rows()[0])).toBe(line + 'Full setRaised onceWhat about full set?');
    }
  });

  it('says below the list and below an opened subject that the reading was paused', async () => {
    const paused = { reading: { ...reading(17, 48).reading, paused: true } };
    const update = show(answer(SIX, reading(17, 48)));
    await update();
    const shown = rows();
    for (const open of [false, true]) {
      if (open) await openSubject(/Garden/);
      const above = area().textContent;
      await update(answer(SIX, paused));
      expect(area().textContent).toBe(above);
      expect(card().textContent).toMatch(/31 of 48 messages checkedReading was paused[.] To read the rest, go to Settings[.]$/);
      expect(bar()).toBeNull();
      if (!open) expect(rows()).toEqual(shown);
      await update(answer(SIX, reading(17, 48)));
      expect(area().textContent).toBe(above);
      expect(card().textContent).toMatch(/31 of 48 messages checked$/);
      expect(bar()).not.toBeNull();
    }
  });

  it('does not count a few new messages of a fan whose messages have been read', async () => {
    const update = show(answer(SIX));
    await update();
    const shown = card().textContent;
    await update(answer(SIX, reading(2, null)));
    expect(bar()).toBeNull();
    expect(card().textContent).toBe(shown);
  });

  it.each([
    ['paused with a few unread', { unread: 3, paused: true }, '×2+'],
    ['incomplete with none unread', { unread: 0 }, '×2+'],
    ['running with a few new ones', { unread: 5 }, '×2'],
  ])('writes the numbers of a reading that is %s without a line below the list', async (_case, more, times) => {
    await show(answer(SIX.slice(0, 2), { reading: { ...ALL, complete: false, ...more } }))();
    expect(drawn(rows()[1])).toBe('28 JunGarden' + times);
    expect(card().textContent).not.toMatch(/checked|paused/);
  });

  it.each(['pointer', 'keyboard focus'])('inserts no row above the %s inside the list until it leaves', async inside => {
    const update = show(answer(SIX.slice(1, 3), reading(20, 48)));
    await update();
    const target = within(rows()[1]).getByRole('button');
    if (inside === 'pointer') fireEvent.pointerEnter(area());
    else tabTo(target);
    await update(answer(SIX.slice(0, 5), reading(9, 48)));
    expect(order()).toEqual([2, 3, 4, 5]);
    expect(rows()[1].contains(target)).toBe(true);
    if (inside === 'pointer') fireEvent.pointerLeave(area());
    else act(() => target.blur());
    expect(order()).toEqual([1, 2, 3, 4, 5]);
  });
});

describe('several pages', () => {
  const more = () => press('Show more');

  it('counts the messages on the first page only', async () => {
    await show(paged(SIX, { ...ALL, complete: false, unread: 17, messages: 48 }))();
    await more();
    expect(order()).toEqual([1, 2, 3, 4]);
    expect(card().textContent).toMatch(/31 of 48 messages checked$/);
  });

  it('keeps every shown subject that new ones move to a later page, and shows no other', async () => {
    const update = show(paged(SIX.slice(2)));
    await update();
    expect(order()).toEqual([3, 4]);
    const target = within(rows()[1]).getByRole('button');
    tabTo(target);
    await update(paged(SIX));
    expect(order()).toEqual([3, 4]);
    expect(document.activeElement).toBe(target);
    act(() => target.blur());
    expect(order()).toEqual([1, 2, 3, 4]);
    // The rest of a page that was only read for a shown subject comes with the next step.
    await update(paged([subject(7, 'new shoes', 1, [mention('new shoes', at('06-30', 11))]), ...SIX]));
    expect(rows()).toHaveLength(5);
    expect(row(/New shoes/)).toBe(rows()[1]);
    await more();
    expect(rows()).toHaveLength(6);
    await more();
    expect(rows()).toHaveLength(7);
    expect(screen.queryByRole('button', { name: 'Show more' })).toBeNull();
  });

  it('keeps a subject open that is on a much later page, and closes it when no page has it', async () => {
    const update = show(paged(SIX.slice(5)));
    await update();
    await openSubject(/Birthday/);
    await update(paged(SIX));
    expect(screen.getByRole('heading', { name: 'Birthday' })).toBeTruthy();
    expect(messages()).toHaveLength(1);
    reads.mockClear();
    await update(paged(SIX.slice(0, 5)));
    expect(reads).toHaveBeenCalledTimes(3);
    expect(screen.queryByRole('heading', { name: 'Birthday' })).toBeNull();
    expect(order()).toEqual([1, 2, 3, 4, 5]);
  });
});

describe('a missing message', () => {
  const removed = (message: Mention) => (reference: ReportEvidence) => reference.message_ref === message.reference.message_ref ? gone() : evidence(reference);

  it.each(['before', 'after'])('takes its subject away and reads the report once more, when it goes %s the list was shown', async when => {
    if (when === 'before') words.mockImplementation(removed(SIX[0].mentions[1]));
    const update = show(answer(SIX));
    await update();
    if (when === 'after') {
      expect(order()).toHaveLength(6);
      words.mockImplementation(removed(SIX[0].mentions[0]));
      await openSubject(/Full set/);
    }
    await pass(600_000);
    expect(reads).toHaveBeenCalledTimes(2);
    expect(order()).toEqual([2, 3, 4, 5, 6]);
    expect(rows()[0].textContent).toContain('What about garden?');
    expect(card().textContent).not.toMatch(/full set/i);
    expect(analyticsStoreActions.refreshFindings).toHaveBeenCalledOnce();
    if (when === 'after') return;
    // Every later report gets the same one repeat.
    await update(answer(SIX));
    await pass(600_000);
    expect(reads).toHaveBeenCalledTimes(4);
    expect(order()).toEqual([2, 3, 4, 5, 6]);
  });

  it('leaves the words for a fan who raised nothing, when it was in the only subject', async () => {
    words.mockImplementation(gone);
    const update = show(answer(SIX.slice(0, 1)));
    await update();
    await pass(600_000);
    expect(shapes()).toHaveLength(0);
    expect(card().textContent).toBe('What you’ve talked aboutNothing raised yetSubjects show up here as this fan raises them.');
    // As long as messages are unread, more can come.
    await update(answer(SIX.slice(0, 1), { reading: { ...ALL, complete: false, unread: 17, messages: 48 } }));
    await pass(600_000);
    expect(shapes()).toHaveLength(4);
    expect(card().textContent).toBe('What you’ve talked about31 of 48 messages checked');
  });

  it('is found again with the fresh references of the next reading', async () => {
    const update = show(answer(SIX));
    await update();
    // The references of a report are kept for a while.
    words.mockImplementation(reference => reads.mock.calls.length > 1 ? evidence(reference) : gone());
    await openSubject(/Morning/);
    expect(messages().map(item => item.textContent)).toEqual([
      '20 JunWhat about morning posts?', '2 MarWhat about morning posts?']);
    expect(reads).toHaveBeenCalledTimes(2);
    expect(analyticsStoreActions.refreshFindings).not.toHaveBeenCalled();
  });

  it.each(['before', 'after'])('takes only the message of the creator away when it is what came next, and it goes %s the list was shown', async when => {
    const next = SIX[0].mentions[1].next.reference!.message_ref;
    const withdrawn = () => words.mockImplementation(reference => reference.message_ref === next ? gone() : evidence(reference));
    if (when === 'before') withdrawn();
    const update = show(answer(SIX));
    await update();
    if (when === 'after') {
      expect(rows()[0].textContent).toContain('Almost!');
      withdrawn();
      // A corrected message has a new version, and its words are read again.
      const [today, before] = SIX[0].mentions;
      const reference = { ...before.next.reference!, source_version_digest: 'sha256:' + 'e'.repeat(64) };
      await update(answer([{ ...SIX[0], mentions: [today, { ...before, next: { state: 'found', reference } }] }, ...SIX.slice(1)]));
    }
    await pass(600_000);
    expect(reads).toHaveBeenCalledTimes(when === 'before' ? 2 : 3);
    expect(drawn(rows()[0])).toBe('Came up again todayFull setRaised 4 times12 JunWhat about full set?');
    await openSubject(/Full set/);
    await pass(600_000);
    expect(messages().map(item => item.textContent)).toEqual(['TodayWhat about full set?', '12 JunWhat about full set?']);
  });

  it('leaves nothing of the last report when that can’t be read again', async () => {
    await show(answer(SIX))();
    words.mockImplementation(removed(SIX[0].mentions[0]));
    publish(() => new Response(null, { status: 500 }));
    await openSubject(/Full set/);
    expect(card().textContent).toBe('');
    expect(shapes()).toHaveLength(4);
    publish(answer(SIX.slice(1)));
    await pass(5000);
    expect(order()).toEqual([2, 3, 4, 5, 6]);
  });
});

describe('an open subject', () => {
  const five = [mention('full set', at('06-30')), mention('full set', at('06-12'), 'Almost!', undefined, at('06-14')), mention('full set', at('05-20'), null),
    mention('full set', at('04-08'), 'Not yet.'), mention('full set', at('03-08'))];
  const long = (shown: Mention[], earlier: string | null) => subject(1, 'full set', 5, shown, { messages: 5, first_seen: at('03-08'), earlier });

  const serve = (all: Mention[]) => (params: URLSearchParams) => Response.json(params.has('subject_id')
    ? answer([long(all.slice(3), null)], { reading: null }) : answer([long(all.slice(0, 3), 'older'), SIX[1]]));

  it('shows three messages, reads their words one at a time and adds the earlier ones below', async () => {
    let running = 0, most = 0;
    words.mockImplementation(async reference => {
      most = Math.max(most, ++running);
      await new Promise(resolve => setTimeout(resolve, 10));
      running--;
      return evidence(reference);
    });
    await show(serve(five))();
    await pass(500);
    await openSubject(/Full set/);
    await pass(500);
    expect(messages().map(item => item.textContent)).toEqual(['TodayWhat about full set?',
      '12 JunWhat about full set?You wrote next, 14 JunAlmost!', '20 MayWhat about full set?']);
    expect(most).toBe(1);
    expect(words).toHaveBeenCalledTimes(4);
    fireEvent.click(screen.getByRole('button', { name: 'Show earlier messages' }));
    await pass(1000);
    expect(Object.fromEntries(reads.mock.calls.at(-1)![0])).toMatchObject({ conversation_id: 'alice', subject_id: '1', row_cursor: 'older',
      expected_normalization_sha256: 'sha256:' + 'a'.repeat(64) });
    expect(messages()).toHaveLength(5);
    expect(messages()[3].textContent).toBe('8 AprWhat about full set?You wrote nextNot yet.');
    expect(screen.queryByRole('button', { name: 'Show earlier messages' })).toBeNull();
    expect(words).toHaveBeenCalledTimes(7);
  });

  it('has the count under its name, outside of the heading', async () => {
    await show(serve(five))();
    await openSubject(/Full set/);
    const heading = screen.getByRole('heading', { level: 2 });
    expect(heading.textContent).toBe('Full set');
    expect(heading.parentElement!.nextElementSibling!.textContent).toBe('Raised 5 times');
  });

  it('shows its messages together, also when the list already has the words of one', async () => {
    await show(answer([subject(1, 'full set', 5, five.slice(0, 3))]))();
    const newest = Promise.withResolvers<Response>();
    words.mockReturnValueOnce(newest.promise);
    await openSubject(/Full set/);
    expect(messages()).toEqual([]);
    expect(card().textContent).not.toContain('What about');
    await act(async () => newest.resolve(evidence(five[0].reference)));
    await pass(0);
    expect(messages()).toHaveLength(3);
  });

  it.each([['of other days', five], ['of the same moment', ['And', 'Or', 'So', 'Then', 'Also'].map(word =>
    mention('full set', at('06-30'), null, word + ' the full set?'))]])('keeps the earlier messages %s through the next reading', async (_case, all) => {
    const update = show(serve(all));
    await update();
    await openSubject(/Full set/);
    fireEvent.click(screen.getByRole('button', { name: 'Show earlier messages' }));
    await pass(500);
    expect(messages()).toHaveLength(5);
    const known = messages();
    const asked = words.mock.calls.length;
    reads.mockClear();
    await update(serve(all));
    await pass(500);
    expect(reads.mock.calls.map(([params]) => params.get('subject_id'))).toEqual([null, '1']);
    expect(messages()).toEqual(known);
    expect(words).toHaveBeenCalledTimes(asked);
  });

  it('hands the message to the chat with the words that led to it', async () => {
    await show(answer(SIX))();
    await openSubject(/Full set/);
    await press('12 Jun, 09:00, show in chat');
    expect(showInChat).toHaveBeenCalledExactlyOnceWith({ text: 'What about full set?', browser_span: { start: 11, end: 19 },
      location: { conversation_id: 'alice', message_id: SIX[0].mentions[1].reference.message_ref } });
  });
});

describe('what a subject is called and what stands over it', () => {
  const read = { reading: ALL, effective_window: { scope: 'effective', start: at('01-10'), end: NOW } } as const;
  const now = new Date(NOW);
  const twice = (first: string, last: string) => subject(1, 'set', 2, [mention('set', last), mention('set', first)]);

  it.each([['full set', 'Full set'], ['élan', 'Élan'], ['iPhone case', 'iPhone case'], ['PPV', 'PPV'], ['2 sets', '2 sets'], ['e-mail', 'E-mail']])(
    'writes %s as %s', (label, title) => expect(subjectTitle(label)).toBe(title));

  it.each([
    [at('06-12'), at('06-30'), read, 'Came up again today'],
    [at('06-30', 8), at('06-30'), read, 'New today'],
    [at('06-30', 8), at('06-30'), { ...read, reading: { ...ALL, complete: false, unread: 9, messages: 48 } }, 'Today'],
    [at('06-12'), at('06-29'), read, null],
  ])('labels a subject from %s to %s', (first, last, report, label) => expect(todayLabel(twice(first, last), report, now)).toBe(label));

  it('never asks again for a message that was removed', () => {
    const shared = mention('beach', at('06-12'), 'Almost!', 'After the full set, the beach!');
    const all = [...SIX, subject(7, 'sunset', 3, [mention('sunset', at('06-30'), 'Soon!'), mention('sunset', at('06-30', 7)), { ...shared, literal_key: 'sunset' }]), subject(8, 'beach', 1, [shared])];
    for (const day of [now, new Date(at('07-01'))]) {
      const asked = (rows: FanSubject[]) => rows.flatMap(row => wantedWords(rows, row, day)).map(({ reference }) => reference.message_ref);
      expect(new Set(asked(all)).size).toBe(16);
      for (const gone of asked(all)) expect(asked(withoutMessages(all, new Set([gone])))).not.toContain(gone);
    }
  });

  it('keeps every shown item in place and adds new ones only below the last', () => {
    const list = (value: string) => value.split('').map(id => ({ id }));
    const kept = (shown: string, next: string) => keepPlaces(list(shown), list(next), item => item.id).map(({ id }) => id).join('');
    expect(kept('bc', 'abcd')).toBe('bcd');
    expect(kept('bcd', 'cbe')).toBe('bce');
    expect(kept('ab', 'xy')).toBe('xy');
  });
});

it.each([0, 1000])('clears inline words and their counts when their lease expires in %i ms', async delay => {
  words.mockImplementation(reference => Response.json({
    ...findingsSource(reference, { ...texts.get(reference.message_ref)!, browser_span: reference.span }),
    checked_at: NOW, expires_at: new Date(Date.now() + delay).toISOString(),
  }));
  await show(answer(SIX))();
  if (delay) expect(card().textContent).toContain('Almost!');
  reads.mockImplementation(() => new Promise(() => {}));
  await pass(delay);
  expect(card().textContent).not.toMatch(/Almost!|Full set|Raised 4 times/);
});
