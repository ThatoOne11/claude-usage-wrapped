// Edge Function `insights`. verify_jwt is off (supabase/config.toml):
// the weekly scheduled task authenticates with its own x-ingest-key, a source
// of kind 'insights'. Ingest keys don't work here, and this key doesn't work
// on `ingest`.
import postgres from "postgres";
import { makeHandler } from "./handler.ts";

const url = Deno.env.get("SUPABASE_DB_URL");
if (!url) throw new Error("missing env SUPABASE_DB_URL");

const sql = postgres(url, { max: 2, prepare: false, idle_timeout: 20, connect_timeout: 5 });

Deno.serve(makeHandler({ sql }));
