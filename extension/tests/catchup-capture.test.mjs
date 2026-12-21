import assert from 'node:assert/strict';
import test from 'node:test';
import { captureState } from '../runtime/consent-status.mts';
import { CaptureDeliveryQueue } from '../capture/delivery-queue.mts';

test('capture reports reuse page status and preserve sleeping tabs', async () => {
  const controller = {};
  controller.state = { mode: 'full' };
  controller.phase = 'full';
  controller.captureScope = { isOpen: true };
  controller.runtime = { configuration: { activeDocument: { history_acquisition: { enabled: true } } } };
  let tabs = [{ id: 1, frozen: false, discarded: false }];
  controller.observer = { snapshot: () => ({ tabs: tabs.map((tab) => ({ ...tab,
    status: { mode: 'full', active: true, forwarding: true, ws2_socket_open: true } })),
    drops: { expired: 2, rejected: 1 }, drop_sources: {} }) };
  assert.equal(captureState(controller).reason, 'ok');
  assert.deepEqual(captureState(controller).drops, { expired: 2, rejected: 1 });
  tabs = [{ id: 1, frozen: true, discarded: false }];
  assert.equal(captureState(controller).reason, 'tab_frozen');
  controller.state.mode = 'paused';
  assert.equal(captureState(controller).reason, 'paused');
});

test('delivery queue exposes expired and rejected drops', async () => {
  const drops = [];
  const queue = new CaptureDeliveryQueue({ send: async () => ({ ok: false, retryable: false }),
    onDrop: reason => drops.push(reason), now: () => 1_000_000 });
  await assert.rejects(queue.enqueue({ created_at_ms: 0 }));
  await assert.rejects(queue.enqueue({ created_at_ms: 1_000_000 }));
  assert.deepEqual(drops, ['expired', 'rejected']);
});

test('delivery drop reporting survives content script reinjection', async () => {
  const previous = globalThis.chrome;
  const listeners = [];
  globalThis.chrome = { runtime: { onMessage: { addListener: value => listeners.push(value) },
    sendMessage: async () => {} } };
  try {
    for (const name of ['first', 'second']) {
      const { installContentReports } = await import(`../capture/content-reports.mts?${name}`);
      const queue = new CaptureDeliveryQueue({ onDrop: installContentReports().reportDrop,
        send: async () => ({ ok: false, retryable: false }), now: () => 1_000_000 });
      await assert.rejects(queue.enqueue({ created_at_ms: 0 }));
    }
    assert.equal(listeners.length, 1);
    let status;
    listeners[0]({ type: 'ofca.capture.queue.status' }, {}, value => { status = value; });
    assert.equal(status.expired, 2);
    assert.equal(status.rejected, 0);
  } finally { globalThis.chrome = previous; }
});
