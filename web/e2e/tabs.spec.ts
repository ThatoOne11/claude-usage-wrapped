import { expect, test } from '@playwright/test';

test.use({ storageState: 'e2e/.auth/owner.json' });

// The seed has chats from 1 Sep to 6 Dec 2026. "Last week" moves with the real date, so the Overview
// tests pick their week from the calendar (a day's cell jumps to its week) rather than assuming one.

test('shell: tabs, the API-price note, one visible Sign out', async ({ page }) => {
  await page.goto('/#overview');
  await expect(page.getByRole('navigation', { name: 'Sections' }).getByRole('link')).toHaveText(['Overview', 'Spending', 'Chats', 'Size']);
  await expect(page.getByText('$ = value at API prices, not your plan bill')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Sign out' })).toHaveCount(1);
});

test('Overview: week stepper, a bar per day, the calendar jumps to a week', async ({ page }) => {
  await page.goto('/#overview');
  await expect(page.locator('#wname')).toHaveText('Last week');
  await expect(page.locator('#dbars button')).toHaveCount(7);
  await page.getByRole('button', { name: 'Previous week' }).click();
  await expect(page.locator('#wname')).toContainText('Week of');
  await page.getByRole('button', { name: 'Next week' }).click();
  await expect(page.locator('#wname')).toHaveText('Last week');
  // 1 Sep 2026 is a Tuesday: the first column starts at Mon 31 Aug, which is an empty placeholder.
  await expect(page.locator('#calw').getByRole('button', { name: /^Mon 31 Aug:/ })).toHaveCount(0);
  await page.locator('#calw').getByRole('button', { name: /^Tue 1 Dec:/ }).click();
  await expect(page.locator('#dbars button').first()).toHaveAttribute('aria-label', /^Mon 30 Nov: \$/);
  await expect(page.locator('#dbars button[aria-pressed="true"]')).toHaveAttribute('aria-label', /^Tue 1 Dec:/);
  await expect(page.locator('#dayh')).toContainText('Tue 1 Dec ·');
});

test('Overview: the week\'s weekly report is the "Claude says" line, the rest folds away', async ({ page }) => {
  await page.goto('/#overview');
  await page.locator('#calw').getByRole('button', { name: /^Tue 1 Dec:/ }).click();
  const ins = page.getByRole('region', { name: 'Insights' });
  await expect(ins.locator('.say')).toHaveText('Claude says · Last week: 7 chats worth $412, about the same as the week before.');
  await expect(ins.getByText('Two long chats passed 40 prompts.')).toBeHidden();
  await ins.getByText('Read the full report').click();
  await expect(ins).toContainText('Two long chats passed 40 prompts.');
  await expect(ins).toContainText('Orchestrator skill: Hand off to a new chat after 35 prompts.');
  await expect(ins).toContainText('Saved as a proposal');
  await page.locator('#calw').getByRole('button', { name: /^Tue 24 Nov:/ }).click();
  await expect(ins.locator('.say')).toContainText('The week of 23 Nov: 6 chats worth $398.');
  await expect(ins.locator('#rep')).toHaveCount(0); // a summary-only report has nothing to fold
});

test('Overview: the receipt lists the week day by day', async ({ page }) => {
  await page.goto('/#overview');
  await page.locator('#calw').getByRole('button', { name: /^Tue 1 Dec:/ }).click();
  await page.getByRole('button', { name: 'View receipt' }).click();
  const r = page.getByRole('dialog', { name: 'Week receipt' });
  await expect(r).toBeVisible();
  await expect(r).toContainText('CLAUDE USAGE');
  await expect(r.locator('.rl')).toHaveCount(7);
  await expect(r.locator('.rl').first()).toContainText('MON 30 NOV');
  await expect(r).toContainText('TOTAL');
  await r.getByRole('button', { name: 'Close' }).click();
  await expect(r).toBeHidden();
});

test('Spending: Project first, with the #16 gap row; chips switch the split; top chats', async ({ page }) => {
  await page.goto('/#spending');
  await expect(page.getByText(/Where it went · since 1 Sep/)).toBeVisible();
  await expect(page.getByRole('button', { name: 'Project' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('.rows')).toContainText('No repo recorded');
  await expect(page.locator('.rows')).toContainText('recipe-box');
  await page.getByRole('button', { name: 'Environment' }).click();
  await expect(page.locator('.rows')).toContainText('Cloud · work');
  await page.getByRole('button', { name: 'Model' }).click();
  await expect(page.locator('.rows')).toContainText('Opus 5.5');
  await page.getByRole('button', { name: 'Chat type' }).click();
  await expect(page.locator('.rows')).toContainText('Orchestrator');
  await expect(page.getByRole('heading', { name: 'Most expensive chats' })).toBeVisible();
  await expect(page.locator('.topl li')).toHaveCount(5);
});

test('Chats: version comparison, then tap an orchestrator chat for its split', async ({ page }, info) => {
  await page.goto('/#runs');
  await expect(page.getByRole('heading', { level: 1 })).toContainText('× cheaper');
  await expect(page.getByRole('img', { name: /^Average per chat by skill version: Before \$/ })).toBeVisible();
  const sel = page.locator('#runs button[aria-pressed="true"]');
  await expect(sel).toContainText('Fix ticket 2402 tests');
  await expect(sel).toContainText('12 builder chats');
  if (info.project.name === 'phone') {
    await expect(sel.locator('.rx')).toContainText('Orchestrator $');
    await expect(page.locator('#bd')).toBeHidden();
  } else {
    await expect(page.locator('#bd')).toContainText('Fix ticket 2402 tests');
    await expect(page.locator('#bd')).toContainText('Builders $');
  }
  await page.locator('#runs button').nth(2).click();
  await expect(page.locator('#runs button').nth(2)).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('#runs button').nth(2)).toContainText('3 builder chats');
});

test('Insights: every tab has exactly 3 fact cards and one "Claude says" line', async ({ page }) => {
  for (const tab of ['overview', 'spending', 'runs', 'size']) {
    await page.goto(`/#${tab}`);
    await expect(page.locator('.tips .tip'), tab).toHaveCount(3);
    await expect(page.locator('.tips .say'), tab).toHaveCount(1);
    await expect(page.locator('.tips .say'), tab).toContainText('Claude says ·');
  }
  await page.goto('/#runs');
  await expect(page.locator('.tips .tip').nth(2)).toContainText('Passed 40 prompts');
});

test('Spending and Chats show Claude\'s line from last week\'s report; Size, without one, keeps the rule-based line', async ({ page }) => {
  await page.goto('/#spending');
  await expect(page.locator('.tips .say')).toHaveText('Claude says · Last week: $412, most of it on this dashboard.');
  await page.goto('/#runs');
  await expect(page.locator('.tips .say')).toHaveText('Claude says · Last week: 2 orchestrator chats, 5 builder chats.');
  await page.goto('/#size');
  await expect(page.locator('.tips .say')).toHaveText(/^Claude says · Start a fresh chat around \d+K to skip a compact\.$/);
});

test('Size: the 6 Dec auto-compact shows with its chat size (done test), and tapping one draws it', async ({ page }) => {
  await page.goto('/#size');
  await expect(page.getByText('Your chats auto-compact at about')).toBeVisible();
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('367K');
  const row = page.locator('#comp button', { hasText: '6 Dec' });
  await expect(row).toContainText('367K');
  await expect(row).toHaveAttribute('aria-pressed', 'true'); // the newest is open first
  await expect(page.locator('#sz polyline')).toBeVisible();
  await expect(page.locator('#sz line.mid')).toHaveCount(1); // the dashed middle line
  await expect(page.locator('#sz')).toHaveAttribute('aria-label', /grew to 367K before compacting$/);
  await page.locator('#comp button', { hasText: '2 Dec' }).click();
  await expect(page.locator('#szd h2')).toContainText('Seed chat 93');
  await expect(page.locator('#sz')).toHaveAttribute('aria-label', 'Seed chat 93 grew to 482K before compacting');
  await expect(page.locator('#comp button')).toHaveCount(4); // the manual compact is left out
});

test('tabs keep their state and the hash routes back and forward', async ({ page }) => {
  await page.goto('/#spending');
  await page.getByRole('button', { name: 'Environment' }).click();
  await page.getByRole('link', { name: 'Size' }).click();
  await expect(page).toHaveURL(/#size$/);
  await page.goBack();
  await expect(page.getByRole('button', { name: 'Environment' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByRole('link', { name: 'Spending' })).toHaveAttribute('aria-current', 'page');
});

test('reduced motion: everything is placed in its final state', async ({ browser }) => {
  const ctx = await browser.newContext({ storageState: 'e2e/.auth/owner.json', reducedMotion: 'reduce' });
  const page = await ctx.newPage();
  await page.goto('/#overview');
  await page.locator('.tips .tip').first().waitFor();
  const anims = await page.evaluate(() => document.getAnimations().length);
  expect(anims).toBe(0);
  await ctx.close();
});
