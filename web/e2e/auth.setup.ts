import { expect, test as setup } from '@playwright/test';
import { signInByEmail } from './helpers';

setup('owner signs in with a magic link', async ({ page }) => {
  await signInByEmail(page, 'owner@dash.test');
  await expect(page.getByRole('navigation', { name: 'Sections' })).toBeVisible();
  await expect(page).toHaveURL(/#overview$/);
  expect(page.url()).not.toContain('code=');
  await page.context().storageState({ path: 'e2e/.auth/owner.json' });
});
