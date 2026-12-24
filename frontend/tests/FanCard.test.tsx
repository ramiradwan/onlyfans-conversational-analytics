import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { createHash } from 'node:crypto';
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { ConversationSubjectsPage, FanSubject } from '../src/analytics/conversationSubjects';
import type { FindingsPublication } from '../src/analytics/findingsPublication';
import { expectedAccountRef, type ReportEvidence } from '../src/analytics/questionContract';
import { ConversationSubjectsPane } from '../src/components/inbox/ConversationSubjectsPane';
import { keepPlaces, subjectFact, subjectTitle, todayLabel } from '../src/components/inbox/fanSubjects';
import type { SavedWords } from '../src/components/inbox/useSavedWords';
import { analyticsStoreActions } from '../src/store/analyticsStore';
import { findingsBaselineFixture } from '../src/story-only/findingsFixtures';
import { theme } from '../src/theme';
import { pass } from './renewal';

const ACCOUNT = 'creator-account';
const { requested_window: _, ...baseline } = findingsBaselineFixture;
const publication = { ...baseline, account_ref: await expectedAccountRef(ACCOUNT) } as FindingsPublication;
const at = (day: string, hour = 9) => `2026-${day}T${String(hour).padStart(2, '0')}:00:00Z`;
const NOW = at('06-30', 12);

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
const mention = (label: string, sent_at: string, reply?: string | null, text = `What about ${label}?`): Mention => ({ literal_key: label, sent_at,
  reference: saved(text, sent_at, label), next: reply
    ? { state: 'found', reference: saved(reply, sent_at.replace(':00:00', ':30:00')) }
    : { state: reply === null ? 'not_within' : 'none_yet', reference: null } } as Mention);

function subject(subject_id: number, label: string, times: number, mentions: Mention[], more: Partial<FanSubject> = {}): FanSubject {
  return { subject_id, label, occurrences: times, messages: Math.max(mentions.length, Math.min(times, 9)), earlier: null, mentions,
    last_seen: mentions[0].sent_at, first_seen: mentions.at(-1)!.sent_at, ...more } as FanSubject;
}

const ALL = { complete: true, unread: 0, messages: null, paused: false };

