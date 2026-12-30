import { test } from '@playwright/test';

test.use({ storageState: 'e2e/.auth/owner.json', reducedMotion: 'reduce' });

for (const tab of ['overview', 'spending', 'runs', 'size']) {
  test(`screenshot ${tab}`, async ({ page }, info) => {
    await page.goto(`/#${tab}`);
    await page.locator('.tips .tip, .tips p').first().waitFor();
    if (tab === 'size') await page.locator('#sz polyline').waitFor();
    await page.evaluate(() => document.fonts.ready);
    await page.screenshot({ path: `e2e/screenshots/${info.project.name}-${tab}.png`, fullPage: true });
  });
}
