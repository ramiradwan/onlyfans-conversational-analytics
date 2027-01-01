import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import snapshot from '../../shared/fixtures/protocol/v2/state.snapshot.json';
import enrollment from '../../shared/nlp/application/v1/fixtures/enrollment-view.json';
import { App } from '../src/App';
import { readiness } from '../src/services/startupReadiness';
import { bridgeTransportStore } from '../src/store/transportStore';
import { useUserStore } from '../src/store/userStore';
import { programFixture } from './programFixture';
import { thread } from './questionFixture';

const account = snapshot.payload.creator_account_id;
const [alex] = snapshot.payload.conversations;
const robin = { ...alex, conversation_id: 'chat-2', platform_user_id: 'fan-2', display_name: 'Robin',
  latest_message: { ...alex.latest_message, message_id: 'message-2', text: 'Good evening' } };
const OPENING = 'Opening your inbox…';
let program: ReturnType<typeof programFixture>;
/** The messages of a conversation as the program would read them now, or a refusal. */
let messages: Record<string, string[]>;
let failing = false;
let slow = 0;

function pageOf(conversation: string) {
  return { ...thread(), creator_account_id: account, conversation_id: conversation, projection: { ...snapshot.payload.projection, ...program.listing.projection },
    items: messages[conversation].map((text, index) => ({ ...thread().items[0], message_id: `${conversation}-${index}`, text })) };
}

beforeEach(() => {
  useUserStore.setState(useUserStore.getInitialState(), true);
  vi.useFakeTimers();
  slow = 0;
  failing = false;
  messages = { 'chat-1': ['Alex says one', 'Alex says two'], 'chat-2': ['Robin says one'] };
  program = programFixture(account, 'workspace', { inbox: 'ready', findings: 'ready', analytics: 'ready', removals: 0 });
  program.conversations = [alex, robin];
  vi.stubGlobal('WebSocket', program.WebSocket);
  vi.stubGlobal('fetch', vi.fn(async (url: string | URL, init?: RequestInit) => {
    const { pathname } = new URL(url, location.href);
    const conversation = /conversations\/([^/]+)\/messages$/.exec(pathname)?.[1];
    if (conversation) {
      const read = failing ? null : pageOf(conversation);
      if (slow) await new Promise(done => setTimeout(done, slow));
      return read ? Response.json(read) : Response.json({ detail: 'Unavailable' }, { status: 500 });
    }
    if (pathname === '/api/v1/startup/readiness') return init?.method === 'HEAD'
      ? new Response(null, { status: 204, headers: { 'X-Bridge-Binding': 'workspace' } })
      : Response.json({ ...program.stores }, { headers: { 'X-Bridge-Binding': 'workspace' } });
    if (pathname === '/api/v1/nlp/execution/view') return Response.json({ ...enrollment, current: { ...enrollment.current, creator_account_id: account } });
    return new Response(null, { status: 404 });
  }));
  document.body.insertAdjacentHTML('beforeend', `<script id="fastapi-config" type="application/json">${JSON.stringify({
    FASTAPI_WS_URL: '/ws/bridge', BRIDGE_AUTH_TICKET: 'fixture', BRIDGE_ROLE: 'creator', CREATOR_ID: account, BRIDGE_BINDING: 'workspace' })}</script>`);
});
afterEach(() => {
  cleanup();
  program.stop();
  document.getElementById('fastapi-config')?.remove();
  bridgeTransportStore.reset();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});
const advance = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

/** What can be read on the page, by sight or by its name. */
function readable(text: RegExp) {
  return [...document.body.querySelectorAll('*')].filter(element => {
    const own = [...element.childNodes].filter(node => node.nodeType === Node.TEXT_NODE).map(node => node.textContent).join('');
    if (element.tagName === 'SCRIPT' || !text.test(own) && !text.test(element.getAttribute('aria-label') ?? '')) return false;
    if (getComputedStyle(element).visibility === 'hidden') return false;
    for (let node: Element | null = element; node; node = node.parentElement) if (getComputedStyle(node).display === 'none') return false;
    return true;
  }).length;
}
const bubbles = () => [...document.querySelectorAll('[role=article]')];
const visible = (elements: Element[]) => elements.filter(element => getComputedStyle(element).visibility === 'visible').length;
const row = (name: string | RegExp) => screen.getByRole('button', { name });

