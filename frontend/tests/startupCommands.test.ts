import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { createBrowserControlApi } from '../src/services/browserControlApi';
import { createCompanionPairingApi } from '../src/services/companionPairingApi';
import { createCreatorVaultApi } from '../src/services/creatorVaultApi';
import { createHistorySettingsApi } from '../src/services/historySettingsApi';
import { recheck, startReadiness } from '../src/services/startupReadiness';

const pin = 'A'.repeat(43);
const operation = { operation_id: 'sample', status: 'complete', deletion_revision: 3 };
const settings = { desired_state: 'paused', consent_policy_version: 'test', recent_window_days: 30,
  page_size: 10, pages_per_wake: 1, request_interval_ms: 1000, retry_limit: 2 } as const;
const history = { ...settings, creator_account_id: 'sample', consent_revision: null, settings_revision: 3,
  authorized_platform_creator_id: null, effective_state: 'paused', effective_config_revision: null,
  updated_at: '2026-07-19T12:00:00Z' };
const browser = { delivered: 1 };
const scope = { operation_id: 'sample', owner_scope: 'owner', consent_epoch: 'epoch', policy_revision: 'policy' };
const responses = {
  disconnect: { pairing_id: pin, creator_account_id: 'sample', generation: 1, version: 3, state: 'revoked',
    comparison_code: null, agent_identity_thumbprint: null, expires_at: '2026-07-19T12:00:00Z' },
  open: browser, capture: browser, update: history, revoke: history,
  command: { action: 'disable', status: { creator_account_id: 'sample',
    policy: { enabled: false, policy_type: 'disabled', finite_horizon_days: null, revision: 3 },
    capabilities: { finite_retention: true, indefinite_retention: false, deletion_scopes: [], unlink_archive_treatments: [], export: true } } },
  retry: operation,
};
type Path = keyof typeof responses;
const paths = Object.keys(responses) as Path[];
const rejection = (detail: unknown = 'starting', status = 503) => Response.json({ detail }, { status });
const advance = (ms = 0) => vi.advanceTimersByTimeAsync(ms);
let state: 'starting' | 'ready' | 'unavailable';
let stop: () => void;
beforeEach(async () => {
  vi.useFakeTimers();
  state = 'starting';
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ inbox: state, findings: 'ready', analytics: 'ready' })));
  stop = startReadiness(vi.fn());
  await advance();
});
afterEach(() => { stop(); vi.useRealTimers(); vi.unstubAllGlobals(); });

function command(path: Path, replies: Array<() => Response> = [], signal?: AbortSignal) {
  const send = vi.fn<typeof fetch>(async () => replies.shift()?.() ?? Response.json(responses[path],
    { status: path === 'open' || path === 'capture' ? 202 : 200 }));
  const options = { fetch: send, getCsrfToken: () => 'synthetic' };
  const make = {
    disconnect: () => createCompanionPairingApi(options).revoke(pin, 2, signal),
    open: () => createBrowserControlApi(options).open('history', signal),
    capture: () => createBrowserControlApi(options).setCapture('pause', signal, scope),
    update: () => createHistorySettingsApi(options).update(2, { ...settings, accept_consent: false }, signal),
    revoke: () => createHistorySettingsApi(options).revoke(2, signal),
    command: () => createCreatorVaultApi(options).command({ action: 'disable' }, signal),
    retry: () => createCreatorVaultApi(options).retryDeletion('sample', signal),
  };
  const ok = vi.fn();
  const fail = vi.fn();
  void make[path]().then(ok, fail);
  return { send, ok, fail };
}

it.each(paths)('holds %s through a long startup and sends once', async path => {
  const x = command(path);
  await advance(15000);
  expect(x.send).not.toHaveBeenCalled();
  expect(x.fail).not.toHaveBeenCalled();
  state = 'ready';
  await advance(1000);
  expect(x.send).toHaveBeenCalledOnce();
  expect(x.send.mock.calls[0][1]?.signal?.aborted).not.toBe(true);
  expect(x.ok).toHaveBeenCalledOnce();
  expect(x.fail).not.toHaveBeenCalled();
});

it.each(paths)('repeats only the refused %s with unchanged parameters after readiness', async path => {
  state = 'ready';
  await advance(1000);
  const x = command(path, [rejection]);
  state = 'starting';
  await advance(16000);
  expect(x.send).toHaveBeenCalledOnce();
  expect(x.fail).not.toHaveBeenCalled();
  state = 'ready';
  await advance(1000);
  expect(x.send).toHaveBeenCalledTimes(2);
  const [url, first] = x.send.mock.calls[0];
  const [again, second] = x.send.mock.calls[1];
  expect(again).toBe(url);
  expect(second).toMatchObject({ method: first!.method, headers: first!.headers });
  expect(second!.body).toBe(first!.body);
  expect(second!.signal?.aborted).not.toBe(true);
  expect(x.ok).toHaveBeenCalledOnce();
});

