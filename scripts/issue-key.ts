// Issue (or rotate, or revoke) the ingest key for one source.
//
//   DB_URL=<postgres url> deno run --allow-net --allow-env scripts/issue-key.ts <source>
//   DB_URL=<postgres url> deno run --allow-net --allow-env scripts/issue-key.ts <source> --revoke
//
// Makes a random key, stores only its sha256 in public.sources (creating the
// row or replacing the previous key, which stops working at once) and prints
// the raw key ONCE on stdout. Nothing else is printed to stdout, the key is
// never written anywhere else, and it can't be recovered later: re-issue to
// replace it. Sources: laptop, cloud-default, cloud-work,
// cloud-side, backfill (ingest keys), and insights (ticket #7: the
// weekly report's key, kind 'insights'; it works only on the insights
// function, and ingest keys don't work there).
import postgres from "postgres";

const SOURCES = ["laptop", "cloud-default", "cloud-work", "cloud-side", "backfill", "insights"];
const INSIGHTS = "insights";

const [name, flag] = Deno.args;
if (!name || !/^[a-z0-9-]{1,40}$/.test(name) || (flag !== undefined && flag !== "--revoke")) {
  console.error("usage: issue-key.ts <source> [--revoke]   (source: lowercase letters, digits, dashes)");
  Deno.exit(2);
}
if (!SOURCES.includes(name)) console.error(`note: "${name}" is not one of: ${SOURCES.join(", ")}`);

const dbUrl = Deno.env.get("DB_URL");
if (!dbUrl) {
  console.error("set DB_URL (local: `supabase status -o env` → DB_URL)");
  Deno.exit(2);
}
console.error(`database host: ${new URL(dbUrl).hostname}`);

const sql = postgres(dbUrl, { max: 1, prepare: false, onnotice: () => {} });
try {
  if (flag === "--revoke") {
    const rows = await sql`update public.sources set revoked_at = now() where name = ${name} and revoked_at is null returning id`;
    console.error(rows.length ? `revoked ${name}` : `no active key for ${name}`);
  } else {
    const bytes = crypto.getRandomValues(new Uint8Array(32));
    const key = "cudik_" + btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(key)));
    const hash = Array.from(digest, (b) => b.toString(16).padStart(2, "0")).join("");
    const kind = name === INSIGHTS ? "insights" : "ingest";
    const [row] = await sql`
      insert into public.sources (name, key_hash, kind) values (${name}, ${hash}, ${kind})
      on conflict (name) do update set key_hash = excluded.key_hash, kind = excluded.kind, revoked_at = null, created_at = now()
      returning (xmax <> 0) as replaced`;
    console.error(row.replaced ? `replaced the key for ${name} (the old key no longer works)` : `created source ${name}`);
    console.log(key);
  }
} finally {
  await sql.end();
}