async function visit(path: string) {
  useUserStore.getState().actions.setUserRole('creator-ceo');
  window.history.replaceState(null, '', path);
  render(<App />);
  await act(() => vi.dynamicImportSettled());
  await advance(3000);
}

async function open(conversation = 'chat-1') {
  await visit(`/inbox?conversation=${conversation}`);
  expect([readable(/Hello|Alex/), readable(/Good evening|Robin/), readable(/ says /)].every(Boolean)).toBe(true);
}

/** A removal of one message of the first conversation, or of the conversation. The program reads both without the text by then. */
function remove(what: 'message' | 'conversation' = 'message') {
  const changed = { canonical_revision: 12, projected_revision: 12 };
  if (what === 'message') {
    messages['chat-1'] = ['Alex says two'];
    program.conversations = [{ ...alex, latest_message: { ...alex.latest_message, message_id: 'message-0', text: 'Earlier words' } }, robin];
  } else program.conversations = [robin];
  program.listing = { view_revision: 43, projection: { ...snapshot.payload.projection, ...changed } };
  return { removals: 1, removed: { 'chat-1': 1 } };
}

it.each(['a deletion', 'an expiry'])('shows the rows and messages from before %s at no moment', async kind => {
  await open();
  slow = 8000;
  const removal = remove();
  const held = bubbles();
  if (kind === 'a deletion') {
    await act(async () => program.push({ inbox: 'starting', findings: 'starting', ...removal }));
    expect([readable(/Hello|Alex/), readable(/Good evening/), readable(/ says /), readable(RegExp(OPENING))]).toEqual([0, 0, 0, 1]);
  }
  await act(async () => program.push({ inbox: 'ready', findings: 'starting', ...removal }));
  // The other row and the new one are there at once. The messages are read again.
  expect([readable(/Hello/), readable(/Earlier words/), readable(/Good evening/), readable(/ says /)]).toEqual([0, 1, 1, 0]);
  for (let waited = 250; waited < 7500; waited += 250) {
    await advance(250);
    expect([readable(/ says /), readable(/Loading messages/)]).toEqual([0, waited < 2000 ? 0 : 1]);
    // The bubbles hold the place of the reader.
    expect(bubbles()).toEqual(held);
    expect(visible(held)).toBe(2);
  }
  // An inbox that starts again shows no bubbles either.
  await act(async () => program.push({ inbox: 'starting' }));
  expect([visible(held), readable(/Loading messages/)]).toEqual([0, 0]);
  await act(async () => program.push({ inbox: 'ready' }));
  expect(visible(held)).toBe(2);
  await advance(2000);
  expect(readable(/Loading messages/)).toBe(0);
  expect([readable(/Alex says one/), readable(/Alex says two/)]).toEqual([0, 1]);
});

it.each([true, false])('empties only what a removal touched while its list is late, with the names known: %s', async named => {
  await open();
  const focused = row(/Conversation with Alex/);
  act(() => focused.focus());
  const held = bubbles();
  const removal = remove();
  Object.assign(program.stores, { findings: 'starting', ...removal, ...(!named && { removed: undefined }) });
  await act(async () => program.state());
  for (let waited = 0; waited < 12_000; waited += 500) {
    expect([readable(/Hello/), readable(/ says /), readable(/Good evening/), readable(RegExp(OPENING))]).toEqual([0, 0, named ? 1 : 0, 0]);
    expect(readable(/^Loading messages…$/)).toBe(waited < 2000 ? 1 : 2);
    expect([focused.getAttribute('aria-label'), document.activeElement]).toEqual(['Loading messages…', focused]);
    expect(bubbles()).toEqual(held);
    await advance(500);
  }
  await act(async () => program.list());
  await advance(500);
  expect([readable(/Hello/), readable(/Earlier words/), readable(/Good evening/), readable(/Alex says one/), readable(/Alex says two/)])
    .toEqual([0, 1, 1, 0, 1]);
  expect([row(/Conversation with Alex/), document.activeElement]).toEqual([focused, focused]);
});

