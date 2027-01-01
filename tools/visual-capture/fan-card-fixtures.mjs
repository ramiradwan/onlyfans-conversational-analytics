import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { repeatedWords } from './appearance-contracts.mjs';

// An invented fan: the messages about each subject, newest first, with what the creator wrote after them and the day of it, if it was another one.
// The id tells two subjects with one name apart.
const subject = (name, times, mentions, id = name) => ({ name, times, mentions, id });
const RAISED = [
  subject('Full set', 5, [['06-30', 'Can you send the full set from Tuesday?'], ['06-12', 'Did you ever finish the full set?', 'Almost! I’ll post it on Sunday.'],
    ['05-28', 'Is there a full set of these?', 'There will be, give me a week or two.', '05-29'], ['05-20', 'I’d love to see the full set.', 'Noted!'],
    ['05-19', 'Will Tuesday have a full set?', 'Shooting it tomorrow.']]),
  subject('Live stream', 6, [['06-28', 'What time is the live stream on Sunday?', 'Eight in the evening, see you there!'], ['06-21', 'Missed the live stream, was it good?', 'So good, you were missed.'],
    ['06-14', 'Will there be a live stream this week?', 'Yes, on Sunday.'], ['06-07', 'Your live stream made my evening.', 'That means a lot!'],
    ['05-31', 'Is the live stream recorded?', 'It is, for a week.'], ['05-24', 'First live stream I caught, loved it.', 'So glad you made it!']]),
  subject('Morning posts', 4, [['06-26', 'Your morning posts make my commute.', 'That makes me so happy.'], ['06-18', 'No morning posts this week?', 'Back on Monday, promise.'],
    ['06-09', 'I read the morning posts first thing.', 'With coffee, I hope.'], ['05-30', 'More morning posts please!', 'On it.']]),
  subject('Lisbon', 2, [['06-24', 'Still thinking about Lisbon.', 'Take me with you next time.'], ['06-09', 'Back from Lisbon, it was so sunny.', 'Welcome back! How was it?']]),
  subject('Birthday', 3, [['06-21', 'My birthday was so quiet this year.', 'Happy belated birthday!'], ['06-10', 'It’s my birthday on Sunday.', 'Noted!'], ['05-30', 'Any birthday plans for me?', 'Let me think of something.']]),
  subject('Running', 3, [['06-19', 'I went running again, 8 km today.', 'Eight! Well done.'], ['06-11', 'Too hot for running.', 'Early mornings help.'], ['06-03', 'I started running.', 'Good for you!']]),
  subject('New job', 2, [['06-15', 'Week two of the new job and I’m tired.', 'It gets easier, I promise.'], ['06-05', 'I got the new job!', 'Congratulations!']]),
  subject('Playlist', 1, [['06-04', 'That playlist you shared is great.', 'Glad you like it!']]),
  subject('Garden', 3, [['05-02', 'Finally planted the garden.', 'What did you plant?'], ['04-24', 'Spent all day in the garden.', 'Sounds lovely.'], ['04-11', 'The garden needs so much work.', 'You’ll get there.']]),
];
const FIRST = subject('Pottery class', 1, [['06-30', 'I just signed up for a pottery class!']]);
const LONG = [subject('Behind the scenes photography', 128, [['06-30', 'I keep coming back to your behind the scenes photography. It’s so warm!'],
  ['06-12', 'More behind the scenes photography please!', 'Coming up this week.', '06-13']]),
  subject('Weekend recommendations', 245, [['06-28', 'Your weekend recommendations are always so good.', 'Happy to hear that!']])];
const LONG_ROW = subject('Drawing lessons', 117, [['06-21', 'How did the drawing lessons go?', 'I can do hands now!']]);
const [today, , ...before] = RAISED[0].mentions;
const NOTHING_AFTER = subject('Full set', 5, [today, ['06-12', 'Did you ever finish the full set?'], ...before], 'Full set with nothing after');
const LONG_WORDS = subject('Full set', 5, [today, ['06-12', 'It’s been such a good week for it. Did you ever finish the full set?',
  'Almost! The rain cost me two days and I want the last ten to look right. I’ll post it on Sunday.', '06-14'],
  ...before], 'Full set in many words');
