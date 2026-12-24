import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';

// An invented fan: the messages about each subject, newest first, with what the creator wrote after them.
const subject = (name, times, mentions) => ({ name, times, mentions });
const RAISED = [
  subject('Full set', 5, [['06-30', 'Can you send the full set from Tuesday?'], ['06-12', 'Did you ever finish the full set?', 'Almost! I’ll post it on Sunday.'],
    ['05-28', 'Is there a full set of these?', 'There will be, give me a week or two.'], ['05-20', 'I’d love to see the full set.', 'Noted!'],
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
const LONG = [subject('Behind the scenes photography', 128, [['06-30', 'More behind the scenes photography, please!'],
  ['06-12', 'I keep coming back to your behind the scenes photography. It’s so warm!', 'Two hours, and the coffee went cold!']]),
  subject('Weekend recommendations', 245, [['06-28', 'Your weekend recommendations are always so good.', 'Happy to hear that!']])];
const SUBJECTS = [...RAISED, FIRST, ...LONG];
const until = (name, times) => ({ ...RAISED.find(row => row.name === name), times, mentions: RAISED.find(row => row.name === name).mentions.slice(0, times) });
const all = { complete: true, unread: 0, messages: null, paused: false };

/** What the card shows in each picture. `opening` has no answer yet, and `trouble` never gets one. */
export const FAN_CARDS = {
  opening: null,
  'reading-start': { rows: [], reading: { complete: false, unread: 44, messages: 48, paused: false } },
  'reading-found': { rows: [['Full set', 2], ['Live stream', 3], ['Morning posts', 2], ['Lisbon', 1], ['Birthday', 1], ['Running', 1], ['New job', 1]].map(row => until(...row)),
    reading: { complete: false, unread: 17, messages: 48, paused: false } },
  list: { rows: RAISED, reading: all },
  'first-time': { rows: [FIRST, ...RAISED.slice(0, 7)], reading: all },
  few: { rows: [RAISED[0], RAISED[6], RAISED[7]], reading: all },
  'long-names': { rows: [...LONG, ...RAISED.slice(2)], reading: all },
  nothing: { rows: [], reading: all },
  trouble: null,
};

const hex = value => createHash('sha256').update(value).digest('hex');
const CONVERSATION = 'story-fan-1-conversation';
const conversation_ref = 'c1:' + hex(CONVERSATION);
const saved = new Map();
for (const { name, mentions } of SUBJECTS) for (const [day, text, next] of mentions) {
  const at = `2026-${day}T${day === '06-30' ? '11:54' : 18 + RAISED.findIndex(row => row.name === name) % 5 + ':10'}:00.000Z`;
  const add = (kind, words, sent_at) => {
    const message_id = [name, day, kind].join(' ').replaceAll(' ', '-').toLowerCase();
    saved.set('m1:' + hex(message_id), { message_id, text: words, sent_at, direction: kind === 'fan' ? 'inbound' : 'outbound', sentiment: 'neutral' });
  };
  add('fan', text, at);
  if (next) add('next', next, new Date(Date.parse(at) + 20 * 60_000).toISOString());
}
const refOf = (name, day, kind) => 'm1:' + hex([name, day, kind].join(' ').replaceAll(' ', '-').toLowerCase());

const idOf = name => SUBJECTS.findIndex(row => row.name === name) + 1;

function report({ rows, reading }, publication, params) {
  const reference = (message_ref, span) => ({ account_ref: publication.account_ref, conversation_ref, message_ref,
    source_revision: publication.source_revision, source_version_digest: 'sha256:' + hex(message_ref), sent_at: saved.get(message_ref).sent_at, span,
    report_publication: publication.publication_id });
  const items = rows.map(({ name, times, mentions }) => {
    const subject_id = idOf(name);
    const found = mentions.map(([day, text, next]) => {
      const mention = refOf(name, day, 'fan');
      const start = text.toLowerCase().indexOf(name.toLowerCase());
      return { literal_key: text.slice(start, start + name.length), sent_at: saved.get(mention).sent_at, reference: reference(mention, { start, end: start + name.length }),
        next: next ? { state: 'found', reference: reference(refOf(name, day, 'next'), null) } : { state: 'none_yet', reference: null } };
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
    most_raised: rows.length > 3 ? idOf([...rows].sort((a, b) => b.times - a.times)[0].name) : null,
    availability: available ? 'available' : 'unavailable', unavailable_reason: available ? null : 'assessment_incomplete',
    effective_window: { scope: 'effective', start: available ? '2026-01-04T09:00:00.000Z' : null, end: available ? '2026-06-30T11:54:00.000Z' : null },
    row_page: { items, next_cursor: null, has_more: false } };
}

/** Answers the reads of the card with one state of FAN_CARDS, or with the whole list. */
export async function prepareFanCard(page, name) {
  const state = name in FAN_CARDS ? name : 'list';
  let publication;
  await page.exposeFunction('fanCardPublication', value => { publication = value; });
  await page.addInitScript(() => document.addEventListener('DOMContentLoaded', () => {
    const csrf = document.createElement('meta');
    Object.assign(csrf, { name: 'csrf-token', content: 'fixture' });
    document.head.append(csrf);
  }));
  await page.route('**/api/v1/**', route => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith('/conversation-subjects')) {
      if (state === 'opening') return undefined;
      // A final answer shows the same note as twelve seconds of failed reads.
      return FAN_CARDS[state] ? route.fulfill({ json: report(FAN_CARDS[state], publication, url.searchParams) })
        : route.fulfill({ status: 422, json: {} });
    }
    if (!url.pathname.endsWith('/evidence')) return route.fulfill({ status: 404, json: {} });
    const reference = route.request().postDataJSON();
    const { message_id, text, direction } = saved.get(reference.message_ref);
    return route.fulfill({ json: { reference, location: { conversation_id: CONVERSATION, message_id }, text, direction,
      checked_at: '2026-06-30T12:04:00.000Z', browser_span: reference.span } });
  });
}

/** Opens the invented fan with the messages of the drawings and shows the card. */
async function openFanCard(page) {
  await page.waitForFunction(() => window.__workspaceFixture);
  const history = [...saved.values()].filter(({ message_id }) => !message_id.startsWith('pottery'))
    .sort((a, b) => a.sent_at.localeCompare(b.sent_at) || a.message_id.localeCompare(b.message_id));
  await page.evaluate(async ({ conversationId, history }) => {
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
    // The latest message of the list is the one that the newest subject comes from.
    const newest = history.at(-1);
    const page = await getPage({ conversationId, limit: 50 });
    fixture.snapshot('populated', {
      window: { start: '', total: conversations.length, unread: conversations.filter(row => row.unread_count > 0).length, previous: null, next: null,
        generation: page.projection_generation, revision: page.read_revision, selected: null },
      conversations: conversations.map(row => row.conversation_id === conversationId
        ? { ...row, latest_message: { ...row.latest_message, message_id: newest.message_id } } : row),
    });
    fixture.messagePage({ ...page, items: [...page.items.slice(0, -1), newest] }, 'replace');
    startReadiness(() => {}, 'fixture');
    acceptReadiness({ binding: 'fixture', inbox: 'ready', findings: 'ready', analytics: 'ready' });
    const publication = { ...identity, account_ref: await expectedAccountRef(creatorAccountId) };
    await window.fanCardPublication(publication);
    analyticsStore.setState({ publication, publicationStatus: 'available' });
  }, { conversationId: CONVERSATION, history });
  if (page.viewportSize().width < 900) {
    await page.getByRole('list', { name: 'Conversation list' }).getByRole('button').first().click();
    await page.getByRole('button', { name: 'Fan', exact: true }).click();
  }
}

export const fanCard = page => page.getByRole('region', { name: 'What this fan raised', exact: true });
const words = value => page => fanCard(page).getByText(value, { exact: true });
const showInChat = page => fanCard(page).getByRole('button', { name: /^Show in chat/ });

/** Each picture of the card, with what is on screen when it is complete. */
export const FAN_CARD_SCREENS = {
  opening: page => fanCard(page).locator('.MuiSkeleton-root').last(),
  'reading-start': words('4 of 48 messages checked'),
  'reading-found': words('“Did you ever finish the full set?”'),
  list: words('“Did you ever finish the full set?”'),
  'first-time': words('“I just signed up for a pottery class!”'),
  few: words('“Did you ever finish the full set?”'),
  'long-names': page => fanCard(page).getByText(/^“I keep coming back/),
  nothing: words('Nothing raised yet'),
  trouble: words('The app keeps trying.'),
  detail: page => showInChat(page).nth(2),
  'detail-quiet': page => showInChat(page).nth(2),
  message: page => page.getByRole('button', { name: 'Latest messages', exact: true }),
};

/** Takes the steps that lead to a picture. */
export async function showFanCard(page, name) {
  await openFanCard(page);
  if (name === 'detail' || name === 'message') await fanCard(page).getByRole('button', { name: /Full set/i }).click();
  if (name === 'detail-quiet') await fanCard(page).getByRole('button', { name: /Garden/i }).click();
  if (name === 'message') await showInChat(page).nth(1).click();
}

/** The card keeps its words whole, its targets and the foot in view, and only numbers use the display font. */
export async function assertFanCard(page, name) {
  if (name === 'message') {
    const marked = page.locator('mark').filter({ visible: true }).and(page.getByText('full set', { exact: true })).first();
    assert(await marked.isVisible(), 'The message from the card must be in view');
    if (page.viewportSize().width < 900) return assert(await fanCard(page).isHidden(), 'A phone must show the messages');
  }
  // The shapes appear after a delay, and a picture taken before that has none.
  await fanCard(page).evaluate(node => Promise.allSettled(node.getAnimations({ subtree: true })
    .filter(animation => Number.isFinite(animation.effect.getComputedTiming().endTime)).map(animation => animation.finished)));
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
    return { broken, spill: scroll.scrollWidth - scroll.clientWidth, foot: foot ? box.bottom - foot.bottom : null,
      targets: [...node.querySelectorAll('button')].map(button => button.getBoundingClientRect().height),
      display: [...node.querySelectorAll('*')].filter(item => getComputedStyle(item).fontFamily.includes('Space Grotesk')).map(item => item.textContent) };
  });
  assert.deepEqual(card.broken, [], 'No word may break in the middle');
  assert.equal(card.spill, 0, 'The card must not scroll sideways');
  assert(card.targets.every(height => height >= 44), 'Every target must be at least 44 px high');
  assert(card.display.every(value => /^\d+$/.test(value)), 'Only numbers use the display font');
  assert.equal(card.foot === null, !name.startsWith('reading-'), 'Only the first reading shows how far it is');
  if (card.foot !== null) assert(card.foot > 0 && card.foot < 32, 'The count must stay at the foot of the card');
}
