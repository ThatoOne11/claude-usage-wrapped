import { expect, type Page } from '@playwright/test';

const MAILPIT = process.env.SMOKE_MAILPIT_URL ?? 'http://127.0.0.1:54324';

interface MailList { messages: { ID: string; Created: string }[] }

/** Newest magic-link URL sent to `email` after `since`, read from the local Mailpit inbox. */
async function magicLink(email: string, since: number): Promise<string> {
  for (let i = 0; i < 40; i++) {
    const list = (await (await fetch(`${MAILPIT}/api/v1/search?query=${encodeURIComponent('to:' + email)}`)).json()) as MailList;
    const msg = list.messages.find((m) => Date.parse(m.Created) >= since - 2000);
    if (msg) {
      const body = (await (await fetch(`${MAILPIT}/api/v1/message/${msg.ID}`)).json()) as { HTML: string; Text: string };
      const url = (body.HTML + ' ' + body.Text).match(/https?:\/\/[^\s"'<>]+\/auth\/v1\/verify[^\s"'<>]*/)?.[0];
      if (url) return url.replace(/&amp;/g, '&');
    }
    await new Promise((r) => setTimeout(r, 250));
  }
  throw new Error(`no magic link for ${email}`);
}

/** Sign in the way the owner does: type the email, open the emailed link. Returns the link. */
export async function signInByEmail(page: Page, email: string): Promise<string> {
  await page.goto('/');
  await page.getByLabel('Email').fill(email);
  const since = Date.now();
  await page.getByRole('button', { name: 'Send me a link' }).click();
  await expect(page.getByRole('heading', { name: 'Check your email' })).toBeVisible();
  const link = await magicLink(email, since);
  await page.goto(link);
  return link;
}

/** How many emails Mailpit holds for `email`. */
export async function mailCount(email: string): Promise<number> {
  const list = (await (await fetch(`${MAILPIT}/api/v1/search?query=${encodeURIComponent('to:' + email)}`)).json()) as MailList;
  return list.messages.length;
}