const SUBJECTS = [...RAISED, FIRST, ...LONG, LONG_ROW, NOTHING_AFTER, LONG_WORDS];
const until = (name, times) => ({ ...RAISED.find(row => row.name === name), times, mentions: RAISED.find(row => row.name === name).mentions.slice(0, times) });
const all = { complete: true, unread: 0, messages: null, paused: false };

/** What the card shows in each picture. `opening` has no answer yet, `trouble` never gets one, and a failed one gets no other. */
export const FAN_CARDS = {
  opening: null,
  'reading-start': { rows: [], reading: { complete: false, unread: 44, messages: 48, paused: false } },
  'reading-found': { rows: [['Full set', 2], ['Live stream', 3], ['Morning posts', 2], ['Lisbon', 1], ['Birthday', 1], ['Running', 1], ['New job', 1]].map(row => until(...row)),
    reading: { complete: false, unread: 17, messages: 48, paused: false } },
  list: { rows: RAISED, reading: all },
  'first-time': { rows: [FIRST, ...RAISED.slice(0, 7)], reading: all },
  'only-new': { rows: [FIRST, ...RAISED.slice(1)], reading: all },
  'earlier-day': { rows: RAISED.slice(1), reading: all },
  'nothing-after': { rows: [NOTHING_AFTER, ...RAISED.slice(1)], reading: all },
  'long-words': { rows: [LONG_WORDS, ...RAISED.slice(1)], reading: all },
  handle: { rows: RAISED, reading: all, fan: 'midnight.photography.fan88' },
  few: { rows: [RAISED[0], RAISED[6], RAISED[7]], reading: all },
  'long-names': { rows: [...LONG, ...RAISED.slice(2, 4), LONG_ROW, ...RAISED.slice(5)], reading: all },
  nothing: { rows: [], reading: all },
  trouble: null,
  'failed-more': { rows: RAISED, reading: all, more: true },
  'failed-earlier': { rows: RAISED, reading: all },
  'failed-refresh': { rows: RAISED, reading: all },
};
/** The pages whose card gets no more subjects for now. */
const failing = new WeakSet();

const hex = value => createHash('sha256').update(value).digest('hex');
const CONVERSATION = 'story-fan-1-conversation';
const conversation_ref = 'c1:' + hex(CONVERSATION);
const messageId = (...parts) => parts.join(' ').replaceAll(' ', '-').toLowerCase();
const refOf = (...parts) => 'm1:' + hex(messageId(...parts));
/** The messages of these subjects, by their reference. */
const messagesOf = rows => new Map(rows.flatMap(({ id, name, mentions }) => mentions.flatMap(([day, text, after, afterDay]) => {
  const at = `2026-${day}T${day === '06-30' ? '11:54' : 18 + RAISED.findIndex(row => row.name === name) % 5 + ':10'}:00.000Z`;
  const message = (kind, words, sent_at) => [refOf(id, day, kind),
    { message_id: messageId(id, day, kind), text: words, sent_at, direction: kind === 'fan' ? 'inbound' : 'outbound', sentiment: 'neutral' }];
  const afterAt = afterDay ? at.replace(day, afterDay) : new Date(Date.parse(at) + 20 * 60_000).toISOString();
  return [message('fan', text, at), ...(after ? [message('after', after, afterAt)] : [])];
})));
const saved = messagesOf(SUBJECTS);

