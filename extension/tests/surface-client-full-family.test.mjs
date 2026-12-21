import test from 'node:test';
import assert from 'node:assert/strict';

import { createSurfaceClient, isFullFamilyStatus } from '../ui/surface-client.mts';
import { canControlCapture, desktopOwnsCapture } from '../ui/presentation.mts';

test('paused Full remains in the desktop-control family after worker replacement', () => {
  assert.equal(isFullFamilyStatus({ consent: { mode: 'full', resume_mode: null } }), true);
  assert.equal(isFullFamilyStatus({ consent: { mode: 'paused', resume_mode: 'full' } }), true);
  assert.equal(isFullFamilyStatus({ consent: { mode: 'paused', resume_mode: 'preview' } }), false);
  assert.equal(isFullFamilyStatus({ consent: { mode: 'preview', resume_mode: null } }), false);
  assert.equal(isFullFamilyStatus(null), false);
});

test('a stale pairing flag cannot assign ownership for paused Full', async t => {
  const previous = globalThis.chrome;
  t.after(() => { globalThis.chrome = previous; });
  let owner = 'unknown';
  globalThis.chrome = {
    runtime: { async sendMessage() {
      return { ok: true, result: {
        status: { consent: { mode: 'paused', resume_mode: 'full' }, capture_control_owner: owner,
          delivery: { transport_state: 'disconnected' }, brain_reachable: false },
        legal: { configured: true, requires_reauthorization: false },
      } };
    } },
  };
  const client = createSurfaceClient(() => {}, error => { throw error; });
  await client.refresh();
  assert.equal(client.model.desktopRuntimeReachable, false);
  assert.equal(canControlCapture(client.model), false);
  assert.equal(desktopOwnsCapture(client.model), false);
  owner = 'desktop';
  await client.refresh();
  assert.equal(canControlCapture(client.model), false);
  assert.equal(desktopOwnsCapture(client.model), true);
  owner = 'offline';
  await client.refresh();
  assert.equal(canControlCapture(client.model), true);
  assert.equal(desktopOwnsCapture(client.model), false);
});
