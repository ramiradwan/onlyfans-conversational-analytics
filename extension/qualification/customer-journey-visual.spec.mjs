import { test, expect } from '@playwright/test';
import { SURFACE_STATES, renderSurfaceState } from './surface-fixtures.mjs';

for (const [name, state] of Object.entries(SURFACE_STATES)) {
  for (const scheme of ['light', 'dark']) {
    for (const width of [1440, 390, 320]) {
      test(`visual state: ${name} ${scheme} ${width}`, async ({ page }, testInfo) => {
        const errors = [];
        page.on('pageerror', (error) => errors.push(error.message));
        await page.setViewportSize({ width, height: 900 });
        await page.emulateMedia({ colorScheme: scheme });
        await renderSurfaceState(page, state);
        if (state.surface === 'setup') {
          await expect(page.locator('main h1.visually-hidden')).toHaveCount(1);
          await expect(page.locator('main h2:visible').first()).toBeVisible();
        } else {
          await expect(page.locator('h1')).toBeVisible();
        }
        expect(await page.evaluate(() => Math.max(document.body.scrollWidth, document.documentElement.scrollWidth) - innerWidth)).toBeLessThanOrEqual(1);
        if (['preview', 'preview_complete', 'paused', 'reload_required'].includes(name)) {
          await expect(page.locator('#preview-metrics')).toBeVisible();
          await expect(page.locator('#preview-summary')).toBeVisible();
          await expect(page.locator('#mode-choice')).toBeHidden();
          await expect(page.locator('#journey-badge')).toHaveText(
            name === 'paused' ? 'Paused' : name === 'reload_required' ? 'Not counting' : 'Preview');
          await expect(page.locator('#preview-summary dd')).toHaveText(['128', '80', '48', '24']);
          await expect(page.locator('#preview-chart')).toBeHidden();
          await expect(page.locator('#reopen-background-tab')).toBeHidden();
        }
        if (['full_ready', 'desktop_controlled'].includes(name)) {
          await expect(page.locator('#full-status')).toBeVisible();
          await expect(page.locator('#ready-details')).toBeVisible();
          await expect(page.locator('#desktop-entry-title')).toHaveText('Full analytics is on');
          await expect(page.locator('#desktop-status')).toHaveText('Connected');
          await expect(page.locator('#pause-full')).toBeVisible({ visible: !state.desktopControl });
          await expect(page.locator('#desktop-control-note')).toBeVisible({ visible: Boolean(state.desktopControl) });
        }
        if (state.surface === 'setup') await expect(page.locator('#companion-pairing, #delete-local-data')).toHaveCount(0);
        if (state.surface === 'setup') await expect(page.locator('#pairing-code, #setup-progress')).toHaveCount(0);
        expect(errors).toEqual([]);
        const path = testInfo.outputPath(`${state.surface}-${name}-${scheme}-${width}.png`);
        await page.screenshot({ path, fullPage: true });
        await testInfo.attach('surface', { path, contentType: 'image/png' });
      });
    }
  }
}

for (const scheme of ['light', 'dark']) {
  for (const width of [1440, 390, 320]) {
    for (const size of [16, 32]) {
      test(`daily Preview counts fit at ${width}px with ${size}px text in ${scheme}`, async ({ page }, info) => {
        await page.setViewportSize({ width, height: 900 });
        await page.emulateMedia({ colorScheme: scheme, reducedMotion: 'reduce' });
        await page.clock.setFixedTime(new Date('2026-03-10T00:01:00Z'));
        const counts = [4, 8, 2, 1, 6, 0, 3];
        const days = counts.map((count, index) => ({
          day: `2026-03-${String(index + 4).padStart(2, '0')}`, message_observations: count,
          inbound_observations: Math.ceil(count / 2), outbound_observations: Math.floor(count / 2),
        })).filter(day => day.message_observations);
        await renderSurfaceState(page, { ...SURFACE_STATES.preview, preview: {
          message_observations: 24, chat_observations: 7, inbound_observations: 13, outbound_observations: 11,
          days, limited: true,
        } });
        await page.evaluate(px => { document.documentElement.style.fontSize = px + 'px'; }, size);
        await expect(page.locator('#preview-limit')).toBeVisible();
        await expect(page.locator('#preview-days b')).toHaveText(counts.map(String));
        await expect(page.locator('#preview-summary dd')).toHaveText(['24', '13', '11', '7']);
        const layout = await page.locator('#preview-days li').evaluateAll(rows => rows.map(row => {
          const [date, count, bar] = [...row.children].map(element => element.getBoundingClientRect());
          const box = row.getBoundingClientRect();
          const singleLine = date.height <= Math.ceil(parseFloat(getComputedStyle(row.querySelector('time')).lineHeight));
          const fits = singleLine && [date, count, bar].every(rect => rect.left >= box.left && rect.right <= box.right
            && rect.top >= box.top && rect.bottom <= box.bottom);
          const separate = (a, b) => a.bottom <= b.top || b.bottom <= a.top || a.right <= b.left || b.right <= a.left;
          return { fits, separate: separate(date, count) && separate(date, bar) && separate(count, bar),
            width: bar.width, height: bar.height };
        }));
        const dimension = width === 1440 ? 'height' : 'width';
        expect(layout[1][dimension]).toBeGreaterThan(0);
        for (const [index, row] of layout.entries()) {
          expect(row.fits && row.separate, `day ${index + 1}`).toBe(true);
          expect(row[dimension]).toBeCloseTo(layout[1][dimension] * counts[index] / 8, 1);
        }
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
        await page.screenshot({ path: info.outputPath('preview-daily.png'), fullPage: true });
      });
    }
  }
}
