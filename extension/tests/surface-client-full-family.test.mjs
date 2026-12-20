import test from 'node:test';
import assert from 'node:assert/strict';

import { createSurfaceClient, isFullFamilyStatus } from '../ui/surface-client.mjs';
import { DESKTOP_LINK_STORAGE_KEY } from '../contracts/browser.mts';

test('paused Full remains in the desktop-control family after worker replacement', () => {
  assert.equal(isFullFamilyStatus({ consent: { mode: 'full', resume_mode: null } }), true);
  assert.equal(isFullFamilyStatus({ consent: { mode: 'paused', resume_mode: 'full' } }), true);
  assert.equal(isFullFamilyStatus({ consent: { mode: 'paused', resume_mode: 'preview' } }), false);
  assert.equal(isFullFamilyStatus({ consent: { mode: 'preview', resume_mode: null } }), false);
  assert.equal(isFullFamilyStatus(null), false);
});

test('an open desktop page does not establish Brain reachability', async () => {
  const previous = globalThis.chrome;
  globalThis.chrome = {
    runtime: { async sendMessage() { return { ok: true, status: { consent: { mode: 'paused', resume_mode: 'full' } } }; } },
    storage: { session: { async get() { return { [DESKTOP_LINK_STORAGE_KEY]: 1 }; } } },
  };
  try {
    const client = createSurfaceClient(() => {}, error => { throw error; });
    await client.refresh();
    assert.equal(client.model.desktopLinked, true);
    assert.equal(client.model.desktopRuntimeReachable, false);
  } finally { globalThis.chrome = previous; }
});