function report({ rows, reading, more = false }, publication, params) {
  const reference = (message_ref, span) => ({ account_ref: publication.account_ref, conversation_ref, message_ref,
    source_revision: publication.source_revision, source_version_digest: 'sha256:' + hex(message_ref), sent_at: saved.get(message_ref).sent_at, span,
    report_publication: publication.publication_id });
  const items = rows.map(({ id, name, times, mentions }) => {
    const subject_id = SUBJECTS.findIndex(row => row.id === id) + 1;
    const found = mentions.map(([day, text, after]) => {
      const mention = refOf(id, day, 'fan');
      const start = text.toLowerCase().indexOf(name.toLowerCase());
      return { literal_key: text.slice(start, start + name.length), sent_at: saved.get(mention).sent_at, reference: reference(mention, { start, end: start + name.length }),
        next: after ? { state: 'found', reference: reference(refOf(id, day, 'after'), null) } : { state: 'none_yet', reference: null } };
    });
    const from = Number(params.get('row_cursor')?.split('-').at(-1) ?? 0);
    const shown = found.slice(from, from + 3);
    return { subject_id, label: found[0].literal_key, occurrences: times, messages: mentions.length, first_seen: found.at(-1).sent_at, last_seen: found[0].sent_at,
      mentions: shown, earlier: from + 3 < found.length ? `${subject_id}-${from + 3}` : null };
  }).filter(row => !params.has('subject_id') || row.subject_id === Number(params.get('subject_id')));
  const { publication_id, publication_revision, schema_version, account_ref, source_revision, cut_at, profile_sha256 } = publication;
  const available = items.length > 0 || reading.complete;
  return { schema_version: 'analytics-conversation-subjects.v1',
    publication: { publication_id, publication_revision, schema_version, account_ref, source_revision, cut_at, profile_sha256 },
    conversations: [CONVERSATION], reading: params.has('row_cursor') ? null : reading, expires_at: null, normalization_sha256: available ? 'sha256:' + 'a'.repeat(64) : null,
    availability: available ? 'available' : 'unavailable', unavailable_reason: available ? null : 'assessment_incomplete',
    effective_window: { scope: 'effective', start: available ? '2026-01-04T09:00:00.000Z' : null, end: available ? '2026-06-30T11:54:00.000Z' : null },
    row_page: { items, next_cursor: more ? 'more' : null, has_more: more } };
}

/** Answers the reads of the card with one state of FAN_CARDS, or with the whole list. A test can change what a message says. */
export async function prepareFanCard(page, name, change = text => text) {
  const state = name in FAN_CARDS ? name : 'list';
  let publication, conversation_title;
  await page.exposeFunction('fanCardPublication', (value, title = conversation_title) => { publication = value; conversation_title = title; });
  await page.addInitScript(() => document.addEventListener('DOMContentLoaded', () => {
    const csrf = document.createElement('meta');
    Object.assign(csrf, { name: 'csrf-token', content: 'fixture' });
    document.head.append(csrf);
  }));
  await page.route('**/api/v1/**', route => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith('/conversation-subjects')) {
      if (state === 'opening') return undefined;
      if (failing.has(page)) return route.fulfill({ status: 429, json: {} });
      return FAN_CARDS[state] ? route.fulfill({ json: report(FAN_CARDS[state], publication, url.searchParams) })
        : route.fulfill({ status: 422, json: {} });
    }
    if (!url.pathname.endsWith('/evidence/context')) return route.fulfill({ status: 404, json: {} });
    const { reference } = route.request().postDataJSON();
    const { message_id, text, direction } = saved.get(reference.message_ref);
    return route.fulfill({ json: { schema_version: 'analytics-evidence-context.v3', reference,
      location: { conversation_id: CONVERSATION, message_id }, conversation_title,
      checked_at: '2026-06-30T12:04:00.000Z', expires_at: '2026-06-30T12:19:00.000Z', anchor_index: 0,
      items: [{ reference, text: change(text), direction, browser_span: reference.span }],
      has_earlier_stored_items: false, has_later_stored_items: false } });
  });
}

