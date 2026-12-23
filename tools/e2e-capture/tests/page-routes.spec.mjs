import assert from 'node:assert/strict';
import { once } from 'node:events';
import { createServer } from 'node:http';

import { test } from '@playwright/test';
import { temporaryPageRoute } from '../lib/page-routes.mjs';

test.describe.configure({ retries: 0 });

test('removing a temporary page route leaves in-flight fallback to the context', async ({ page }) => {
  test.setTimeout(30_000);
  const hits = new Map();
  const server = createServer((request, response) => {
    hits.set(request.url, (hits.get(request.url) ?? 0) + 1);
    response.end('ok');
  });
  let flight;
  await page.context().route('**/proof?*', async route => {
    flight.entered.resolve();
    await flight.release.promise;
    try {
      await route.continue();
      flight.handled.resolve(null);
    } catch (error) {
      flight.handled.resolve(error.message);
    }
  });
  server.listen(0, '127.0.0.1');
  try {
    await once(server, 'listening');
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    const errors = [];
    let interceptions = 0;
    for (let index = 0; index < 10; index++) {
      flight = { entered: Promise.withResolvers(), release: Promise.withResolvers(), handled: Promise.withResolvers() };
      const remove = await temporaryPageRoute(page, '**/proof?*', route => {
        interceptions++;
        return route.fallback();
      });
      const read = page.evaluate(async index => (await fetch('/proof?' + index)).text(), index);
      await flight.entered.promise;
      try {
        await remove();
      } finally {
        flight.release.resolve();
      }
      const error = await flight.handled.promise;
      if (error) errors.push(error);
      assert.equal(await read, 'ok');
      assert.equal(interceptions, index + 1);
      assert.equal(hits.get('/proof?' + index), 1);
    }
    assert.deepEqual([...new Set(errors)], [], `${errors.length}/10 requests were handled twice`);
  } finally {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});
