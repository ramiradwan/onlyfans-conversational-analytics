import { describe, it, expect, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { payload, observation, id } from '../../extension/test-fixtures/browser-task.mjs';
import { connectExtension, reattachExtension } from '../browser-tasks/extension.js';
import { BrowserTaskClient, CLOSE_RETRY_MS } from '../browser-tasks/client.js';
import { readBrowserTaskEvents } from '../browser-tasks/events.js';

const event = () => { const listeners = []; return { listeners, addListener: fn => listeners.push(fn), emit: value => listeners.forEach(fn => fn(value)) }; };
const session = () => ({ role: 'browser_task', generation: id(4), task_id: id(1), journey_id: id(2), csrf_token: 'A'.repeat(43) });
const authenticationPayload = () => {
  const value = payload(); value.task.purpose = 'browser.authentication'; value.creator_account_id = 'synthetic-creator';
  value.ceremony = { entry_url: 'https://provider.example/onboarding/browser-ceremonies/' + 'A'.repeat(43),
    ceremony_id: '0199b234-5678-7000-8000-000000000002', attempt_id: 'A'.repeat(43),
    completion: { mode: 'extension-auth-flow', return_uri: `https://${value.extension_id}.chromiumapp.org/browser-ceremony/v1/complete` },
    expires_at: new Date(Date.now() + 30000).toISOString() };
  return value;
};

// A controllable helper stream: open it, push frames, or drop it.
// With `initial`, it frames the current state on connect, as Brain's stream does.
function stream({ initial = false } = {}) {
  const state = { opened: 0, frame: null, drop: null };
  const events = vi.fn(({ open, frame, signal }) => new Promise((resolve, reject) => {
    state.opened++; state.frame = frame; state.drop = () => reject(Error('lost'));
    signal.addEventListener('abort', () => resolve(), { once: true });
    open();
    if (initial) queueMicrotask(() => frame({ type: 'task', task_id: id(1), admission_generation: id(4), state: 'pending' }));
  }));
  return { state, events };
}

function helper({ value = authenticationPayload(), link = {}, respond = () => null, events } = {}) {
  const received = [], posts = [];
  let completed = false, publish;
  const request = vi.fn(async (path, options = {}) => {
    if (options.method === 'POST') posts.push([path.split('/').at(-1), JSON.parse(options.body)]);
    const custom = respond(path, options);
    if (custom) return custom;
    const body = path.endsWith('/session') ? session()
      : path.endsWith('/payload') ? (completed ? { ...value, task: { ...value.task, state: 'completed' },
        ceremony: value.task.purpose === 'browser.authentication' ? null : value.ceremony } : value)
        : { state: 'recorded' };
    return { ok: true, status: 200, text: async () => JSON.stringify(body) };
  });
  const finish = vi.fn(async () => true), close = vi.fn(), end = vi.fn(() => true), focus = vi.fn(async () => true);
  const reattach = vi.fn(async () => true);
  const client = new BrowserTaskClient({ generation: id(4), request, reattach, events: events ?? stream().events,
    receive: next => received.push(next),
    connect: ({ receive }) => { publish = receive; return { finish, close, end, focus, ...link }; } });
  return { client, request, received, posts, finish, close, end, focus, reattach, value,
    publish: next => publish(next), complete: () => { completed = true; },
    reads: () => request.mock.calls.filter(([path]) => path.endsWith('/payload')).length };
}
const frame = (state = 'completed') => ({ type: 'task', task_id: id(1), admission_generation: id(4), state });

describe('helper stream', () => {
  it('finishes a completed task only after its payload read confirms the frame', async () => {
    const s = stream(), h = helper({ events: s.events });
    try {
      await h.client.start();
      s.state.frame(frame('accepted')); await h.client.serial;
      expect(h.finish).not.toHaveBeenCalled();
      s.state.frame(frame('completed')); await h.client.serial;
      expect(h.finish).not.toHaveBeenCalled();
      expect(h.received.at(-1).state).not.toBe('task_completed');
      h.complete();
      const before = h.reads();
      s.state.frame(frame('completed')); await h.client.serial;
      expect(h.reads() - before).toBe(1);
      expect(h.received.at(-1).state).toBe('task_completed');
      expect(h.finish).toHaveBeenCalledOnce();
    } finally { h.client.stop(); }
  });

  it('reads its payload while its session read is still pending', async () => {
    let release;
    const held = new Promise(resolve => { release = resolve; });
    const h = helper({ respond: path => path.endsWith('/session')
      ? held.then(() => ({ ok: true, status: 200, text: async () => JSON.stringify(session()) })) : null });
    try {
      const started = h.client.start();
      await vi.waitFor(() => expect(h.request.mock.calls.map(([path]) => path.split('/').at(-1))).toEqual(['session', 'payload']));
      release(); await started;
      expect(h.client.payload).toEqual(h.value);
    } finally { h.client.stop(); }
  });

  it('records when a desktop-opened sign-in helper read its payload and asked for its waiting window', async () => {
    const signIn = authenticationPayload();
    const preparing = { ...signIn, ceremony: null, task: { ...signIn.task, state: 'pending' } };
    let reads = 0;
    const posts = [];
    const request = vi.fn(async (path, options = {}) => {
      if (options.method === 'POST') posts.push([path.split('/').at(-1), JSON.parse(options.body)]);
      const body = path.endsWith('/session') ? session() : path.endsWith('/payload') ? (++reads === 1 ? preparing : signIn) : {};
      return { ok: true, status: 200, text: async () => JSON.stringify(body) };
    });
    const client = new BrowserTaskClient({ generation: id(4), request, nativeLaunch: true, wait: () => ({ close() {} }),
      receive() {}, events: stream({ initial: true }).events, connect: () => ({ close() {}, finish: async () => true, end: () => true }) });
    try {
      await client.start();
      const marks = posts.filter(([path, body]) => path === 'timing' && !body.marks).map(([, body]) => body);
      expect(marks.map(value => value.phase)).toEqual(['session-get', 'payload-get', 'payload', 'waiting']);
      // A first read's mark is its own round trip, never longer than the time from navigation start.
      expect(marks[0].elapsed_ms).toBeLessThanOrEqual(marks[2].elapsed_ms);
      expect(marks[1].elapsed_ms).toBeLessThanOrEqual(marks[2].elapsed_ms);
      for (const value of marks) expect(Object.keys(value).sort()).toEqual(['elapsed_ms', 'operation', 'phase', 'status']);
    } finally { client.stop(); }
  });

  it('waits for its stream while its sign-in is prepared and reads once when a frame arrives', async () => {
    vi.useFakeTimers();
    const signIn = authenticationPayload();
    const preparing = { ...signIn, ceremony: null, task: { ...signIn.task, state: 'pending' } };
    let ready = false;
    const s = stream();
    const h = helper({ events: s.events, value: signIn,
      respond: path => path.endsWith('/payload') && !ready
        ? { ok: true, status: 200, text: async () => JSON.stringify(preparing) } : null });
    try {
      const started = h.client.start();
      await vi.waitFor(() => expect(s.state.opened).toBe(1));
      const before = h.reads();
      await vi.advanceTimersByTimeAsync(15000 - 1000);
      expect(h.reads()).toBe(before);
      ready = true;
      s.state.frame(frame('pending'));
      await started;
      expect(h.reads()).toBe(before + 1);
      expect(h.client.payload).toEqual(signIn);
      expect(s.state.opened).toBe(1);
    } finally { h.client.stop(); vi.useRealTimers(); }
  });

  it('keeps a frame that arrives during a preparing read for the next wait', async () => {
    const signIn = authenticationPayload();
    const preparing = { ...signIn, ceremony: null, task: { ...signIn.task, state: 'pending' } };
    const s = stream();
    let reads = 0, release;
    const held = new Promise(resolve => { release = resolve; });
    const h = helper({ events: s.events, value: signIn, respond: path => {
      if (!path.endsWith('/payload')) return null;
      reads++;
      const body = reads <= 2 ? preparing : signIn;
      return (reads === 2 ? held : Promise.resolve()).then(() => ({ ok: true, status: 200, text: async () => JSON.stringify(body) }));
    } });
    try {
      const started = h.client.start();
      await vi.waitFor(() => expect(s.state.opened).toBe(1));
      s.state.frame(frame('pending'));
      await vi.waitFor(() => expect(reads).toBe(2));
      s.state.frame(frame('pending'));
      release();
      await started;
      expect(reads).toBe(3);
      expect(h.client.payload).toEqual(signIn);
    } finally { h.client.stop(); }
  });

  it('bounds preparing reads while a stream is down', async () => {
    vi.useFakeTimers();
    const signIn = authenticationPayload();
    const preparing = { ...signIn, ceremony: null, task: { ...signIn.task, state: 'pending' } };
    const events = vi.fn(async () => { throw Error('stream_unavailable'); });
    const h = helper({ events, value: signIn,
      respond: path => path.endsWith('/payload') ? { ok: true, status: 200, text: async () => JSON.stringify(preparing) } : null });
    try {
      void h.client.start();
      await vi.advanceTimersByTimeAsync(0);
      const before = h.reads();
      await vi.advanceTimersByTimeAsync(1000);
      expect(h.reads() - before).toBe(2);
    } finally { h.client.stop(); vi.useRealTimers(); }
  });

  it('ignores a frame for another task', async () => {
    const s = stream(), h = helper({ events: s.events });
    try {
      await h.client.start(); h.complete();
      const before = h.reads();
      s.state.frame({ ...frame(), task_id: id(99) }); await h.client.serial;
      expect(h.reads()).toBe(before);
      expect(h.finish).not.toHaveBeenCalled();
    } finally { h.client.stop(); }
  });

  it('uses only the server checkpoint while healthy and falls back when it drops', async () => {
    vi.useFakeTimers();
    const s = stream(), h = helper({ events: s.events });
    try {
      await h.client.start();
      let before = h.reads();
      await vi.advanceTimersByTimeAsync(15000 - 100);
      expect(h.reads()).toBe(before);
      await vi.advanceTimersByTimeAsync(100);
      expect(h.reads()).toBe(before);
      s.state.frame(frame('accepted')); await h.client.serial;
      expect(h.reads() - before).toBe(1);
      s.state.drop(); await vi.advanceTimersByTimeAsync(0);
      before = h.reads();
      await vi.advanceTimersByTimeAsync(500);
      expect(h.reads() - before).toBe(1);
      // It reconnects after one second, and the safety interval returns.
      await vi.advanceTimersByTimeAsync(1000);
      expect(s.state.opened).toBe(2);
      before = h.reads();
      await vi.advanceTimersByTimeAsync(5000);
      expect(h.reads()).toBe(before);
    } finally { h.client.stop(); vi.useRealTimers(); }
  });

  it('recovers status immediately on a pushed invalidation without restarting the task', async () => {
    vi.useFakeTimers();
    const s = stream();
    let unavailable = false;
    const authenticate = vi.fn();
    const h = helper({ events: s.events, link: { authenticate }, respond: path =>
      unavailable && path.endsWith('/payload') ? { ok: false, status: 503 } : null });
    try {
      await h.client.start();
      h.publish({ state: 'auth_idle' });
      unavailable = true;
      s.state.frame(frame('accepted')); await h.client.serial;
      expect(h.received.at(-1).state).toBe('status_reconnecting');
      const before = h.reads();
      unavailable = false;
      s.state.frame(frame('outcome_unknown')); await h.client.serial;
      expect(h.reads() - before).toBe(1);
      expect(h.received.at(-1).state).toBe('auth_idle');
      expect(authenticate).not.toHaveBeenCalled();
      expect(h.posts).toEqual([]);
      expect(h.close).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(1000);
      expect(h.reads() - before).toBe(1);
    } finally { h.client.stop(); vi.useRealTimers(); }
  });

  it('reconciles a failed pushed status read without waiting for the healthy-stream watchdog', async () => {
    vi.useFakeTimers();
    const s = stream();
    let unavailable = false;
    const h = helper({ events: s.events, respond: path =>
      unavailable && path.endsWith('/payload') ? { ok: false, status: 503 } : null });
    try {
      await h.client.start();
      h.publish({ state: 'auth_idle' });
      unavailable = true;
      s.state.frame(frame('accepted')); await h.client.serial;
      expect(h.received.at(-1).state).toBe('status_reconnecting');
      unavailable = false;
      h.complete();
      const before = h.reads();
      await vi.advanceTimersByTimeAsync(999);
      expect(h.reads()).toBe(before);
      await vi.advanceTimersByTimeAsync(1);
      expect(h.reads() - before).toBe(1);
      expect(h.received.at(-1).state).toBe('task_completed');
      expect(h.finish).toHaveBeenCalledOnce();
      expect(h.posts.filter(([path]) => path !== 'timing')).toEqual([]);
    } finally { h.client.stop(); vi.useRealTimers(); }
  });

  it('confirms focus to Brain only after the extension focused this helper', async () => {
    const s = stream(), h = helper({ events: s.events });
    try {
      await h.client.start();
      h.publish({ state: 'ready', observation: observation() });
      s.state.frame({ type: 'focus', task_id: id(1), admission_generation: id(4) }); await h.client.focusing;
      expect(h.focus).toHaveBeenCalledOnce();
      expect(h.posts.filter(([path]) => path === 'focused')).toEqual([['focused', {}]]);
      h.focus.mockResolvedValueOnce(false);
      s.state.frame({ type: 'focus', task_id: id(1), admission_generation: id(4) }); await h.client.focusing;
      expect(h.posts.filter(([path]) => path === 'focused')).toHaveLength(1);
    } finally { h.client.stop(); }
  });

  it('tells Brain once that its sign-in popup opened', async () => {
    const h = helper();
    try {
      await h.client.start();
      h.publish({ state: 'auth_idle' });
      expect(h.posts.filter(([path]) => path === 'opened')).toEqual([]);
      h.publish({ state: 'auth_opening' });
      h.publish({ state: 'auth_opening' });
      expect(h.posts.filter(([path]) => path === 'opened')).toEqual([['opened', {}]]);
    } finally { h.client.stop(); }
  });

  it('stops and asks to be closed when Brain ends its sign-in', async () => {
    const s = stream(), h = helper({ events: s.events });
    try {
      await h.client.start();
      s.state.frame({ type: 'end', task_id: id(1), admission_generation: id(4) });
      await h.client.ending;
      expect(h.received.at(-1).state).toBe('task_changed');
      expect(h.posts.filter(([path]) => path === 'ended')).toEqual([['ended', { reason: 'task_changed' }]]);
      expect(h.end).toHaveBeenCalledOnce();
    } finally { h.client.stop(); }
  });
});

describe('helper ending', () => {
  const settle = async h => { await h.client.serial; await h.client.ending; };

  it.each(['profile_mismatch', 'account_mismatch'])('reports %s to Brain before asking the extension to close it', async reason => {
    const order = [];
    const h = helper({ respond: path => { if (path.endsWith('/ended')) order.push('ended'); return null; },
      link: { end: vi.fn(() => { order.push('close'); return true; }) } });
    try {
      await h.client.start();
      h.publish({ state: reason }); await settle(h);
      expect(h.posts).toEqual([['ended', { reason }]]);
      expect(order).toEqual(['ended', 'close']);
    } finally { h.client.stop(); }
  });

  it.each([['needs-account', 'needs_account'], ['needs-consent', 'needs_consent'], ['needs-permission', 'needs_permission']])(
    'reports a sign-in the extension cannot open (%s) to Brain once, then closes', async (state, reason) => {
      const order = [];
      const h = helper({ respond: path => { if (path.endsWith('/ended')) order.push('ended'); return null; },
        link: { end: vi.fn(() => { order.push('close'); return true; }) } });
      try {
        await h.client.start();
        h.publish({ state, observation: observation() }); await settle(h);
        h.publish({ state, observation: observation() }); await settle(h);
        expect(h.received.at(-1).state).toBe('auth_access_required');
        expect(h.posts).toEqual([['ended', { reason }]]);
        expect(order).toEqual(['ended', 'close']);
      } finally { h.client.stop(); }
    });

  it('keeps an extension error shown when Brain did not record it', async () => {
    const h = helper({ respond: path => path.endsWith('/ended') ? { ok: false, status: 503, text: async () => '{}' } : null });
    try {
      await h.client.start();
      h.publish({ state: 'profile_mismatch' }); await settle(h);
      expect(h.end).not.toHaveBeenCalled();
      expect(h.reattach).not.toHaveBeenCalled();
      expect(h.received.at(-1).state).toBe('profile_mismatch');
    } finally { h.client.stop(); }
  });

  it('closes a changed task even when its fenced admission can no longer report', async () => {
    const h = helper({ respond: path => path.endsWith('/ended') ? { ok: false, status: 409, text: async () => '{}' } : null });
    try {
      await h.client.start();
      h.publish({ state: 'task_changed' }); await settle(h);
      expect(h.end).toHaveBeenCalledOnce();
    } finally { h.client.stop(); }
  });

  it('stays as the install surface when no extension ever answered', async () => {
    const h = helper();
    try {
      await h.client.start();
      h.publish({ state: 'unavailable' }); await settle(h);
      expect(h.posts).toEqual([['ended', { reason: 'extension_unavailable' }]]);
      expect(h.end).not.toHaveBeenCalled();
      expect(h.reattach).not.toHaveBeenCalled();
    } finally { h.client.stop(); }
  });

  it('reattaches once to close when its port is already gone, and reports only once', async () => {
    const h = helper({ link: { end: vi.fn(() => false) } });
    try {
      await h.client.start();
      h.publish({ state: 'ready', observation: observation() });
      h.publish({ state: 'account_mismatch' }); await settle(h);
      h.publish({ state: 'account_mismatch' }); await settle(h);
      expect(h.posts.filter(([path]) => path === 'ended')).toHaveLength(1);
      expect(h.reattach).toHaveBeenCalledExactlyOnceWith({ payload: h.value, type: 'close' });
    } finally { h.client.stop(); }
  });

  it('closes a helper whose sign-in task was withdrawn while it was still being prepared', async () => {
    const signIn = authenticationPayload();
    const preparing = { ...signIn, ceremony: null, task: { ...signIn.task, state: 'pending' } };
    let reads = 0;
    const h = helper({ events: stream({ initial: true }).events,
      respond: path => path.endsWith('/payload') ? { ok: true, status: 200, text: async () => JSON.stringify(
      ++reads === 1 ? preparing : { ...preparing, task: { ...preparing.task, state: 'cancelled' } }) } : null });
    try {
      await h.client.start(); await h.client.ending;
      expect(h.received.at(-1).state).toBe('task_changed');
      expect(h.reattach).toHaveBeenCalledExactlyOnceWith({ payload: preparing, type: 'close' });
    } finally { h.client.stop(); }
  });

  it('keeps asking a reloading extension to close an ended helper, a bounded number of times', async () => {
    vi.useFakeTimers();
    const h = helper({ link: { end: vi.fn(() => false) } });
    h.reattach.mockResolvedValue(false);
    try {
      await h.client.start();
      h.publish({ state: 'ready', observation: observation() });
      h.publish({ state: 'unavailable' });
      await vi.advanceTimersByTimeAsync(0); await h.client.serial;
      await vi.advanceTimersByTimeAsync(CLOSE_RETRY_MS * 5);
      expect(h.posts.filter(([path]) => path === 'ended')).toEqual([['ended', { reason: 'unavailable' }]]);
      expect(h.reattach).toHaveBeenCalledTimes(3);
      expect(h.reattach.mock.calls.every(([value]) => value.type === 'close')).toBe(true);
    } finally { h.client.stop(); vi.useRealTimers(); }
  });

  it('closes a sign-in helper through a fresh port when its closed popup cannot finish it', async () => {
    const h = helper({ link: { finish: vi.fn(async () => false) },
      respond: path => path.endsWith('/closed') ? { ok: true, status: 200, text: async () => '{"state":"checking"}' } : null });
    try {
      await h.client.start();
      h.publish({ state: 'auth_closed' });
      await vi.waitFor(() => expect(h.reattach).toHaveBeenCalledOnce());
      expect(h.reattach).toHaveBeenCalledWith({ payload: h.value, type: 'close' });
      expect(h.received.at(-1).state).toBe('auth_closed');
    } finally { h.client.stop(); }
  });

  it('finishes through one fresh attachment when its port died before completion', async () => {
    const h = helper({ link: { finish: vi.fn(async () => false) } });
    try {
      await h.client.start(); h.complete();
      await h.client.open();
      await vi.waitFor(() => expect(h.reattach).toHaveBeenCalledOnce());
      expect(h.reattach).toHaveBeenCalledWith({ payload: h.value, type: 'finish' });
      expect(h.received.at(-1).state).toBe('task_completed');
    } finally { h.client.stop(); }
  });
});

describe('helper port', () => {
  const port = () => ({ onMessage: event(), onDisconnect: event(), postMessage: vi.fn(), disconnect: vi.fn() });

  it('keeps a refused port so the helper can ask to be closed, then lets it go', async () => {
    vi.useFakeTimers();
    try {
      const value = payload(), receive = vi.fn(), p = port();
      const link = connectExtension({ payload: value, receive, runtime: { connect: () => p } });
      p.onMessage.emit({ type: 'state', observation: observation(value.task) });
      p.onMessage.emit({ type: 'refused', reason: 'profile_mismatch' });
      expect(receive.mock.calls.at(-1)[0]).toEqual({ state: 'profile_mismatch' });
      link.close();
      expect(p.disconnect).not.toHaveBeenCalled();
      expect(link.end()).toBe(true);
      expect(p.postMessage).toHaveBeenLastCalledWith({ type: 'close', task_id: value.task.task_id, admission_generation: value.task.admission_generation });
      expect(link.end()).toBe(false);
      await vi.advanceTimersByTimeAsync(5000);
      expect(p.disconnect).toHaveBeenCalledOnce();
    } finally { vi.useRealTimers(); }
  });

  it('resolves focus only on this helper\'s own acknowledgement', async () => {
    vi.useFakeTimers();
    try {
      const value = payload(), p = port();
      const link = connectExtension({ payload: value, receive: vi.fn(), runtime: { connect: () => p } });
      p.onMessage.emit({ type: 'state', observation: observation(value.task) });
      const focused = link.focus();
      expect(p.postMessage).toHaveBeenLastCalledWith({ type: 'focus', task_id: value.task.task_id, admission_generation: value.task.admission_generation });
      p.onMessage.emit({ type: 'focused', task_id: value.task.task_id, admission_generation: value.task.admission_generation });
      expect(await focused).toBe(true);
      const late = link.focus();
      await vi.advanceTimersByTimeAsync(2000);
      expect(await late).toBe(false);
      // An acknowledgement for another task breaks this closed port.
      const foreign = link.focus();
      p.onMessage.emit({ type: 'focused', task_id: id(99), admission_generation: value.task.admission_generation });
      expect(await foreign).toBe(false);
      expect(p.disconnect).toHaveBeenCalledOnce();
    } finally { vi.useRealTimers(); }
  });

  it('asks a fresh port only to end its helper, without attaching', async () => {
    const value = payload(), p = port();
    const done = reattachExtension({ payload: value, type: 'close', runtime: { connect: () => p }, timeout: 10 });
    expect(p.postMessage.mock.calls).toEqual([[{ type: 'end', payload: value }]]);
    expect(await done).toBe(false);
    expect(p.disconnect).toHaveBeenCalledOnce();
    expect(await reattachExtension({ payload: value, type: 'open', runtime: { connect: () => p } })).toBe(false);
  });

  it('sends one attach and one finish on a fresh port', async () => {
    const value = payload(), p = port();
    const done = reattachExtension({ payload: value, type: 'finish', runtime: { connect: () => p }, timeout: 10 });
    expect(p.postMessage.mock.calls.map(([message]) => message.type)).toEqual(['attach', 'finish']);
    expect(await done).toBe(false);
  });
});

describe('helper stream reader', () => {
  const response = text => ({ ok: true, headers: new Headers({ 'content-type': 'text/event-stream' }),
    body: new Response(text).body });

  it('reads only exact frames for this generation', async () => {
    const frames = [];
    const text = 'event: browser-task\ndata: ' + JSON.stringify({ task_id: id(1), admission_generation: id(4), state: 'completed' })
      + '\n\n: keepalive\n\nevent: browser-task-focus\ndata: ' + JSON.stringify({ task_id: id(1), admission_generation: id(4) })
      + '\n\nevent: browser-task-end\ndata: ' + JSON.stringify({ task_id: id(1), admission_generation: id(4) }) + '\n\n';
    const request = vi.fn(async () => response(text));
    await readBrowserTaskEvents({ request, generation: id(4), frame: value => frames.push(value) });
    expect(request.mock.calls[0][1].headers['X-Desktop-Generation']).toBe(id(4));
    expect(frames.map(value => value.type)).toEqual(['task', 'focus', 'end']);
    await expect(readBrowserTaskEvents({ request: async () => response('event: browser-task-end\ndata: '
      + JSON.stringify({ task_id: id(1), admission_generation: id(5) }) + '\n\n'), generation: id(4), frame: () => {} })).rejects.toThrow('stream_invalid');
    for (const bad of [{ task_id: id(1), admission_generation: id(5), state: 'completed' },
      { task_id: id(1), admission_generation: id(4), state: 'done' },
      { task_id: id(1), admission_generation: id(4), state: 'completed', outcome: 'admitted' }]) {
      await expect(readBrowserTaskEvents({ request: async () => response('event: browser-task\ndata: ' + JSON.stringify(bad) + '\n\n'),
        generation: id(4), frame: () => {} })).rejects.toThrow('stream_invalid');
    }
  });
});

describe('helper page', () => {
  it('opens the extension listing in place and offers no second Chrome route', () => {
    const html = readFileSync('browser-tasks/index.html', 'utf8');
    expect(html).not.toContain('target="_blank"');
    expect(html).not.toContain('Continue in browser');
    expect(readFileSync('browser-tasks/view.js', 'utf8')).not.toContain('#system-browser');
  });
});

describe('preparing sign-in read recovery', () => {
  function preparingHelper(respond, expiresIn = 30_000) {
    const ready = authenticationPayload();
    ready.task.expires_at = (Date.now() + expiresIn) / 1000;
    const preparing = { ...ready, ceremony: null, task: { ...ready.task, state: 'pending' } };
    const attach = vi.fn(() => true), authenticate = vi.fn(() => true);
    const events = stream({ initial: true });
    let reads = 0;
    const h = helper({ value: ready, events: events.events, link: { attach, authenticate },
      respond: (path, options) => {
        if (!path.endsWith('/payload')) return null;
        return ++reads === 1 ? reply(preparing) : respond(reads, options, ready, preparing);
      } });
    const connect = vi.spyOn(h.client, 'connect');
    return { ...h, ready, preparing, attach, authenticate, connect, events };
  }
  function reply(value) {
    return { ok: true, status: 200, text: async () => JSON.stringify(value) };
  }

  it('recovers a temporary preparation read without reopening the port or repeating sign-in', async () => {
    vi.useFakeTimers();
    const h = preparingHelper((read, _, ready, preparing) =>
      read === 2 ? { ok: false, status: 503 } : reply(read === 3 ? preparing : ready));
    try {
      const started = h.client.start();
      await vi.advanceTimersByTimeAsync(0);
      expect(h.reads()).toBe(2);
      expect(h.received.at(-1)).toMatchObject({ state: 'status_reconnecting', payload: h.preparing });
      expect(h.connect).toHaveBeenCalledOnce();
      expect(h.attach).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(1000);
      expect(h.reads()).toBe(3);
      expect(h.received.at(-1)).toMatchObject({ state: 'loading', payload: h.preparing });
      h.events.state.frame(frame('pending'));
      await started;
      expect(h.attach).toHaveBeenCalledExactlyOnceWith(h.ready, expect.any(Function));
      expect(h.connect).toHaveBeenCalledOnce();
      expect(h.authenticate).not.toHaveBeenCalled();
      expect(h.posts).toEqual([]);
    } finally { h.client.stop(); vi.useRealTimers(); }
  });

  it('retires a stalled preparation read before accepting a later valid payload', async () => {
    vi.useFakeTimers();
    let release, stalledSignal;
    const h = preparingHelper((read, options, ready) => {
      if (read !== 2) return reply(ready);
      stalledSignal = options.signal;
      return new Promise(resolve => { release = resolve; });
    });
    try {
      const started = h.client.start();
      await vi.advanceTimersByTimeAsync(3000);
      expect(stalledSignal.aborted).toBe(true);
      expect(h.received.at(-1).state).toBe('status_reconnecting');
      await vi.advanceTimersByTimeAsync(1000);
      await started;
      expect(h.attach).toHaveBeenCalledOnce();
      release(reply({ ...h.ready, task: { ...h.ready.task, operation_id: id(99) } }));
      await vi.advanceTimersByTimeAsync(0);
      expect(h.client.payload).toEqual(h.ready);
      expect(h.connect).toHaveBeenCalledOnce();
      expect(h.authenticate).not.toHaveBeenCalled();
      expect(h.posts).toEqual([]);
    } finally { h.client.stop(); vi.useRealTimers(); }
  });

  it.each([400, 401, 403, 409, 422])('does not repeat a definite preparation refusal (%s)', async status => {
    vi.useFakeTimers();
    const h = preparingHelper(() => ({ ok: false, status }));
    try {
      const started = h.client.start();
      await vi.advanceTimersByTimeAsync(0);
      await started;
      await vi.advanceTimersByTimeAsync(8000);
      expect(h.reads()).toBe(2);
      expect(h.attach).not.toHaveBeenCalled();
      expect(h.connect).toHaveBeenCalledOnce();
      expect(h.received.at(-1).state).toBe([401, 409].includes(status) ? 'task_changed' : 'service_unavailable');
      expect(h.received.some(value => value.state === 'status_reconnecting')).toBe(false);
    } finally { h.client.stop(); vi.useRealTimers(); }
  });

  it('expires a preparation task while its payload request is stalled', async () => {
    vi.useFakeTimers();
    let stalledSignal;
    const h = preparingHelper((_, options) => {
      stalledSignal = options.signal;
      return new Promise(() => {});
    }, 2000);
    try {
      const started = h.client.start();
      await vi.advanceTimersByTimeAsync(2000);
      await started;
      expect(stalledSignal.aborted).toBe(true);
      expect(h.reads()).toBe(2);
      expect(h.attach).not.toHaveBeenCalled();
      expect(h.connect).toHaveBeenCalledOnce();
      expect(h.received.at(-1)).toMatchObject({ state: 'task_expired', payload: h.preparing });
    } finally { h.client.stop(); vi.useRealTimers(); }
  });

  it('finishes the retired start when the desktop ends a waiting preparation', async () => {
    vi.useFakeTimers();
    const h = preparingHelper((_, __, ___, preparing) => reply(preparing));
    try {
      const started = h.client.start();
      await vi.advanceTimersByTimeAsync(0);
      expect(h.reads()).toBe(2);
      h.events.state.frame({ type: 'end', task_id: id(1), admission_generation: id(4) });
      await started;
      await vi.advanceTimersByTimeAsync(8000);
      expect(h.reads()).toBe(2);
      expect(h.attach).not.toHaveBeenCalled();
      expect(h.connect).toHaveBeenCalledOnce();
      expect(h.received.at(-1).state).toBe('task_changed');
    } finally { h.client.stop(); vi.useRealTimers(); }
  });

  it('stops after the existing bounded preparation read recovery budget', async () => {
    vi.useFakeTimers();
    const h = preparingHelper(() => ({ ok: false, status: 503 }));
    try {
      const started = h.client.start();
      await vi.advanceTimersByTimeAsync(8000);
      await started;
      expect(h.reads()).toBe(5);
      expect(h.connect).toHaveBeenCalledOnce();
      expect(h.attach).not.toHaveBeenCalled();
      expect(h.received.at(-1)).toMatchObject({ state: 'service_unavailable', payload: h.preparing });
      await vi.advanceTimersByTimeAsync(8000);
      expect(h.reads()).toBe(5);
      expect(h.posts).toEqual([]);
    } finally { h.client.stop(); vi.useRealTimers(); }
  });
});

it('ends stalled helper headers before the fallback is blocked', async () => {
  vi.useFakeTimers();
  try {
    const read = readBrowserTaskEvents({ request: () => new Promise(() => {}), generation: id(4),
      signal: new AbortController().signal, frame: vi.fn() }).catch(() => 'closed');
    await vi.advanceTimersByTimeAsync(10001);
    expect(await Promise.race([read, Promise.resolve('stalled')])).toBe('closed');
  } finally { vi.useRealTimers(); }
});

it('bounds a stalled follow-up payload and coalesces a burst before focus', async () => {
  vi.useFakeTimers();
  const s = stream();
  let stall = false;
  const h = helper({ events: s.events, respond: path => {
    if (stall && path.endsWith('/payload')) { stall = false; return new Promise(() => {}); }
  } });
  try {
    await h.client.start();
    const before = h.reads();
    stall = true;
    s.state.frame(frame('accepted'));
    await vi.advanceTimersByTimeAsync(0);
    for (let i = 0; i < 100; i++) s.state.frame(frame('accepted'));
    s.state.frame({ ...frame(), type: 'focus' });
    await vi.advanceTimersByTimeAsync(3001);
    expect(h.reads() - before).toBe(2);
    expect(h.focus).toHaveBeenCalledOnce();
    expect(h.posts.filter(([path]) => path === 'focused')).toHaveLength(1);
  } finally { h.client.stop(); vi.useRealTimers(); }
});

it('staggers a full helper watch and promotes it without another action', async () => {
  vi.useFakeTimers();
  const random = vi.spyOn(Math, 'random').mockReturnValue(0.5);
  const events = vi.fn(stream().events).mockRejectedValueOnce(Error('stream_busy'));
  const h = helper({ events });
  try {
    await h.client.start();
    await vi.advanceTimersByTimeAsync(1000);
    expect(events).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(500);
    expect(events).toHaveBeenCalledTimes(2);
    expect(h.reads()).toBeGreaterThan(1);
  } finally { h.client.stop(); random.mockRestore(); vi.useRealTimers(); }
});

it.each(['focus', 'ack'])('lets completion through a stalled %s without repeating focus', async stall => {
  vi.useFakeTimers();
  const stuck = new Promise(() => {});
  const request = vi.fn(async () => ({ ok: true, text: () => stuck }));
  const c = new BrowserTaskClient({ generation: id(4), receive() {}, request, connect() {}, reattach() {}, events() {}, wait() {} });
  const focus = vi.fn(() => stall === 'focus' ? stuck : Promise.resolve(true));
  c.payload = { task: { task_id: 't' } };
  c.session = session(); c.link = { focus, close() {} }; c.streaming = true;
  c.currentPayload = vi.fn(async () => c.payload);
  try {
    c.frame(0, { type: 'focus', task_id: 't' });
    await vi.advanceTimersByTimeAsync(0);
    c.frame(0, { type: 'task', task_id: 't', state: 'completed' });
    await vi.advanceTimersByTimeAsync(0);
    expect(c.currentPayload).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(10000);
    expect(focus).toHaveBeenCalledOnce();
    if (stall === 'ack') expect(request.mock.calls[0][1].signal.aborted).toBe(true);
    else expect(request).not.toHaveBeenCalled();
  } finally { c.stop(); vi.useRealTimers(); }
});