/** Opens the invented fan with the messages of the drawings and shows the card. */
async function openFanCard(page, name) {
  await page.waitForFunction(() => window.__workspaceFixture);
  const { rows, reading, fan } = FAN_CARDS[name] ?? {};
  const history = [...messagesOf(reading?.complete && rows.length ? rows : RAISED).values()]
    .sort((a, b) => a.sent_at.localeCompare(b.sent_at) || a.message_id.localeCompare(b.message_id));
  await page.evaluate(async ({ conversationId, history, fan }) => {
    const { identity } = await import('/src/story-only/findingsFixtures.ts');
    const { expectedAccountRef } = await import('/src/analytics/questionContract.ts');
    const { acceptReadiness, startReadiness } = await import('/src/services/startupReadiness.ts');
    const { analyticsStore } = await import('/src/store/analyticsStore.ts');
    const fixture = window.__workspaceFixture;
    const { creatorAccountId, conversations } = fixture.state();
    const { getPage } = fixture.apis.message;
    fixture.apis.message.getPage = async input => {
      const page = await getPage(input);
      const at = history.findIndex(({ message_id }) => message_id === input.around);
      if (input.conversationId !== conversationId || at < 0) return page;
      return { ...page, items: history.slice(Math.max(0, at - 25), at + 25) };
    };
    // The latest message is the one that the newest subject comes from, unless the chat went on after it.
    const page = await getPage({ conversationId, limit: 50 });
    const chat = page.items.slice(0, -1), newest = history.at(-1);
    const items = newest.sent_at > chat.at(-1).sent_at ? [...chat, newest] : chat;
    const { message_id, text, direction } = items.at(-1);
    fixture.snapshot('populated', {
      window: { start: '', total: conversations.length, unread: conversations.filter(row => row.unread_count > 0).length, previous: null, next: null,
        generation: page.projection_generation, revision: page.read_revision, selected: null },
      conversations: conversations.map(row => row.conversation_id === conversationId
        ? { ...row, display_name: fan ?? row.display_name, latest_message: { ...row.latest_message, message_id, text, direction } } : row),
    });
    fixture.messagePage({ ...page, items }, 'replace');
    startReadiness(() => {}, 'fixture');
    acceptReadiness({ binding: 'fixture', inbox: 'ready', findings: 'ready', analytics: 'ready' });
    const publication = { ...identity, account_ref: await expectedAccountRef(creatorAccountId) };
    await window.fanCardPublication(publication, fan ?? conversations.find(row => row.conversation_id === conversationId).display_name);
    analyticsStore.setState({ publication, publicationStatus: 'available' });
  }, { conversationId: CONVERSATION, history, fan });
  if (page.viewportSize().width < 900) await page.getByRole('list', { name: 'Conversation list' }).getByRole('button').first().click();
  await opener(page).or(fanCard(page)).waitFor();
  if (await opener(page).count()) await opener(page).click();
}

/** Only shown while the card is closed. */
const opener = page => page.getByRole('button', { name: 'What you’ve talked about', exact: true });

export const fanCard = page => page.getByRole('region', { name: 'What you’ve talked about', exact: true });
const words = value => page => fanCard(page).getByText(value, { exact: true });
const showInChat = page => fanCard(page).getByRole('button', { name: /, show in chat$/ });

/** Each picture of the card, with what is on screen when it is complete. */
export const FAN_CARD_SCREENS = {
  opening: words('Finding subjects…'),
  'reading-start': words('4 of 48 messages checked'),
  'reading-found': words('Almost! I’ll post it on Sunday.'),
  list: words('Almost! I’ll post it on Sunday.'),
  'first-time': words('Almost! I’ll post it on Sunday.'),
  'only-new': words('I just signed up for a pottery class!'),
  'earlier-day': words('Eight in the evening, see you there!'),
  'nothing-after': words('Did you ever finish the full set?'),
  'long-words': page => fanCard(page).getByText(/^Almost! The rain/),
  handle: words('Almost! I’ll post it on Sunday.'),
  few: words('Almost! I’ll post it on Sunday.'),
  'long-names': words('Coming up this week.'),
  nothing: words('Nothing raised yet'),
  trouble: words('Subjects couldn’t load.'),
  'failed-more': page => fanCard(page).getByRole('button', { name: /More subjects couldn’t load/ }),
  'failed-earlier': page => fanCard(page).getByRole('button', { name: /Earlier messages couldn’t load/ }),
  'failed-refresh': page => fanCard(page).getByRole('button', { name: /Subjects couldn’t update/ }),
  detail: page => showInChat(page).nth(2),
  'detail-quiet': page => showInChat(page).nth(2),
  message: page => page.getByRole('button', { name: 'Latest messages', exact: true }),
};

/** What someone presses, or a newer report, while the card gets no more subjects. */
export async function failFanCard(page, name) {
  failing.add(page);
  if (name === 'failed-more') return fanCard(page).getByRole('button', { name: 'Show more', exact: true }).click();
  if (name === 'failed-earlier') return fanCard(page).getByRole('button', { name: 'Show earlier messages', exact: true }).click();
  return page.evaluate(async () => {
    const { analyticsStore } = await import('/src/store/analyticsStore.ts');
    const { publication } = analyticsStore.getState();
    const next = { ...publication, publication_id: publication.publication_id.replace(/.$/, last => last === '1' ? '2' : '1'),
      publication_revision: publication.publication_revision + 1 };
    await window.fanCardPublication(next);
    analyticsStore.setState({ publication: next });
  });
}
export const mendFanCard = page => failing.delete(page);

