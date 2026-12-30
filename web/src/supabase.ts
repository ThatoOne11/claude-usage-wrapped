import { createClient } from '@supabase/supabase-js';

// Only the project URL and the anon / publishable key reach the browser (build env vars).
// Every read goes through the signed-in user's session; the database lets only the owner see rows.
const url = import.meta.env.VITE_SUPABASE_URL as string | undefined;
const key = import.meta.env.VITE_SUPABASE_ANON_KEY as string | undefined;

export const configured = Boolean(url && key);

export const supabase = createClient(url || 'https://invalid.local', key || 'missing', {
  auth: {
    // PKCE: the magic link comes back with ?code=…, which leaves the #tab routing alone.
    flowType: 'pkce',
    persistSession: true,
    autoRefreshToken: true,
    detectSessionInUrl: true,
  },
});
