import { act, cleanup, render, renderHook, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import enrollment from '../../shared/nlp/application/v1/fixtures/enrollment-view.json';
import snapshot from '../../shared/fixtures/protocol/v2/state.snapshot.json';
import { savedDataUrl } from '../shared-setup/saved-data-entry';
import { App } from '../src/App';
import { useAppRoutes } from '../src/routing/useAppRoutes';
import { bridgeTransportStore } from '../src/store/transportStore';
import { useUserStore } from '../src/store/userStore';
import { checkpointReads, programFixture } from './programFixture';
import { thread } from './questionFixture';

/*
 * The program pushes its state, so a page asks only after a user action, after a pushed change or after a failure.
 * This opens every page of the routes and lets time pass. A request that repeats all the same fails the page.
 * A new page is covered by its route. A read that it repeats because it failed here needs an answer in `answers`.
 */

const textAnalysis = 'The program does not push the state of text analysis, so its stores read it at every checkpoint.';
/** The only requests that may repeat, each with the reason. */
const exceptions: Record<string, string> = {
  ...checkpointReads,
  'invoke desktop_engine_acquisition_status': 'The desktop shell runs this download, and it cannot tell the page.',
  'POST /api/v1/saved-data/available': 'The stream of the session state pushes this answer without a session. The entry to saved data does not use it yet.',
  'GET /api/v1/nlp/execution/view': textAnalysis,
  'GET /api/v1/nlp/client-intents': textAnalysis,
  'GET /api/v1/nlp/license-reissue': textAnalysis,
  'GET /api/v1/nlp/previews/saved': textAnalysis,
};

const account = snapshot.payload.creator_account_id;
const [conversation] = snapshot.payload.conversations;
const engine = { operation_id: null as string | null, state: 'not_requested', installed: false, in_flight: false, cancel_requested: false,
  deadline_reached: false, progress_percent: null, reason: null, hresult: null };
const model = { configured: true, selected: null, failure: null, resume_granularity: 'verified_files_and_rehashed_prefix',
  acquisitions: [], available_profiles: [], profiles: [] };
const answers: Record<string, () => object> = {
  [`GET /api/v1/conversations/${conversation.conversation_id}/messages`]: () => ({ ...thread(), creator_account_id: account,
    conversation_id: conversation.conversation_id, projection: snapshot.payload.projection }),
  'GET /api/v1/companion/pins': () => ({ pins: [] }),
  'GET /api/v1/nlp/client-intents': () => ({ items: [], next_after: null }),
  'GET /api/v1/nlp/execution/view': () => ({ ...enrollment, current: { ...enrollment.current, creator_account_id: account } }),
  'GET /api/v1/nlp/license-reissue': () => ({ current: null }),
  'GET /api/v1/nlp/paid-insights': () => ({ schema_version: 'paid-insights-pilot.v1', profile_sha256: 'a'.repeat(64),
    can_process: true, can_preview: false, can_acquire_preview: false, can_purchase: false }),
  'GET /api/v1/nlp/previews/saved': () => ({ items: [], next_after: null }),
  'GET /api/v1/desktop/session': () => ({ role: 'desktop', stage: 'runtime', generation, csrf_token: 'A'.repeat(43) }),
  'POST /api/v1/saved-data/available': () => ({ available: true }),
  'POST /api/v1/saved-data/login/begin': () => ({ windows_hello: true }),
  'POST /api/v1/saved-data/login/windows-hello': () => ({ csrf_token: 'fixture', expires_in: 3600 }),
  'POST /api/v1/saved-data/view': () => ({ messages: [{ id: 'one', text: 'Saved message', sent_at: '' }], next: null, deletion_pending: false }),
};
const generation = '11111111-1111-4111-8111-111111111111';

useUserStore.getState().actions.setUserRole('creator-ceo');
const routes = renderHook(useAppRoutes).result.current.flatMap(({ index, path }) => index ? '/' : path === '*' ? [] : `/${path}`);
cleanup();
const pages = [...routes, `/inbox?conversation=${conversation.conversation_id}`, savedDataUrl];

const asked: string[] = [];
const repeated = new Set<string>();
let program: ReturnType<typeof programFixture>;
let saved: { stream: EventTarget; beat: ReturnType<typeof setInterval> } | undefined;

beforeEach(() => {
  useUserStore.setState(useUserStore.getInitialState(), true);
  vi.useFakeTimers();
  asked.length = 0;
  program = programFixture(account, 'workspace', { inbox: 'starting', findings: 'starting', analytics: 'starting' });
  program.conversations = [conversation];
  vi.stubGlobal('WebSocket', program.WebSocket);
  vi.stubGlobal('fetch', vi.fn(async (url: string | URL, init?: RequestInit) => {
    const name = `${init?.method ?? 'GET'} ${new URL(url, location.href).pathname}`;
    asked.push(name);
    if (name.endsWith('/saved-data/view') && program.stores.inbox !== 'ready') return Response.json({ detail: 'starting' }, { status: 503 });
    return answers[name] ? Response.json(answers[name]()) : new Response(null, { status: 404 });
  }));
  vi.stubGlobal('__TAURI__', { core: { invoke: async (command: string) => {
    asked.push(`invoke ${command}`);
    return command === 'desktop_engine_acquisition_status' ? engine : command === 'desktop_window';
  } } });
  vi.stubGlobal('EventSource', class extends EventTarget {
    constructor(path: string) {
      super();
      asked.push(`EventSource ${path}`);
      const access = () => { this.dispatchEvent(new MessageEvent('access', { data: `{"access":"available","revision":"${'a'.repeat(64)}"}` })); };
      saved = { stream: this, beat: setInterval(access, 15_000) };
      setTimeout(access);
    }
    close() { clearInterval(saved?.beat); }
  });
  document.body.insertAdjacentHTML('beforeend', `<script id="fastapi-config" type="application/json">${JSON.stringify({
    FASTAPI_WS_URL: '/ws/bridge', BRIDGE_AUTH_TICKET: 'fixture', BRIDGE_ROLE: 'creator', CREATOR_ID: account, BRIDGE_BINDING: 'workspace' })}</script>`);
});
afterEach(() => {
  cleanup();
  program.stop();
  Object.assign(engine, { operation_id: null, state: 'not_requested', in_flight: false });
  document.getElementById('fastapi-config')?.remove();
  sessionStorage.removeItem('desktop-presentation');
  bridgeTransportStore.reset();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const advance = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

/** Let what an action or a push causes end, and then let a minute pass in which nothing happens. */
async function nothingRepeats(during: string) {
  await advance(6000);
  asked.length = 0;
  await advance(60_000);
  asked.forEach(name => repeated.add(name));
  expect([...new Set(asked)].filter(name => !(name in exceptions)), `asked again and again during ${during}`).toEqual([]);
}

it.each(pages)('%s asks nothing again and again', async page => {
  if (page === savedDataUrl) sessionStorage.setItem('desktop-presentation', generation);
  window.history.replaceState(null, '', page);
  render(<App />);
  await act(() => vi.dynamicImportSettled());
  await nothingRepeats('a start');

  await act(async () => {
    program.push({ inbox: 'ready', findings: 'ready', analytics: 'ready' });
    saved?.stream.dispatchEvent(new MessageEvent('stores', { data: '{}' }));
  });
  await nothingRepeats('normal use');
  if (page.startsWith('/inbox') || page === savedDataUrl) expect(screen.getAllByText(/Alex|Saved message/)).toBeTruthy();

  Object.assign(engine, { operation_id: 'a'.repeat(32), state: 'acquiring', in_flight: true });
  for (const tab of [null, ...screen.queryAllByRole('tab')]) {
    act(() => tab?.click());
    await advance(1000);
    act(() => program.progress('model', model));
    await nothingRepeats(tab ? `a download on the tab ${tab.textContent}` : 'a download');
  }
  expect(program.sockets).toHaveLength(page === savedDataUrl ? 0 : 1);
}, 60_000);

it('every exception still repeats somewhere', () => {
  expect(Object.keys(exceptions).filter(name => !repeated.has(name))).toEqual([]);
});
