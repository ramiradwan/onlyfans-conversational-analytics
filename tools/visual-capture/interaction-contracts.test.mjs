import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { chromium } from 'playwright';

import { contrastAgainst, inks, photograph } from './appearance-contracts.mjs';
import { inspectInteractions } from './interaction-contracts.mjs';

let browser;
before(async () => { browser = await chromium.launch(); });
after(async () => { await browser?.close(); });

const TINTS = `
  body { background: oklch(96.8% 0.005 78); margin: 40px; font: 14px Arial; }
  button, a, [role] { display: block; width: 160px; padding: 10px; margin: 20px; border: 0; background-color: transparent; color: #222; text-align: start; }
  [aria-pressed="true"], [aria-current] { background-color: oklch(95% 0.011 183); }
  .on:hover, .on:focus-visible { background-image: linear-gradient(#0000000f, #0000000f); }
  .on:active { background-image: linear-gradient(#00000017, #00000017); }
  .on:focus-visible { outline: 2px solid #0f7a72; outline-offset: 2px; }`;

async function inspect(html, css = '', seen) {
  const page = await browser.newPage();
  try {
    await page.setContent(`<!doctype html><style>${TINTS}${css}</style>${html}`);
    return { ...await inspectInteractions(page, seen),
      clicked: await page.evaluate(() => [document.title, location.hash, document.querySelector('input')?.checked]) };
  } finally { await page.close(); }
}

test('finds what can be clicked by its tag or role, one of each look, and clicks nothing', async () => {
  const seen = new Set();
  const { parts, faults, clicked } = await inspect(`<button class="on" onclick="document.title = 'clicked'">One</button><button class="on">Two</button><a class="on" href="#there">Link</a>
    <div role="tab" tabindex="0" class="on">Tab</div><div role="note">Text</div><button disabled>Off</button>
    <button class="on" aria-pressed="true">Chosen</button><div aria-hidden="true"><button>Behind</button></div><div role="button" style="cursor:help">Help</div>
    <label class="on" style="position:relative;display:block;width:20px;height:20px;background-color:white">
      <input type="checkbox" style="position:absolute;opacity:0;margin:0;width:20px;height:20px"></label>`,
  'label:has(:focus-visible) { outline: 2px solid #0f7a72; }', seen);
  assert.deepEqual(parts.map(({ name, chosen }) => [name, chosen]), [['One', false], ['Link', false], ['Tab', false], ['Chosen', true], ['input', false]]);
  assert.deepEqual(faults, []);
  assert.deepEqual(clicked, ['', '', false]);
  assert.deepEqual((await inspect('<button class="on">Three</button><button class="on" style="color:#333">New ink</button>', '', seen)).parts.map(({ name }) => name), ['New ink']);
  // The same look at the edge of a scroll area may lose a side of its ring.
  assert.deepEqual((await inspect('<div style="overflow-x:auto"><button class="on" style="margin:20px 0">Edge</button></div>', '', seen)).parts.map(({ name }) => name), ['Edge']);
});

test('sees a ring that passes over a letter', async () => {
  const letter = '<b style="position:absolute;z-index:-1;left:12px;top:14px;width:8px;height:8px;background:#555"></b>';
  assert.deepEqual((await inspect(`<div style="position:relative">${letter}<button class="on">Beside words</button></div>`)).faults, []);
});

const segments = '<div style="display:flex;background:#141816"><button class="on" aria-pressed="true">All</button><button class="on">Unread</button></div>';
const DARK = `button { color: white; } .on:focus-visible { outline-color: #84b8b1; } .on:hover, .on:focus-visible { background-image: linear-gradient(#ffffff12, #ffffff12); }
  .on:active { background-image: linear-gradient(#ffffff1f, #ffffff1f); }`;
test('keeps the chosen segment ahead of its neighbour, and a pale hue ahead of a grey', async () => {
  assert.deepEqual((await inspect(segments, DARK + '[aria-pressed="true"] { background-color: #383f3c; }')).faults, []);
  const { parts, faults } = await inspect('<nav><a class="on" href="#a" aria-current="page">Home</a><a class="on" href="#b">Inbox</a></nav><a class="on" href="#c" style="color:#333">Help</a>');
  assert.deepEqual(parts.map(({ name, beside }) => [name, beside?.name]), [['Home', undefined], ['Inbox', 'Home'], ['Help', undefined]]);
  assert.deepEqual(faults, []);
});

