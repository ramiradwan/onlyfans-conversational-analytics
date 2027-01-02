import { spawn } from 'node:child_process';
import { setTimeout as delay } from 'node:timers/promises';

import { chromium } from '@playwright/test';

/**
 * Chromium doesn't preload pages in a tab that has a debugger, and Playwright attaches to every tab.
 * This starts the same Chromium without a window over a private pipe. It attaches only to the pages a
 * test names and answers the site's requests from the browser's own session.
 */
export async function launchUnattachedBrowser(userDataDir, extensionDirectory, site, answer) {
  const child = spawn(process.env.OFCA_E2E_BROWSER_EXECUTABLE || chromium.executablePath(), [
    '--headless',
    '--remote-debugging-pipe',
    `--user-data-dir=${userDataDir}`,
    `--disable-extensions-except=${extensionDirectory}`,
    `--load-extension=${extensionDirectory}`,
    '--no-proxy-server',
    '--host-resolver-rules=MAP * ~NOTFOUND',
    '--disable-background-networking',
    // Otherwise a preload starts as a prefetch, which isn't offered to this pipe's request interception.
    '--disable-features=Prerender2FallbackPrefetchSpecRules',
    '--disable-component-update',
    '--disable-default-apps',
    '--disable-sync',
    '--lang=en-US',
    '--no-default-browser-check',
    '--no-first-run',
    // An elevated Windows account would otherwise get a second process without this pipe.
    ...(process.platform === 'win32' ? ['--do-not-de-elevate'] : []),
    'about:blank',
  ], { stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe'], windowsHide: true });
  const closed = new Promise((resolve) => child.once('close', resolve));
  const pending = new Map();
  void closed.then(() => { for (const { reject, method } of pending.values()) reject(new Error(`${method}: the browser closed`)); });
  child.stdio[3].on('error', () => undefined);
  let calls = 0;
  const send = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
    pending.set(++calls, { resolve, reject, method });
    child.stdio[3].write(`${JSON.stringify({ id: calls, method, params, sessionId })}\0`);
  });
  const receive = ({ id, method, params, result, error }) => {
    if (method === 'Fetch.requestPaused') {
      const { requestId, request } = params;
      void Promise.resolve(answer(new URL(request.url))).then(({ status = 200, type = 'application/json', body }) => send('Fetch.fulfillRequest', {
        requestId, responseCode: status, responseHeaders: [{ name: 'content-type', value: type }],
        body: Buffer.from(body).toString('base64'),
      })).catch(() => undefined);
    }
    const call = pending.get(id);
    if (!call) return;
    pending.delete(id);
    if (error) call.reject(new Error(`${call.method}: ${error.message}`));
    else call.resolve(result);
  };
  let unread = Buffer.alloc(0);
  child.stdio[4].on('data', (data) => {
    unread = Buffer.concat([unread, data]);
    for (let end; (end = unread.indexOf(0)) >= 0; unread = unread.subarray(end + 1)) receive(JSON.parse(unread.subarray(0, end)));
  });
  await send('Fetch.enable', { patterns: [{ urlPattern: `${site}/*` }] });

  const open = async (url) => (await send('Target.createTarget', { url })).targetId;
  return {
    open,
    /** Attaches to the page at this address, which the test or the extension has opened. */
    async page(url) {
      for (;;) {
        const { targetInfos } = await send('Target.getTargets');
        const target = targetInfos.find((info) => info.type === 'page' && info.url.startsWith(url));
        if (target) {
          const { sessionId } = await send('Target.attachToTarget', { targetId: target.targetId, flatten: true });
          return async (work, ...args) => {
            const { result, exceptionDetails } = await send('Runtime.evaluate', { expression: `(${work})(...${JSON.stringify(args)})`,
              awaitPromise: true, returnByValue: true, userGesture: true }, sessionId);
            if (exceptionDetails) throw new Error(exceptionDetails.exception?.description ?? exceptionDetails.text);
            return result.value;
          };
        }
        await delay(50);
      }
    },
    async close() {
      const closing = send('Browser.close').catch(() => undefined);
      await Promise.race([closing, delay(5_000, undefined, { ref: false })]);
      if (!await Promise.race([closed.then(() => true), delay(5_000, false, { ref: false })])) child.kill();
      await closed;
    },
  };
}