it('takes no state from before the last list', async () => {
  await open('chat-2');
  const earlier = { ...program.stores };
  Object.assign(program.stores, { findings: 'starting', ...remove() });
  await act(async () => program.list());
  const now = { ...program.stores };
  program.stores = earlier;
  await act(async () => program.state());
  expect(readiness()).toMatchObject({ removals: 1, findings: 'starting' });
  program.stores = now;
  await act(async () => program.push({ findings: 'ready' }));
  expect(readiness()).toMatchObject({ removals: 1, findings: 'ready' });
});

it.each([['refuses', 0], ['refuses', 1], ['cannot parse', 0], ['cannot parse', 1]])('hides what a list removed that the page %s, when the next has the names after %i removals', async (kind, since) => {
  await open();
  const removal = remove();
  const { conversations, listing } = program;
  if (kind === 'refuses') program.conversations = [robin, robin];
  else program.listing = { ...listing, view_revision: -1 };
  Object.assign(program.stores, { findings: 'starting', ...removal });
  // The page takes the removals from a list that it refuses, which can come before its state.
  await act(async () => kind === 'refuses' ? program.list() : program.push());
  expect(program.sent().at(-1).payload.reason).toBe('invalid_delta');
  expect([readable(/Hello/), readable(/ says /)]).toEqual([0, 0]);
  Object.assign(program, { conversations, listing });
  slow = 5000;
  // The program sends this one before it reads the request for the first.
  await act(async () => program.push({ removals: 2, removed_since: since, removed: { ...(!since && removal.removed), 'chat-2': 2 } }));
  for (let waited = 0; waited < 4500; waited += 250) {
    expect([readable(/Earlier words/), readable(/ says /)]).toEqual([1, 0]);
    await advance(250);
  }
  await advance(1000);
  expect([readable(/Alex says one/), readable(/Alex says two/)]).toEqual([0, 1]);
});

it('shows the conversations on the dashboard only while the inbox is open', async () => {
  await visit('/');
  expect([readable(/Hello/), readable(/Good evening/)]).toEqual([1, 1]);
  const removal = remove();
  await act(async () => program.push({ inbox: 'starting', findings: 'starting', ...removal }));
  expect([readable(/Hello|Alex/), readable(/Good evening|Robin/)]).toEqual([0, 0]);
  // The state goes before the list, which can take a while.
  program.stores.inbox = 'ready';
  await act(async () => program.state());
  expect([readable(/Hello|Alex/), readable(/Good evening/), readable(/Robin/)]).toEqual([0, 1, 1]);
  await act(async () => program.list());
  expect([readable(/Hello/), readable(/Earlier words/), readable(/Good evening/)]).toEqual([0, 1, 1]);
});

it('counts the unread conversations in the navigation only while the inbox is open', async () => {
  await open();
  // A narrow window has the drawer with the labels, a wide one the rail.
  fireEvent.click(row('Open navigation'));
  await advance(500);
  const counts = () => screen.getAllByRole('link', { name: 'Inbox', hidden: true }).map(link =>
    [link.textContent!.replace('Inbox', ''), document.getElementById(link.getAttribute('aria-describedby') ?? '')?.textContent]);
  expect(counts()).toEqual([['2', '2 unread conversations'], ['2', '2 unread conversations']]);
  await act(async () => program.push({ inbox: 'starting', findings: 'starting', ...remove('conversation') }));
  expect(counts()).toEqual([['', undefined], ['', undefined]]);
  await act(async () => program.push({ inbox: 'ready' }));
  expect(counts()).toEqual([['1', '1 unread conversation'], ['1', '1 unread conversation']]);
});