/** Takes the steps that lead to a picture, and the pointer away from it. */
export async function showFanCard(page, name) {
  await openFanCard(page, name);
  if (name.startsWith('failed-')) await FAN_CARD_SCREENS.list(page).waitFor();
  if (name === 'detail' || name === 'message' || name === 'failed-earlier') await fanCard(page).getByRole('button', { name: /Full set/i }).click();
  if (name === 'detail-quiet') await fanCard(page).getByRole('button', { name: /Garden/i }).click();
  if (name === 'message') await showInChat(page).nth(1).click();
  if (name.startsWith('failed-')) await failFanCard(page, name);
  await page.mouse.move(0, 0);
}

const settled = part => part.evaluate(node => Promise.allSettled(node.getAnimations({ subtree: true })
  .filter(animation => Number.isFinite(animation.effect.getComputedTiming().endTime)).map(animation => animation.finished)));

/** The card keeps its words whole, its targets and the foot in view, and only numbers use the display font. */
export async function assertFanCard(page, name) {
  if (name === 'message') {
    const marked = page.locator('mark').filter({ visible: true }).and(page.getByText('full set', { exact: true })).first();
    assert(await marked.isVisible(), 'The message from the card must be in view');
    if (await opener(page).count()) return assert(await fanCard(page).isHidden(), 'The messages must get the room of the card');
  }
  // The shapes appear after a delay, and a picture taken before that has none.
  await settled(fanCard(page));
  const card = await fanCard(page).evaluate(node => {
    const box = node.getBoundingClientRect();
    const scroll = node.querySelector('[data-reading-viewport]');
    const foot = node.querySelector('[role="progressbar"]')?.getBoundingClientRect();
    const broken = [];
    const texts = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    while (texts.nextNode()) for (const word of texts.currentNode.data.matchAll(/\S+/g)) {
      const range = document.createRange();
      range.setStart(texts.currentNode, word.index);
      range.setEnd(texts.currentNode, word.index + word[0].length);
      if (new Set([...range.getClientRects()].map(line => line.top)).size > 1) broken.push(word[0]);
    }
    // How far an answer or what it asks for lies outside the part that is in view.
    const outside = [...node.querySelectorAll('[role="status"], button')].filter(item => item.role === 'status' ? item.textContent : item.ariaLabel?.endsWith('Show details')).map(item => {
      const { top, bottom } = item.getBoundingClientRect(), view = (item.closest('[data-reading-viewport]') ?? node).getBoundingClientRect();
      return Math.max(0, view.top - top, bottom - view.bottom);
    });
    return { broken, outside, spill: scroll.scrollWidth - scroll.clientWidth, foot: foot ? box.bottom - foot.bottom : null,
      targets: [...node.querySelectorAll('button')].map(button => button.getBoundingClientRect().height >= (button.ariaLabel?.endsWith('Show details') ? 32 : 44)),
      display: [...node.querySelectorAll('*')].filter(item => getComputedStyle(item).fontFamily.includes('Space Grotesk')).map(item => item.textContent) };
  });
  assert.deepEqual(card.broken, [], 'No word may break in the middle');
  assert(card.outside.every(distance => distance < 0.5), 'What the card says and asks for must be in view');
  assert.equal(card.spill, 0, 'The card must not scroll sideways');
  assert(card.targets.every(Boolean), 'The mark needs 32 px and other buttons need 44 px');
  assert(card.display.every(value => /^\d+$/.test(value)), 'Only numbers use the display font');
  assert.equal(card.foot === null, !name.startsWith('reading-'), 'Only the first reading shows how far it is');
  if (card.foot !== null) assert(card.foot > 0 && card.foot < 32, 'The count must stay at the foot of the card');
  const fans = await page.evaluate(() => window.__workspaceFixture.state().conversations.map(row => row.display_name));
  const texts = [...saved.values()].map(({ text }) => text.replace(/<[^>]+>/g, ''));
  assert.deepEqual(await repeatedWords(fanCard(page), [...fans, ...SUBJECTS.map(row => row.name), ...texts]), [], 'The card must say everything once');
}