function answer(items: FanSubject[], more: Partial<ConversationSubjectsPage> = {}) {
  return { schema_version: 'analytics-conversation-subjects.v1', conversations: ['alice'], publication, normalization_sha256: 'sha256:' + 'a'.repeat(64),
    availability: 'available', unavailable_reason: null, expires_at: null, effective_window: { scope: 'effective', start: at('01-10'), end: NOW },
    reading: ALL, most_raised: null,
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
const evidence = (reference: ReportEvidence) => Response.json({ reference, ...texts.get(reference.message_ref)!, checked_at: NOW,
  location: { conversation_id: 'alice', message_id: reference.message_ref }, browser_span: reference.span });
type Served = ConversationSubjectsPage | ((params: URLSearchParams) => Answer);
const publish = (report: Served) => reads.mockImplementation(typeof report === 'function' ? report : () => Response.json(report));

function Card({ id, readiness = 'available' }: { id: string; readiness?: 'pending' | 'unavailable' | 'available' }) {
  const [opened, setOpened] = useState<string | null>(null);
  return <ThemeProvider theme={theme}><ConversationSubjectsPane account={ACCOUNT} conversationId="alice" readiness={readiness}
    baseline={readiness === 'available' ? { ...publication, publication_id: id } : null} opened={opened} onOpen={setOpened} onShowInChat={showInChat} /></ThemeProvider>;
}

const card = () => screen.getByRole('region', { name: 'What this fan raised' });
const area = () => card().querySelector<HTMLElement>('[data-reading-viewport]')!;
const rows = () => [...card().querySelectorAll<HTMLElement>('[data-subject]')];
const row = (label: RegExp) => rows().find(item => label.test(item.textContent!))!;
const order = () => rows().map(item => SIX.find(({ label }) => item.textContent!.toLowerCase().includes(label))?.subject_id);
const messages = () => [...card().querySelectorAll<HTMLElement>('[data-mention]')];
const shapes = () => card().querySelectorAll('.MuiSkeleton-root');
const openSubject = async (label: RegExp) => { fireEvent.click(within(row(label)).getByRole('button')); await pass(0); };
const press = async (name: string | RegExp) => { fireEvent.click(screen.getByRole('button', { name })); await pass(0); };
const gone = () => Response.json({}, { status: 404 });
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
    ? words(JSON.parse(String(init.body))) : reads(new URL(url, document.baseURI).searchParams));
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
  it('has one order, a leading tile with the last words of the fan, three tiles and the earlier rows', async () => {
    await show(answer(SIX, { most_raised: 3 }))();
    expect(order()).toEqual([1, 2, 3, 4, 5, 6]);
    expect(rows()[0].textContent).toBe('Came up again todayFull set4timesLast time, on 12 Jun“What about full set?”');
    expect(rows().slice(1).map(item => item.textContent)).toEqual([
      '28 JunNew in JuneGarden2times', '20 JunRaised mostMorning posts9times', '11 JunRed dress3times',
      'EarlierBeach14 May2 times', 'Birthday3 Feb1 time',
    ]);
    expect(within(card()).getAllByRole('heading').map(item => item.textContent)).toEqual(['What this fan raised', 'Earlier']);
    // Only the words that are on the screen are read, and nothing is read again without a reason.
    await pass(600_000);
    expect(words).toHaveBeenCalledOnce();
    expect(reads).toHaveBeenCalledOnce();
  });

  // The creator wrote after each of these messages, and the list never shows that.
  it.each([
    ['today with an earlier day', [at('06-30'), at('06-30', 8), at('06-12')], 'Last time, on 12 Jun', at('06-12')],
    ['today and yesterday', [at('06-30'), at('06-29')], 'Yesterday', at('06-29')],
    ['only today', [at('06-30'), at('06-30', 8)], '', at('06-30')],
    ['not today', [at('06-28'), at('06-12')], '', at('06-28')],
    ['twice on the same earlier day', [at('06-30'), at('06-12', 18), at('06-12')], 'Last time, on 12 Jun', at('06-12', 18)],
  ])('quotes the fan about a subject that came up %s', async (_case, days, introduction, quoted) => {
    await show(answer([subject(1, 'full set', 4, days.map(day => mention('full set', day, 'Almost!')))]))();
    expect(rows()[0].textContent!.split('times')[1]).toBe(introduction + '“What about full set?”');
    expect(words.mock.calls.map(([{ sent_at }]) => sent_at)).toEqual([quoted]);
  });

  it.each([['06-12', '12 Jun'], ['06-29', '29 Jun']])('says no more than the date of %s while messages in between may be unread', async (day, date) => {
    await show(answer([subject(1, 'full set', 4, [mention('full set', at('06-30')), mention('full set', at(day))])],
      { reading: { ...ALL, complete: false, unread: 1 } }))();
    expect(rows()[0].textContent!.split('times')[1]).toBe(date + '“What about full set?”');
  });

  it('appears together with the words of the first tile', async () => {
    const answers = [Promise.withResolvers<Response>(), Promise.withResolvers<Response>()];
    answers.forEach(({ promise }) => words.mockReturnValueOnce(promise));
    const update = show(answer(SIX.slice(2)));
    await update();
    await pass(5000);
    expect(words).toHaveBeenCalledOnce();
    expect(rows()).toEqual([]);
    expect(shapes()).toHaveLength(4);
    await act(async () => answers[0].resolve(evidence(SIX[2].mentions[0].reference)));
    expect(rows()[0].textContent).toContain('“What about morning posts?”');
    // A new first tile waits for its words too, also when the creator leaves the list before they come.
    fireEvent.pointerEnter(area());
    await update(answer(SIX.slice(1)));
    fireEvent.pointerLeave(area());
    await pass(5000);
    expect(order()).toEqual([3, 4, 5, 6]);
    await act(async () => answers[1].resolve(evidence(SIX[1].mentions[0].reference)));
    await pass(0);
    expect(rows()[0].textContent).toContain('“What about garden?”');
  });

  it.each(['the next report', 'the way back from a subject'])('leaves out words that come late, so that nothing below them moves, until %s', async next => {
    words.mockImplementation(() => new Response(null, { status: 500 }));
    const update = show(answer(SIX.slice(1)));
    await update();
    const shown = card().textContent;
    expect(rows()[0].textContent).toBe('28 JunNew in JuneGarden2times');
    words.mockImplementation(evidence);
    await pass(10_000);
    expect(words.mock.settledResults.at(-1)!.value).toHaveProperty('ok', true);
    expect(card().textContent).toBe(shown);
    if (next === 'the next report') await update(answer(SIX.slice(1)));
    else {
      await openSubject(/Red dress/);
      await press('All subjects');
    }
    expect(rows()[0].textContent).toContain('“What about garden?”');
  });

  it('keeps the list when a later read fails, and goes on trying', async () => {
    const update = show(answer(SIX.slice(1)));
    await update();
    const shown = card().textContent;
    await update(() => new Response(null, { status: 500 }));
    await pass(20_000);
    expect(reads.mock.calls.length).toBeGreaterThan(2);
    expect(card().textContent).toBe(shown);
    publish(answer(SIX));
    await pass(30_000);
    expect(order()).toEqual([1, 2, 3, 4, 5, 6]);
  });

  it('says that it keeps trying when there is no list to keep', async () => {
    await show(() => new Response(null, { status: 500 }))();
    await pass(11_000);
    expect(card().textContent).not.toContain('can’t');
    await pass(1000);
    expect(card().textContent).toBe('What this fan raisedWe can’t show what this fan raisedThe app keeps trying.');
    publish(answer(SIX));
    await pass(30_000);
    expect(order()).toHaveLength(6);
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
    expect(rows()[0].textContent).toBe('YesterdayFull set4times“What about full set?”');
  });

  const none = { availability: 'unavailable', unavailable_reason: 'assessment_incomplete', normalization_sha256: null,
    effective_window: { scope: 'effective', start: null, end: null } } as const;

  it('says that nothing was raised only after all messages of the fan have been checked', async () => {
    const update = show(answer([], { ...none, reading: { ...ALL, complete: false, unread: 44, messages: 48 } }));
    await update();
    expect(shapes()).toHaveLength(4);
    expect(card().textContent).toBe('What this fan raised4 of 48 messages checked');
    await update(answer([]));
    expect(shapes()).toHaveLength(0);
    expect(card().textContent).toBe('What this fan raisedNothing raised yetSubjects show up here as this fan raises them.');
  });

  it('waits for nothing while the reading is paused', async () => {
    const reading = { ...ALL, complete: false, unread: 44, messages: 48 };
    const update = show(answer([], { ...none, reading: { ...reading, paused: true } }));
    await update();
    expect(shapes()).toHaveLength(0);
    expect(card().textContent).toBe('What this fan raisedReading was pausedTo continue, go to Settings.4 of 48 messages checked');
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
    expect(getComputedStyle(shapes()[0].parentElement!).animation).toMatch(/300ms both$/);
    expect(card().textContent).toBe('What this fan raised');
    await pass(2000);
    expect(card().textContent).toContain('Finding what this fan raised…');
  });

  it('waits while it is unknown whether the account has results, and says when it has none yet', async () => {
    publish(answer(SIX));
    const view = render(<Card id="0" readiness="pending" />);
    await pass(5000);
    expect(shapes()).toHaveLength(4);
    expect(card().textContent).toContain('Finding what this fan raised…');
    view.rerender(<Card id="0" readiness="unavailable" />);
    await pass(5000);
    expect(shapes()).toHaveLength(0);
    expect(card().textContent).toBe('What this fan raisedNothing to show yetWhat this fan raises shows up here once the app has checked their messages.');
    expect(reads).not.toHaveBeenCalled();
    view.rerender(<Card id="0" />);
    await pass(0);
    expect(order()).toHaveLength(6);
  });
});