const chosen = '<a class="on" href="#here" aria-current="location">Section</a>';
for (const [name, html, css, expected] of [
  ['an opaque hover takes the fill of the chosen section', chosen, '[aria-current].on:hover { background: oklch(97.5% 0.005 183); }', /looks less chosen when pointed at/],
  ['a chosen thing loses its border', chosen, '[aria-current] { border: 1px solid #0f7a72; } [aria-current]:hover { border-color: transparent; }', /looks less chosen when pointed at/],
  ['a neighbour gets lighter than the chosen segment', segments, DARK + '[aria-pressed="true"] { background-color: #1c211f; }', /“Unread” looks more chosen than “All” when pointed at/],
  ['pointing changes nothing', '<button class="on">Quiet</button>', '.on:hover { background-image: none; }', /shows nothing when pointed at/],
  ['the change is too faint to see', '<button class="on">Quiet</button>', '.on:hover { background-image: none; background-color: oklch(97.5% 0.005 183); }', /shows nothing when pointed at/],
  ['pressing changes nothing', '<button class="on">Flat</button>', '.on:active { background-image: linear-gradient(#0000000f, #0000000f); }', /looks the same pressed as pointed at/],
  ['pointing moves the control', '<button class="on">Jumpy</button>', '.on:hover { transform: translateY(-1px); }', /moves when pointed at/],
  ['the keyboard gets a faint field instead of a ring', '<button class="on">Lost</button>', '.on:focus-visible { outline: 0; }', /has no clear ring for the keyboard/],
  ['a scroll area cuts off one side of the ring', '<div style="overflow-x:auto;padding:10px 10px 10px 0"><button class="on" style="margin:0">Edge</button></div>', '', /no clear ring for the keyboard, only its right and top and bottom/],
  ['the pointer hides the words', '<button class="on" style="background-color:#0f7a72;color:white">Save</button>', '.on:hover { background-image: linear-gradient(white, white); }', /pointed at: “Save” has a contrast of 1\.00:1, below 4\.5:1/],
  ['words over the control lose contrast', '<div style="position:relative;width:160px"><button class="on" style="margin:0" aria-label="Open"><br><br></button><b style="position:absolute;top:8px;pointer-events:none;color:#767676">Label</b></div>', '', /pressed: “Label” has a contrast of 3\.\d+:1, below 4\.5:1/],
]) {
  test(`fails when ${name}`, async () => {
    const { faults } = await inspect(html, css);
    assert(faults.some(fault => expected.test(fault)), faults.join('\n') || 'no fault');
  });
}

