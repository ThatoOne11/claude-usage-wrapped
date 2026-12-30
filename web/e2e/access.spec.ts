import { expect, test } from '@playwright/test';
import { mailCount, signInByEmail } from './helpers';

const API = process.env.SMOKE_API_URL!, ANON = process.env.SMOKE_ANON_KEY!;

test('anon reads nothing from the views', async ({ request }) => {
  for (const v of ['v_chat_cost', 'v_orchestrator_run', 'v_compaction_size', 'v_chat_size_series', 'chats']) {
    const r = await request.get(`${API}/rest/v1/${v}?select=*&limit=1`, { headers: { apikey: ANON, Authorization: `Bearer ${ANON}` } });
    expect(r.status(), v).toBeGreaterThanOrEqual(400);
  }
});

test('an email with no account gets the same answer and no email (no enumeration)', async ({ page }) => {
  await page.goto('/');
  await page.getByLabel('Email').fill('stranger@dash.test');
  await page.getByRole('button', { name: 'Send me a link' }).click();
  await expect(page.getByRole('heading', { name: 'Check your email' })).toBeVisible();
  await page.waitForTimeout(1000);
  expect(await mailCount('stranger@dash.test')).toBe(0);
});

test('an expired link says so and is cleaned from the URL', async ({ page }) => {
  await page.goto('/?error=access_denied&error_code=otp_expired&error_description=Email+link+is+invalid+or+has+expired#overview');
  await expect(page.getByRole('alert')).toHaveText('That link has expired or was already used. Request a new one.');
  expect(new URL(page.url()).search).toBe('');
  expect(page.url()).not.toContain('error');
});

test('a used link can\'t sign in twice', async ({ page, browser }) => {
  const link = await signInByEmail(page, 'owner@dash.test');
  await expect(page.getByRole('navigation', { name: 'Sections' })).toBeVisible();
  const ctx = await browser.newContext();
  const again = await ctx.newPage();
  await again.goto(link);
  await expect(again.getByRole('alert')).toHaveText('That link has expired or was already used. Request a new one.');
  await expect(again.getByRole('navigation', { name: 'Sections' })).toHaveCount(0);
  expect(again.url()).not.toContain('error');
  await ctx.close();
});

test('another signed-in user sees no data', async ({ page }) => {
  await signInByEmail(page, 'other@dash.test');
  await expect(page.getByRole('heading', { name: 'No data for this account' })).toBeVisible();
  await expect(page.getByRole('navigation', { name: 'Sections' })).toHaveCount(0);
});

// Its own sign-in: signing out revokes the session, which the other specs reuse.
test('the session persists on the device, and sign out clears it', async ({ page }) => {
    await signInByEmail(page, 'owner@dash.test');
    await page.goto('/#spending');
    await expect(page.getByText(/Where it went/)).toBeVisible();
    await page.reload();
    await expect(page.getByText(/Where it went/)).toBeVisible();
    await page.getByRole('button', { name: 'Sign out' }).click();
    await expect(page.getByRole('button', { name: 'Send me a link' })).toBeVisible();
    // The dashboard is unmounted: a tab link no longer renders or reads anything.
    const reads: string[] = [];
    page.on('request', (r) => { if (r.url().includes('/rest/v1/')) reads.push(r.url()); });
    await page.evaluate(() => { location.hash = '#size'; });
    await page.waitForTimeout(500);
    expect(reads).toEqual([]);
    await expect(page.getByRole('button', { name: 'Send me a link' })).toBeVisible();
    await page.reload();
    await expect(page.getByRole('button', { name: 'Send me a link' })).toBeVisible();
});
