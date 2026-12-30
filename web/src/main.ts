import './style.css';
import { loadAll, loadSeries } from './data';
import { esc, sastDate } from './format';
import { buildModel } from './model';
import { configured, supabase } from './supabase';
import { mountDashboard } from './ui';

const app = document.getElementById('app')!;

/** Sign-in: email → magic link. Sign-ups must be off in Supabase Auth; RLS keeps any other account from reading. */
function signIn(error?: string): void {
  app.innerHTML = `<div class="si-wrap"><form class="si" id="si-form" novalidate>
    <span class="brand"><i aria-hidden="true"></i>Claude usage</span>
    <h1>What did I spend?</h1>
    <label for="si-email">Email</label>
    <input id="si-email" name="email" type="email" autocomplete="email" placeholder="you@example.com" required>
    <button type="submit">Send me a link</button>
    ${error ? `<p class="si-err" role="alert">${esc(error)}</p>` : ''}
    <p class="si-note">Only the owner's account can sign in. Open the link on this device.</p></form></div>`;
  const form = app.querySelector<HTMLFormElement>('#si-form')!;
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const email = (form.querySelector<HTMLInputElement>('#si-email')!.value || '').trim();
    if (!email) return signIn('Enter your email.');
    const btn = form.querySelector('button')!;
    btn.disabled = true; btn.textContent = 'Sending…';
    const { error: err } = await supabase.auth.signInWithOtp({
      email,
      options: { shouldCreateUser: false, emailRedirectTo: location.origin + location.pathname },
    });
    // Same answer whether or not the email has an account, so the form doesn't say which emails do.
    // Only a rate limit or a failure to reach Supabase is shown; neither depends on the email.
    if (err?.status === 429) return signIn('Too many tries. Wait a minute, then try again.');
    if (err && (!err.status || err.status >= 500)) return signIn('Could not send the link. Try again.');
    checkEmail(email);
  });
}

const MAIL = '<svg class="si-ic" width="44" height="44" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m3 7 9 6 9-6"/></svg>';
const WARN = '<svg class="si-ic warn" width="44" height="44" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3 2 20h20L12 3Z"/><path d="M12 10v4M12 17h.01"/></svg>';

function checkEmail(to: string): void {
  app.innerHTML = `<div class="si-wrap"><div class="si">${MAIL}<h1>Check your email</h1>
    <p>We sent a link to <b>${esc(to)}</b>. Open it on this device. It works once, for an hour.</p>
    <div class="si-acts"><button type="button" class="si-ghost" id="si-back">Use another email</button></div></div></div>`;
  app.querySelector('#si-back')!.addEventListener('click', () => signIn());
}

/** A full-page message in the sign-in look. `retry` adds a "Try again" button; `alert` marks it as an error. */
function message(title: string, body: string, opts: { signOut?: boolean; retry?: () => void; alert?: boolean; detail?: string } = {}): void {
  const { signOut: out = true, retry, alert = false, detail } = opts;
  app.innerHTML = `<div class="si-wrap"><div class="si"${alert ? ' role="alert"' : ''}>${alert ? WARN : MAIL}<h1>${esc(title)}</h1><p>${esc(body)}</p>
    ${detail ? `<p class="si-note">${esc(detail)}</p>` : ''}
    <div class="si-acts">${retry ? '<button type="button" id="si-retry">Try again</button>' : ''}${out ? '<button type="button" class="si-ghost" id="si-out">Sign out</button>' : ''}</div></div></div>`;
  app.querySelector('#si-out')?.addEventListener('click', signOut);
  if (retry) app.querySelector('#si-retry')!.addEventListener('click', retry);
}

let unmount: (() => void) | null = null;

async function signOut(): Promise<void> {
  unmount?.(); unmount = null;
  await supabase.auth.signOut();
  location.hash = '';
  signIn();
}

/** Skeleton of the dashboard while the views load. */
function loader(): void {
  app.innerHTML = `<div class="ld" aria-busy="true" aria-live="polite"><div class="ld-top"><span></span><span></span></div>
    <div class="ld-hero"><span class="ld-num"></span><p>Adding up…</p></div><span class="ld-card"></span><span class="ld-card tall"></span></div>`;
}

let started = false;
async function dashboard(): Promise<void> {
  if (started) return;
  started = true;
  loader();
  try {
    const raw = await loadAll(supabase);
    if (!raw.chats.length) {
      started = false;
      return message('No data for this account', 'This account can\'t see any usage. Only the owner\'s account can.');
    }
    if (!location.hash) history.replaceState(null, '', '#overview');
    unmount = mountDashboard(app, buildModel(raw, sastDate(new Date())), { loadSeries: (id) => loadSeries(supabase, id), signOut });
  } catch (e) {
    started = false;
    message('Couldn\'t load your numbers', 'Check your connection and try again.',
      { alert: true, retry: () => void dashboard(), detail: e instanceof Error ? e.message : String(e) });
  }
}

/** Demo mode: made-up data, no sign-in and no database (`npm run demo`). */
async function demo(): Promise<void> {
  const { DEMO_TODAY, demoRaw, demoSeries } = await import('./demo');
  if (!location.hash) history.replaceState(null, '', '#overview');
  mountDashboard(app, buildModel(demoRaw(), DEMO_TODAY), { loadSeries: demoSeries });
}

async function boot(): Promise<void> {
  if (import.meta.env.MODE === 'demo') return demo();
  if (!configured) return message('Not set up', 'VITE_SUPABASE_URL and VITE_SUPABASE_ANON_KEY are missing from the build.', { signOut: false, alert: true });
  // A magic link comes back with ?code=… (PKCE); getSession() exchanges it and stores the session on this device.
  // An expired or used link comes back with ?error=…&error_description=… (or the same in the #hash) instead.
  const q = new URLSearchParams(location.search), h = new URLSearchParams(location.hash.slice(1));
  const linkFailed = q.has('error') || q.has('error_description') || h.has('error') || h.has('error_description');
  const { data, error } = await supabase.auth.getSession();
  if (q.has('code') || linkFailed) history.replaceState(null, '', location.pathname + (linkFailed ? '' : location.hash));
  if (linkFailed || (error && q.has('code'))) return signIn('That link has expired or was already used. Request a new one.');
  if (error) return signIn(error.message);
  supabase.auth.onAuthStateChange((event, s) => {
    if (event === 'SIGNED_IN' && s) void dashboard();
    if (event === 'SIGNED_OUT') { started = false; }
  });
  if (data.session) await dashboard();
  else signIn();
}

void boot();