test('names a control that something else covers, and leaves out one behind a dialog', async () => {
  const cover = '<div class="cover" style="position:fixed;inset:0"></div>';
  const { controls, faults } = await inspect(`<button class="on">Save</button>${cover}`);
  assert.equal(controls, 0);
  assert.deepEqual(faults, ['“Save” can\'t be reached: <div class="cover"> lies over it']);
  // A drawer that still opens has its controls beside the page.
  assert.match((await inspect('<nav style="position:fixed;left:-300px"><button class="on">Home</button></nav>')).faults.join(), /“Home” can't be reached: its middle is out of view/);
  // The middle of this link lies between its two lines.
  const wrapped = await inspect('<p style="width:200px;line-height:40px"><span style="padding-left:160px"></span><a class="on" style="display:inline;padding:0" href="#x">two lines</a></p>');
  assert.deepEqual([wrapped.controls, wrapped.faults], [1, []]);
  const dialog = await inspect('<button class="on">Behind</button><dialog><button class="on">In front</button></dialog><script>document.querySelector("dialog").showModal()</script>');
  assert.deepEqual([dialog.controls, dialog.parts[0].name, dialog.faults], [1, 'In front', []]);
});

/** Buttons as the extension and the setup pages have them, with the stylesheets of the product. */
const product = (...sheets) => sheets.map(sheet => `<link rel="stylesheet" href="${new URL('../../' + sheet, import.meta.url)}">`).join('');
const PRODUCT_PAGES = {
  'the extension popup': product('extension/popup.css')
    + '<main><section><button class="text-button">Details</button><button class="primary">Continue</button><button class="secondary outlined">Later</button><button class="danger outlined">Delete</button></section></main>',
  'the extension setup': product('extension/popup.css', 'extension/setup.css')
    + '<main class="onboarding-workspace"><button id="pause" class="secondary">Pause</button><button id="journey-primary" data-action="review_full" class="primary">Review</button></main>',
  'the shared setup': product('frontend/shared-setup/shell.css', 'frontend/shared-setup/providers.css')
    + `<main><button>Continue</button><button class="secondary">Back</button><div class="provider-choices">
      <button class="provider-button" data-provider="google">Google</button><button class="provider-button" data-provider="default">Other</button></div></main>`,
};
test('measures a link that wraps by its lines, not by the width of the paragraph', async () => {
  const css = 'p { width: 600px; line-height: 20px; } p a { display: inline; padding: 0; color: #0f7a72; } p a:hover { text-decoration-thickness: 2px; } p a:active { color: #222; }';
  const { controls, faults } = await inspect('<p><span style="padding-left:540px"></span><a class="on" style="background:none" href="#x">two short lines</a></p>', css);
  assert.deepEqual([controls, faults], [1, []]);
});

test('the link in the footer of the extension setup is as wide as its words, and pointing at it shows', async () => {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  try {
    await page.goto(new URL('../../desktop/shell/unavailable.html', import.meta.url).href);
    await page.setContent(`<!doctype html>${product('extension/popup.css', 'extension/setup.css')}<body class="onboarding-workspace"><main></main>
      <footer class="onboarding-footer"><span>Independent software.</span><a href="#notice">Extension Privacy Notice</a></footer>`, { waitUntil: 'load' });
    const targets = await page.locator('footer a').evaluate(link => {
      const range = document.createRange();
      range.selectNodeContents(link);
      const { left, right, top, height } = range.getBoundingClientRect();
      const hitsLink = x => document.elementFromPoint(x, top + height / 2) === link;
      return { onText: hitsLink((left + right) / 2), besideText: hitsLink(right + 4) };
    });
    assert.deepEqual(targets, { onText: true, besideText: false });
    const { controls, faults } = await inspectInteractions(page);
    assert.deepEqual([controls, faults], [1, []]);
  } finally { await page.close(); }
});

for (const [place, html] of Object.entries(PRODUCT_PAGES)) for (const colorScheme of ['light', 'dark']) {
  test(`a button of ${place} looks the same pressed by a key or the pointer, stays readable, and shows nothing when it is disabled, in ${colorScheme}`, async () => {
    const page = await browser.newPage({ colorScheme, reducedMotion: 'reduce' });
    try {
      // The stylesheets are files, and only a page that is a file may load them.
      await page.goto(new URL('../../desktop/shell/unavailable.html', import.meta.url).href);
      await page.setContent('<!doctype html>' + html, { waitUntil: 'load' });
      const look = (button) => button.evaluate(node => {
        const { color, backgroundColor, backgroundImage, borderColor, boxShadow } = getComputedStyle(node);
        return [color, backgroundColor, backgroundImage, borderColor, boxShadow].join(' ');
      });
      for (const button of await page.locator('button').all()) {
        const name = await button.innerText(), rest = await look(button);
        await button.focus();
        await page.keyboard.down('Space');
        assert.notEqual(await look(button), rest, `${name} shows no press`);
        for (const { ink, backdrop } of await inks(button, await photograph(button))) {
          const contrast = contrastAgainst(ink, backdrop);
          assert(contrast >= 4.5, `${name} has a contrast of ${contrast.toFixed(2)}:1 while a key presses it`);
        }
        const keyPress = await look(button);
        await page.keyboard.up('Space');
        await button.hover();
        await page.mouse.down();
        assert.equal(await look(button), keyPress, `${name} looks different under a key and under the pointer`);
        await page.mouse.up();
        await page.mouse.move(0, 0);
        await button.evaluate(node => { node.disabled = true; });
        const off = await look(button);
        await button.hover({ force: true });
        assert.equal(await look(button), off, `${name} is disabled and changes when pointed at`);
        await page.mouse.down();
        assert.equal(await look(button), off, `${name} is disabled and changes when pressed`);
        await page.mouse.up();
        await page.mouse.move(0, 0);
      }
    } finally { await page.close(); }
  });
}