it('shows nothing from before a removal when the messages cannot be read', async () => {
  await open();
  failing = true;
  slow = 1000;
  await act(async () => program.push({ findings: 'starting', ...remove() }));
  for (let waited = 0; waited < 13_000; waited += 250) {
    expect(readable(/ says /)).toBe(0);
    await advance(250);
  }
  expect(screen.getByRole('button', { name: 'Messages couldn’t load. Show details' })).toBeTruthy();
  // The line in place of the messages is the only one that says so.
  expect(readable(/history is unavailable/)).toBe(0);
  failing = false;
  // The read after the longest pause comes by itself.
  await advance(31_100);
  expect([readable(/Alex says one/), readable(/Alex says two/)]).toEqual([0, 1]);
});

it('keeps the focus on a row without its text', async () => {
  await open();
  const focused = row(/Conversation with Robin/);
  act(() => focused.focus());
  await act(async () => program.push({ inbox: 'starting', findings: 'starting', ...remove() }));
  for (let waited = 0; waited < 6000; waited += 500) {
    expect([readable(/Hello|Alex/), readable(/Good evening|Robin/), readable(/ says /)]).toEqual([0, 0, 0]);
    expect(document.activeElement).toBe(focused);
    expect(getComputedStyle(focused).visibility).toBe('visible');
    expect(focused.getAttribute('aria-label')).toBe(OPENING);
    await advance(500);
  }
  await act(async () => program.push({ inbox: 'ready' }));
  expect(document.activeElement).toBe(focused);
  expect(focused.getAttribute('aria-label')).toBe('Conversation with Robin, 1 unread message');
  expect([readable(/Hello/), readable(/Good evening/)]).toEqual([0, 1]);
});

it('empties only the found rows of conversations that lost messages, until the search is answered again', async () => {
  await open();
  const asked = () => program.sent().findLast(({ type }) => type === 'inbox.search');
  const answer = (items: object[]) => act(async () => program.receive('inbox.result',
    { creator_account_id: account, items, more: false, total: items.length }, asked().message_id));
  const field = screen.getByRole('textbox');
  fireEvent.change(field, { target: { value: 'e' } });
  await advance(1000);
  await answer([alex, robin]);
  expect([readable(/Hello/), readable(/Good evening/)]).toEqual([1, 1]);
  const focused = row(/Conversation with Alex/);
  act(() => focused.focus());
  const before = asked().message_id;
  // New results change nothing about the messages, and nothing asks for the search again.
  await act(async () => program.push({ findings: 'starting' }));
  expect([asked().message_id, readable(/Hello/), readable(/Good evening/)]).toEqual([before, 1, 1]);
  await act(async () => program.push(remove()));
  for (let waited = 0; waited < 6000; waited += 500) {
    expect([readable(/Hello/), readable(/Good evening/)]).toEqual([0, 1]);
    expect(document.activeElement).toBe(focused);
    expect(focused.getAttribute('aria-label')).toBe('Searching…');
    await advance(500);
  }
  expect(asked().message_id).not.toBe(before);
  await answer(program.conversations);
  expect([readable(/Hello/), readable(/Earlier words/), readable(/Good evening/)]).toEqual([0, 1, 1]);
  expect(document.activeElement).toBe(focused);
  expect((field as HTMLInputElement).value).toBe('e');
  // Without names, every conversation can have lost messages.
  await act(async () => program.push({ removals: 2, removed: undefined }));
  expect([readable(/Earlier words/), readable(/Good evening/)]).toEqual([0, 0]);
});

it('leaves a reader of another conversation where they are', async () => {
  await open('chat-2');
  const list = document.querySelector('[data-message-id="chat-2-0"]')!;
  const field = screen.getByRole('textbox');
  act(() => field.focus());
  slow = 5000;
  // Names that reach back to the last list are enough, also for messages that it left as they were.
  for (const removals of [1, 2]) await act(async () => program.push({ removals, removed_since: removals - 1, removed: { 'chat-1': removals } }));
  expect(readable(/Robin says one/)).toBe(1);
  await act(async () => program.push({ findings: 'starting', ...remove(), removals: 3, removed_since: 2, removed: { 'chat-1': 3 } }));
  for (let waited = 0; waited < 5500; waited += 250) {
    expect([readable(/Hello/), readable(/Good evening/), readable(/Robin says one/), readable(/Loading messages/)]).toEqual([0, 1, 1, 0]);
    await advance(250);
  }
  expect(document.querySelector('[data-message-id="chat-2-0"]')).toBe(list);
  expect(document.activeElement).toBe(field);
  expect(row(/Conversation with Robin/).getAttribute('aria-current')).toBe('true');
});