it.each(paths)('stops after the second starting response for %s', async path => {
  state = 'ready';
  await advance(1000);
  const x = command(path, [rejection, rejection]);
  await advance(60000);
  expect(x.send).toHaveBeenCalledTimes(2);
  expect(x.fail).toHaveBeenCalledOnce();
  expect(x.ok).not.toHaveBeenCalled();
});

it.each(paths)('does not send %s if the waiting store becomes unavailable', async path => {
  const x = command(path);
  state = 'unavailable';
  await advance(1000);
  expect(x.fail).toHaveBeenCalledWith(expect.objectContaining({ reason: 'unavailable' }));
  state = 'ready';
  await advance(5000);
  expect(x.send).not.toHaveBeenCalled();
});

it.each(paths)('cancels the queued %s on a session change', async path => {
  const x = command(path);
  await advance();
  stop();
  state = 'ready';
  stop = startReadiness(vi.fn());
  await advance(10000);
  expect(x.send).not.toHaveBeenCalled();
  expect(x.fail).toHaveBeenCalledOnce();
});

it.each(['aborted', 'unavailable', 'replaced'])('cancels a refused write when %s', async kind => {
  state = 'ready';
  await advance(1000);
  const controller = new AbortController();
  const x = command('update', [rejection], controller.signal);
  await advance();
  if (kind === 'aborted') controller.abort();
  if (kind === 'unavailable') state = 'unavailable';
  if (kind === 'replaced') stop = startReadiness(vi.fn());
  await advance(1000);
  state = 'ready';
  await advance(5000);
  expect(x.send).toHaveBeenCalledOnce();
  expect(x.fail).toHaveBeenCalledOnce();
  expect(x.ok).not.toHaveBeenCalled();
});

it.each(['unrecognized', 'nested', 'conflict', 'not authorized', 'network', 'malformed', 'stalled'])(
  'never resends an ambiguous or unrelated result for %s', async kind => {
    state = 'ready';
    await advance(1000);
    const x = command('capture', [() => {
      if (kind === 'network') throw new TypeError();
      if (kind === 'malformed') return new Response('{', { status: 503 });
      if (kind === 'stalled') return new Response(new ReadableStream({ start(c) {
        c.enqueue(new TextEncoder().encode('{"detail":"starting"}'));
      } }), { status: 503 });
      if (kind === 'nested') return rejection({ code: 'starting' });
      if (kind === 'unrecognized') return rejection('unknown');
      return rejection('starting', kind === 'conflict' ? 409 : 401);
    }]);
    await advance(60000);
    expect(x.send).toHaveBeenCalledOnce();
    expect(x.fail).toHaveBeenCalledOnce();
  },
);


it('rechecks the inbox after asynchronous request preparation', async () => {
  state = 'ready';
  await advance(1000);
  let finish!: (value: string) => void;
  const header = new Promise<string>(resolve => { finish = resolve; });
  const send = vi.fn(async () => Response.json(history));
  const result = createHistorySettingsApi({ fetch: send, getCsrfToken: () => header }).revoke(2);
  state = 'starting';
  recheck('inbox', 'starting');
  finish('synthetic');
  await advance(3000);
  expect(send).not.toHaveBeenCalled();
  state = 'ready';
  await advance(1000);
  await result;
  expect(send).toHaveBeenCalledOnce();
});

it('does not replace unavailability with an older refusal or dispatch after recovery', async () => {
  state = 'ready';
  await advance(1000);
  let finish!: (value: Response) => void;
  const send = vi.fn(() => new Promise<Response>(resolve => { finish = resolve; }));
  const outcome = vi.fn();
  void createBrowserControlApi({ fetch: send, getCsrfToken: () => 'synthetic' }).open('history').catch(outcome);
  await advance();
  recheck('inbox', 'unavailable');
  finish(rejection());
  await advance(3000);
  expect(outcome).toHaveBeenCalledWith(expect.objectContaining({ reason: 'unavailable' }));
  expect(send).toHaveBeenCalledOnce();
});

it('does not miss a held command at the earliest discovery jitter', async () => {
  const random = vi.spyOn(Math, 'random').mockReturnValue(0);
  try {
    const x = command('retry');
    await advance(15000);
    expect(x.send).not.toHaveBeenCalled();
    state = 'ready';
    await advance(1000);
    expect(x.send).toHaveBeenCalledOnce();
    expect(x.ok).toHaveBeenCalledOnce();
  } finally { random.mockRestore(); }
});
