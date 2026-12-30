// Edge Function `ingest`. verify_jwt is off (supabase/config.toml):
// callers authenticate with their per-source x-ingest-key.
import postgres from "postgres";
import { makeHandler } from "./handler.ts";

const env = (name: string) => {
  const v = Deno.env.get(name);
  if (!v) throw new Error(`missing env ${name}`);
  return v;
};

// One small pool per worker, reused across requests. prepare: false keeps it
// compatible with a transaction-mode pooler URL.
const sql = postgres(env("SUPABASE_DB_URL"), { max: 2, prepare: false, idle_timeout: 20, connect_timeout: 5 });

Deno.serve(makeHandler({
  sql,
  storageUrl: `${env("SUPABASE_URL")}/storage/v1`,
  serviceKey: env("SUPABASE_SERVICE_ROLE_KEY"),
}));