describe('the first reading of a fan', () => {
  const reading = (unread: number, messages: number | null) => ({ reading: { ...ALL, complete: false, unread, messages }, most_raised: null });
  const bar = () => card().querySelector('[role="progressbar"]');

  it('counts the messages of this fan, adds subjects below and names the facts in place when it is complete', async () => {
    const update = show(answer(SIX.slice(0, 2), reading(17, 48)));
    await update();
    expect(card().textContent).toMatch(/31 of 48 messages checked$/);
    expect(['now', 'min', 'max', 'text'].map(name => bar()!.getAttribute('aria-value' + name))).toEqual(['31', '0', '48', '31 of 48']);
    const [first, second] = rows();
    expect(second.textContent).toBe('28 JunGarden2times');
    await update(answer(SIX.slice(0, 3), reading(12, 48)));
    expect(rows().slice(0, 2)).toEqual([first, second]);
    expect(row(/Morning/).textContent).toBe('20 JunMorning posts9times');
    // The service stops counting for the last few messages, and the line keeps its total.
    await update(answer(SIX, reading(3, null)));
    expect(card().textContent).toMatch(/45 of 48 messages checked$/);
    await update(answer(SIX, { most_raised: 3 }));
    expect(bar()).toBeNull();
    expect(rows().slice(0, 2)).toEqual([first, second]);
    expect(second.textContent).toBe('28 JunNew in JuneGarden2times');
    expect(row(/Morning/).textContent).toContain('Raised most');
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
    await update(answer(SIX, reading(2, null)));
    expect(bar()).toBeNull();
    expect(order()).toHaveLength(6);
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
    expect(row(/New shoes/)).toBe(rows()[0]);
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
    expect(rows()[0].textContent).toContain('“What about garden?”');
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
    expect(card().textContent).toBe('What this fan raisedNothing raised yetSubjects show up here as this fan raises them.');
    // As long as messages are unread, more can come.
    await update(answer(SIX.slice(0, 1), { reading: { ...ALL, complete: false, unread: 17, messages: 48 } }));
    await pass(600_000);
    expect(shapes()).toHaveLength(4);
    expect(card().textContent).toBe('What this fan raised31 of 48 messages checked');
  });

  it('is found again with the fresh references of the next reading', async () => {
    const update = show(answer(SIX));
    await update();
    // The references of a report are kept for a while.
    words.mockImplementation(reference => reads.mock.calls.length > 1 ? evidence(reference) : gone());
    await openSubject(/Morning/);
    expect(messages().map(item => item.textContent)).toEqual([
      '20 JunShow in chatWhat about morning posts?', '2 MarShow in chatWhat about morning posts?']);
    expect(reads).toHaveBeenCalledTimes(2);
    expect(analyticsStoreActions.refreshFindings).not.toHaveBeenCalled();
  });

  it('leaves a subject alone when it is only what came next', async () => {
    const next = SIX[0].mentions[1].next.reference!.message_ref;
    words.mockImplementation(reference => reference.message_ref === next ? gone() : evidence(reference));
    await show(answer(SIX))();
    await openSubject(/Full set/);
    await pass(600_000);
    expect(messages().map(item => item.textContent)).toEqual(['TodayShow in chatWhat about full set?', '12 JunShow in chatWhat about full set?']);
    expect(reads).toHaveBeenCalledTimes(2);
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
  const five = [mention('full set', at('06-30')), mention('full set', at('06-12'), 'Almost!'), mention('full set', at('05-20'), null),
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
    expect(messages().map(item => item.textContent)).toEqual(['TodayShow in chatWhat about full set?',
      '12 JunShow in chatWhat about full set?Almost!', '20 MayShow in chatWhat about full set?']);
    expect(most).toBe(1);
    expect(words).toHaveBeenCalledTimes(4);
    fireEvent.click(screen.getByRole('button', { name: 'Show earlier messages' }));
    await pass(1000);
    expect(Object.fromEntries(reads.mock.calls.at(-1)![0])).toMatchObject({ conversation_id: 'alice', subject_id: '1', row_cursor: 'older',
      expected_normalization_sha256: 'sha256:' + 'a'.repeat(64) });
    expect(messages()).toHaveLength(5);
    expect(messages()[3].textContent).toBe('8 AprShow in chatWhat about full set?Not yet.');
    expect(screen.queryByRole('button', { name: 'Show earlier messages' })).toBeNull();
    expect(words).toHaveBeenCalledTimes(7);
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
    await press(/^Show in chat, 12 Jun, /);
    expect(showInChat).toHaveBeenCalledExactlyOnceWith({ text: 'What about full set?', browser_span: { start: 11, end: 19 },
      location: { conversation_id: 'alice', message_id: SIX[0].mentions[1].reference.message_ref } });
  });
});

describe('what a subject is called and what stands next to it', () => {
  const read = { reading: ALL, most_raised: null, effective_window: { scope: 'effective', start: at('01-10'), end: NOW } } as const;
  const now = new Date(NOW);
  const twice = (first: string, last: string) => subject(1, 'set', 2, [mention('set', last), mention('set', first)]);

  it.each([['full set', 'Full set'], ['élan', 'Élan'], ['iPhone case', 'iPhone case'], ['PPV', 'PPV'], ['2 sets', '2 sets'], ['e-mail', 'E-mail']])(
    'writes %s as %s', (label, title) => expect(subjectTitle(label)).toBe(title));

  it.each([
    ['the highest count', { ...read, most_raised: 1 }, 'Raised most'],
    ['a first mention in the month', read, 'New in June'],
    ['unread messages', { ...read, most_raised: 1, reading: { ...ALL, complete: false, unread: 1 } }, null],
    ['a history that starts in that month', { ...read, effective_window: { ...read.effective_window, start: at('06-02') } }, null],
  ])('adds a fact for %s', (_case, report, fact) => expect(subjectFact(twice(at('06-04'), at('06-20')), report, now)).toBe(fact));

  it('names no month that is over', () => {
    expect(subjectFact(twice(at('05-04'), at('06-20')), read, now)).toBeNull();
    expect(subjectFact(twice(at('06-04'), at('06-20')), read, new Date(at('07-01')))).toBeNull();
  });

  it.each([
    [at('06-12'), at('06-30'), read, 'Came up again today'],
    [at('06-30', 8), at('06-30'), read, 'New today'],
    [at('06-30', 8), at('06-30'), { ...read, reading: { ...ALL, complete: false, unread: 9, messages: 48 } }, null],
    [at('06-12'), at('06-29'), read, null],
  ])('labels a subject from %s to %s', (first, last, report, label) => expect(todayLabel(twice(first, last), report, now)).toBe(label));

  it('keeps every shown item in place and adds new ones only below the last', () => {
    const list = (value: string) => value.split('').map(id => ({ id }));
    const kept = (shown: string, next: string) => keepPlaces(list(shown), list(next), item => item.id).map(({ id }) => id).join('');
    expect(kept('bc', 'abcd')).toBe('bcd');
    expect(kept('bcd', 'cbe')).toBe('bce');
    expect(kept('ab', 'xy')).toBe('xy');
  });
});
