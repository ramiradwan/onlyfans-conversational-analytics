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
        if (['preview', 'paused'].includes(name)) {
          await expect(page.locator('#preview-metrics')).toBeVisible();
          await expect(page.locator('#preview-summary')).toBeVisible();
          await expect(page.locator('#mode-choice')).toBeHidden();
        }
        if (['full_ready', 'desktop_controlled'].includes(name)) {
          await expect(page.locator('#full-status')).toBeVisible();
          await expect(page.locator('#ready-details')).toBeVisible();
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