it('does not cache a read that a removal overtook', async () => {
  await open('chat-2');
  slow = 2000;
  fireEvent.click(row(/Conversation with Alex/));
  await advance(500);
  program.listing = {};
  messages['chat-1'] = ['Alex says two'];
  await act(async () => program.push({ findings: 'starting', removals: 1, removed: { 'chat-1': 1 } }));
  for (let waited = 0; waited < 6000; waited += 250) {
    await advance(250);
    expect(readable(/Alex says one/)).toBe(0);
  }
  expect(readable(/Alex says two/)).toBe(1);
});

const listed = () => program.socket().readyState === 1 && Boolean(program.socket().listed);

it.each([0, 1])('keeps the text of a page that was disconnected during %i removals until it is told of one', async removals => {
  await open();
  program.running = false;
  slow = 2000;
  act(() => program.drop());
  await advance(1000);
  expect([readable(/Hello/), readable(/Alex says one/)]).toEqual([1, 1]);
  if (removals) Object.assign(program.stores, remove());
  program.running = true;
  for (let waited = 0; waited < 10_000 && !listed(); waited += 100) {
    expect(readable(/Good evening/)).toBe(1);
    await advance(100);
  }
  expect([readable(/Hello/), readable(/Alex says one/)]).toEqual(removals ? [0, 0] : [1, 1]);
  await advance(5000);
  expect([readable(/Hello/), readable(/Alex says one/), readable(/Alex says two/)]).toEqual(removals ? [0, 0, 1] : [1, 1, 1]);
});

it('keeps the messages of another conversation when the connection was lost during a removal', async () => {
  await open('chat-2');
  program.running = false;
  slow = 5000;
  act(() => program.drop());
  await advance(1000);
  Object.assign(program.stores, remove());
  program.running = true;
  for (let waited = 0; waited < 10_000 && !listed(); waited += 100) await advance(100);
  expect(listed()).toBe(true);
  for (let waited = 0; waited < 5500; waited += 250) {
    expect([readable(/Hello/), readable(/Earlier words/), readable(/Robin says one/)]).toEqual([0, 1, 1]);
    await advance(250);
  }
});

/** Numbers from 0 to 1 that a seed repeats. */
function random(seed: number) {
  return () => {
    seed = seed + 0x6D2B79F5 | 0;
    let value = Math.imul(seed ^ seed >>> 15, seed | 1);
    value ^= value + Math.imul(value ^ value >>> 7, value | 61);
    return ((value ^ value >>> 14) >>> 0) / 2 ** 32;
  };
}

it.each([4, 28])('shows nothing removed through mixed removals, reads, lost connections and searches, seed %i', async seed => {
  const next = random(seed);
  const pick = <T,>(items: readonly T[]) => items[Math.floor(next() * items.length)];
  const chats = ['chat-1', 'chat-2', 'chat-3'];
  const gone: { text: string; count: number }[] = [];
  const last: Record<string, number> = {};
  const steps: string[] = [];
  let revision = 11;
  let told = 0;
  let answered = 0;
  messages = Object.fromEntries(chats.map(chat => [chat, [1, 2, 3, 4].map(index => `${chat} word ${index}.`)]));
  const left = () => chats.filter(chat => messages[chat].length);
  const read = () => {
    program.conversations = left().map(chat => ({ ...alex, conversation_id: chat, platform_user_id: chat, display_name: 'Fan of ' + chat,
      latest_message: { ...alex.latest_message, message_id: 'last-' + messages[chat].at(-1), text: messages[chat].at(-1)! } }));
    program.listing = { view_revision: revision, projection: { ...snapshot.payload.projection, canonical_revision: revision, projected_revision: revision } };
  };
  const connected = () => program.socket().readyState === 1;
  /** No text is on the page from before a removal that a frame told of. */
  const check = () => {
    if (connected()) told = Math.max(told, program.stores.removals!);
    const texts = gone.filter(({ count }) => count <= told).map(({ text }) => text.replace('.', '\\.'));
    if (texts.length) expect(readable(RegExp(texts.join('|'))), steps.join('\n')).toBe(0);
  };
  const removal = () => {
    const chat = pick(left());
    const removals = program.stores.removals! + 1;
    const taken = next() < 0.2 ? messages[chat].splice(0) : messages[chat].splice(Math.floor(next() * messages[chat].length), 1);
    gone.push(...taken.map(text => ({ text, count: removals })));
    last[chat] = removals;
    const removed_since = next() < 0.6 ? 0 : Math.floor(next() * (removals + 1));
    if (next() < 0.5) revision++;
    read();
    return { findings: 'starting', removals, removed_since, removed: Object.fromEntries(Object.entries(last).filter(([, count]) => count > removed_since)) };
  };
  const wait = async (time: number) => {
    for (; time > 0; time -= 250) {
      await advance(250);
      const search = connected() && program.sent().findLast(({ type }) => type === 'inbox.search');
      if (search && search.payload.query && search.message_id !== answered && next() < 0.5) {
        answered = search.message_id;
        await act(async () => program.receive('inbox.result', { creator_account_id: account, items: program.conversations, more: false,
          total: program.conversations.length }, search.message_id));
      }
      check();
    }
  };
  const rows = () => screen.queryAllByRole('button', { name: /^Conversation with Fan/ });
  const actions: Record<string, () => unknown> = {
    'an expiry': () => program.push(removal()),
    'a deletion': () => program.push({ inbox: 'starting', ...removal() }),
    'a removal whose list is late': () => { Object.assign(program.stores, removal()); if (connected()) program.state(); },
    'a removal whose list comes first': () => {
      Object.assign(program.stores, removal());
      if (connected() && program.stores.inbox === 'ready') program.list();
    },
    'a removal whose list the page refuses': () => {
      Object.assign(program.stores, removal());
      program.conversations.push(...program.conversations);
      program.push();
      read();
    },
    'an open inbox': () => program.push({ inbox: 'ready' }),
    'a list': () => { revision++; read(); if (connected() && program.stores.inbox === 'ready') program.list(); },
    'ready results': () => program.push({ findings: 'ready' }),
    'a lost connection': () => { program.running = false; if (connected()) program.drop(); },
    'a connection': () => { program.running = true; },
    'other reads': () => { slow = pick([0, 300, 1500, 4000]); failing = next() < 0.2; },
    'another conversation': () => { if (rows().length) fireEvent.click(pick(rows())); },
    'a focused row': () => { if (rows().length) pick(rows()).focus(); },
    'a search': () => {
      const field = screen.queryByRole<HTMLInputElement>('textbox');
      if (field) fireEvent.change(field, { target: { value: field.value ? '' : 'Fan' } });
    },
  };
  read();
  await visit('/inbox?conversation=chat-1');
  expect(readable(/ word /)).toBe(7);
  for (let step = 0; step < 16; step++) {
    const name = pick(Object.keys(actions).filter(action => !/remov|expiry|deletion/.test(action) || left().length > 1));
    steps.push(name);
    await act(async () => { actions[name](); });
    check();
    await wait(pick([0, 250, 500, 1000, 2500]));
  }
  // Everything that is left comes back.
  Object.assign(program, { running: true });
  Object.assign(program.stores, { inbox: 'ready', findings: 'ready' });
  slow = 0;
  failing = false;
  for (let waited = 0; waited < 10_000 && !connected(); waited += 250) await wait(250);
  await act(async () => { actions['a list'](); });
  const chat = new URLSearchParams(location.search).get('conversation');
  const missing = () => left().flatMap(id => id === chat ? messages[id] : messages[id].slice(-1)).filter(text => !readable(RegExp(text.replace('.', '\\.'))));
  for (let waited = 0; waited < 12_000 && missing().length; waited += 250) await wait(250);
  expect(missing(), steps.join('\n')).toEqual([]);
});
