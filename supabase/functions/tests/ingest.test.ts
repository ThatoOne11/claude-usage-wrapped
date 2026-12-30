// Integration tests for the ingest Edge Function against the local stack.
// Run with scripts/test-ingest.sh (it starts `supabase functions serve`,
// sets the env below and checks the function's log afterwards).
//   INGEST_URL        http://127.0.0.1:<api port>/functions/v1/ingest
//   API_URL           http://127.0.0.1:<api port>
//   DB_URL            postgresql://postgres:postgres@127.0.0.1:<db port>/postgres
//   SERVICE_ROLE_KEY  local service-role key
//   SERVE_LOG         (optional) file holding the function's log output
import { assert, assertEquals } from "@std/assert";
import postgres from "postgres";
import patterns from "../../../shared/secret-patterns.json" with { type: "json" };

const need = (n: string) => {
  const v = Deno.env.get(n);
  if (!v) throw new Error(`set ${n} (use scripts/test-ingest.sh)`);
  return v;
};
const INGEST_URL = need("INGEST_URL");
const API_URL = need("API_URL");
const SERVICE_ROLE_KEY = need("SERVICE_ROLE_KEY");
const sql = postgres(need("DB_URL"), { max: 2, onnotice: () => {} });

const run = crypto.randomUUID().slice(0, 8);
const rid = () => crypto.randomUUID();

async function sha256Hex(s: string) {
  const d = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
  return Array.from(new Uint8Array(d), (b) => b.toString(16).padStart(2, "0")).join("");
}

async function makeSource(name: string, revoked = false) {
  const key = `test_${rid()}${rid()}`;
  const [row] = await sql`
    insert into public.sources (name, key_hash, revoked_at)
    values (${name}, ${await sha256Hex(key)}, ${revoked ? new Date() : null})
    returning id, name`;
  return { key, id: row.id as string, name: row.name as string };
}

const good = await makeSource(`test-good-${run}`);
const revoked = await makeSource(`test-revoked-${run}`, true);

type Json = Record<string, unknown>;

async function post(body: unknown, key: string | null = good.key, raw?: string) {
  const headers: Record<string, string> = { "content-type": "application/json" };
  if (key !== null) headers["x-ingest-key"] = key;
  const res = await fetch(INGEST_URL, { method: "POST", headers, body: raw ?? JSON.stringify(body) });
  const text = await res.text();
  let json: Json = {};
  try {
    json = JSON.parse(text);
  } catch { /* not JSON */ }
  return { status: res.status, json };
}

function envelope(kind: string, data: Json, sentAt = new Date().toISOString(), key = `${kind}:${rid()}`) {
  return { v: 1, kind, idempotency_key: key, sent_at: sentAt, client: { cc_version: "2.1.340", hook_version: "test", os: "darwin" }, data };
}

function turn(cli: string, turnKey: string, requests: Json[], extra: Json = {}) {
  return { cli_session_id: cli, turn_key: turnKey, turn_index: 0, started_at: "2026-12-06T10:00:00Z", ended_at: "2026-12-06T10:01:00Z", requests, ...extra };
}

async function counts() {
  const [c] = await sql`
    select (select count(*) from public.ingest_events)::int as events,
           (select count(*) from public.chats)::int as chats,
           (select count(*) from public.turns)::int as turns,
           (select count(*) from public.compactions)::int as compactions,
           (select count(*) from public.transcript_chunks)::int as chunks,
           (select count(*) from storage.objects where bucket_id = 'transcripts')::int as objects`;
  return c;
}

async function readObject(path: string) {
  const res = await fetch(`${API_URL}/storage/v1/object/transcripts/${path}`, {
    headers: { authorization: `Bearer ${SERVICE_ROLE_KEY}`, apikey: SERVICE_ROLE_KEY },
  });
  assertEquals(res.status, 200, `object ${path}`);
  return await res.text();
}

const opts = { sanitizeResources: false, sanitizeOps: false };

// ---------------------------------------------------------------------- auth
Deno.test({ name: "no key / wrong key / revoked key → 401 and nothing written", ...opts, fn: async () => {
  const before = await counts();
  const body = envelope("turn", turn(`cli-${rid()}`, rid(), []));
  for (const key of [null, "wrong-key", revoked.key]) {
    const r = await post({ ...body, idempotency_key: `auth:${rid()}` }, key);
    assertEquals(r.status, 401, `key=${key === null ? "none" : key === revoked.key ? "revoked" : "wrong"}`);
    assertEquals(r.json, { error: "unauthorized" });
  }
  assertEquals(await counts(), before);
}});

Deno.test({ name: "a source name in the body is ignored: the key decides", ...opts, fn: async () => {
  const cli = `cli-${rid()}`;
  const body = envelope("turn", turn(cli, rid(), []));
  (body as Json).source = "laptop";
  (body.data as Json).source_id = revoked.id;
  assertEquals((await post(body)).status, 200);
  const [chat] = await sql`select source_id from public.chats where cli_session_id = ${cli}`;
  assertEquals(chat.source_id, good.id);
  const [ev] = await sql`select source_id from public.ingest_events where idempotency_key = ${body.idempotency_key}`;
  assertEquals(ev.source_id, good.id);
}});

// ---------------------------------------------------------------------- limits
Deno.test({ name: "bad JSON → 400, unknown kind → 400, bad field → 400, GET → 405", ...opts, fn: async () => {
  const before = await counts();
  let r = await post(null, good.key, "{not json");
  assertEquals(r.status, 400);
  assertEquals(r.json.reason, "malformed JSON");
  r = await post(envelope("nonsense", { cli_session_id: "x" }));
  assertEquals(r.status, 400);
  assertEquals(r.json.reason, "unknown kind");
  r = await post(envelope("turn", { cli_session_id: "x", turn_key: "k", turn_index: -1, requests: [] }));
  assertEquals(r.status, 400);
  assertEquals(r.json.reason, "invalid turn_index");
  r = await post(envelope("turn", { cli_session_id: "x", cloud_session_id: "nope", turn_key: "k", turn_index: 0, requests: [] }));
  assertEquals(r.status, 400);
  const g = await fetch(INGEST_URL, { headers: { "x-ingest-key": good.key } });
  await g.body?.cancel();
  assertEquals(g.status, 405);
  assertEquals(await counts(), before);
}});

Deno.test({ name: "body over 5 MB → 413; chunk text over 4 MiB → 413", ...opts, fn: async () => {
  const before = await counts();
  const big = "x".repeat(5 * 1024 * 1024 + 10);
  let r = await post(null, good.key, JSON.stringify(envelope("transcript_chunk", { cli_session_id: "x", text: big })));
  assertEquals(r.status, 413);
  const text = "y".repeat(4 * 1024 * 1024 + 1);
  r = await post(envelope("transcript_chunk", {
    cli_session_id: `cli-${rid()}`, start_offset: 0, end_offset: text.length, sha256: await sha256Hex(text), text,
  }));
  assertEquals(r.status, 413);
  assertEquals(await counts(), before);
}});

Deno.test({ name: "a rejected big body doesn't break the next request on the same connection", ...opts, fn: async () => {
  const big = JSON.stringify(envelope("transcript_chunk", { cli_session_id: "x", text: "z".repeat(512 * 1024) })); // under the 1 MiB unauthenticated drain cap
  assertEquals((await post(null, "wrong-key", big)).status, 401);
  assertEquals((await post(null, good.key, "x".repeat(6 * 1024 * 1024))).status, 413);
  const ok = await post(envelope("compact", { cli_session_id: `cli-${rid()}`, trigger: "manual", occurred_at: "2026-12-06T10:00:00Z", dedupe_key: rid() }));
  assertEquals(ok.status, 200);
}});

// ---------------------------------------------------------------------- idempotency
Deno.test({ name: "same envelope twice → second reply {duplicate:true}, row counts unchanged", ...opts, fn: async () => {
  const cli = `cli-${rid()}`;
  const text = '{"type":"user"}\n';
  const bodies = [
    envelope("turn", turn(cli, rid(), [{ model: "claude-opus-5-5", input_tokens: 10, output_tokens: 20 }])),
    envelope("compact", { cli_session_id: cli, trigger: "auto", occurred_at: "2026-12-06T10:05:00Z", dedupe_key: rid() }),
    envelope("transcript_chunk", { cli_session_id: cli, start_offset: 0, end_offset: 16, sha256: await sha256Hex(text), text }),
    envelope("session_end", { cli_session_id: cli, ended_at: "2026-12-06T10:10:00Z", end_reason: "other",
      totals: { input_tokens: 10, output_tokens: 20, cache_read_tokens: 0, cache_write_5m_tokens: 0, cache_write_1h_tokens: 0, user_turns: 1 } }),
  ];
  for (const b of bodies) {
    const first = await post(b);
    assertEquals(first.status, 200, b.kind);
    assertEquals(first.json.duplicate, false, b.kind);
    const before = await counts();
    const second = await post(b);
    assertEquals(second.status, 200, b.kind);
    assertEquals(second.json, { ok: true, duplicate: true }, b.kind);
    assertEquals(await counts(), before, b.kind);
  }
}});

// ---------------------------------------------------------------------- out of order
Deno.test({ name: "a turn arriving before anything else for its chat creates the chat", ...opts, fn: async () => {
  const cli = `cli-${rid()}`;
  const r = await post(envelope("turn", turn(cli, rid(), [{ model: "claude-sonnet-5-5", input_tokens: 1000, output_tokens: 100 }],
    { title: "First", cwd: "/tmp/x", repo: "o/r", git_branch: "main", model: "claude-sonnet-5-5" })));
  assertEquals(r.status, 200);
  const [chat] = await sql`select * from public.chats where cli_session_id = ${cli}`;
  assert(chat, "chat created");
  assertEquals([chat.title, chat.cwd, chat.repo, chat.git_branch, chat.last_model], ["First", "/tmp/x", "o/r", "main", "claude-sonnet-5-5"]);
  assertEquals([chat.source_id, chat.receipt_source, chat.last_cc_version], [good.id, "hook", "2.1.340"]);
  assertEquals([Number(chat.input_tokens), Number(chat.output_tokens), chat.user_turns], [1000, 100, 1]);
  // Sonnet 5.5: $2 in / $10 out per MTok.
  assertEquals(Number(chat.cost_usd), 0.003);
}});

Deno.test({ name: "a chunk arriving first creates the chat too", ...opts, fn: async () => {
  const cli = `cli-${rid()}`;
  const text = '{"type":"user","message":"hi"}\n';
  const r = await post(envelope("transcript_chunk", { cli_session_id: cli, start_offset: 0, end_offset: 31, sha256: await sha256Hex(text), text }));
  assertEquals(r.status, 200);
  const [chat] = await sql`select id from public.chats where cli_session_id = ${cli}`;
  assert(chat);
  assertEquals(await readObject(`${good.name}/${cli}/0.jsonl`), text);
}});

// ---------------------------------------------------------------------- backfill key
async function backfillSource() {
  // The backfill key is recognised by its source name; re-key it for this run.
  const key = `test_${rid()}${rid()}`;
  const [row] = await sql`
    insert into public.sources (name, key_hash) values ('backfill', ${await sha256Hex(key)})
    on conflict (name) do update set key_hash = excluded.key_hash, revoked_at = null
    returning id, name`;
  return { key, id: row.id as string, name: row.name as string };
}

async function event(key: string) {
  const [e] = await sql`select source_id, chat_source_id from public.ingest_events where idempotency_key = ${key}`;
  return e;
}

Deno.test({ name: "#4: with the backfill key, data.source names a new chat's source (turn, chunk, receipt); the event keeps backfill", ...opts, fn: async () => {
  const bf = await backfillSource();
  const laptop = await makeSource(`test-laptop-${run}`);
  const cloud = await makeSource(`test-cloud-${run}`);
  const cli = `cli-${rid()}`;
  const t = envelope("turn", { ...turn(cli, rid(), []), source: laptop.name });
  assertEquals((await post(t, bf.key)).status, 200);
  const text = '{"type":"user","message":"hi"}\n';
  const chunk = { cli_session_id: cli, source: laptop.name, start_offset: 0, end_offset: 31, sha256: await sha256Hex(text), text };
  const c = envelope("transcript_chunk", chunk);
  assertEquals((await post(c, bf.key)).status, 200);
  const [chat] = await sql`select source_id from public.chats where cli_session_id = ${cli}`;
  assertEquals(chat.source_id, laptop.id);
  assertEquals(await readObject(`${laptop.name}/${cli}/0.jsonl`), text);
  // Audit trail: the sending key's source, next to the chat's source.
  assertEquals(await event(t.idempotency_key), { source_id: bf.id, chat_source_id: laptop.id });
  assertEquals(await event(c.idempotency_key), { source_id: bf.id, chat_source_id: laptop.id });

  const rcli = `cli-${rid()}`;
  const totals = { input_tokens: 1, output_tokens: 2, cache_read_tokens: 3, cache_write_5m_tokens: 0, cache_write_1h_tokens: 0, user_turns: 1, cost_usd: 0.25, cost_basis: "list" };
  const rc = envelope("receipt", { cli_session_id: rcli, source: cloud.name, totals });
  assertEquals((await post(rc, bf.key)).status, 200);
  const [r] = await sql`select source_id, receipt_source, cost_usd::float8 as cost from public.chats where cli_session_id = ${rcli}`;
  assertEquals([r.source_id, r.receipt_source, r.cost], [cloud.id, "backfill", 0.25]);
  assertEquals(await event(rc.idempotency_key), { source_id: bf.id, chat_source_id: cloud.id });

  // A resend of the same envelope is a duplicate and doesn't touch the first event row.
  assertEquals((await post(t, bf.key)).json.duplicate, true);
  assertEquals(await event(t.idempotency_key), { source_id: bf.id, chat_source_id: laptop.id });

  // No data.source: the backfill key's own source, and no chat_source_id.
  const ncli = `cli-${rid()}`;
  const n = envelope("turn", turn(ncli, rid(), []));
  assertEquals((await post(n, bf.key)).status, 200);
  const [nc] = await sql`select source_id from public.chats where cli_session_id = ${ncli}`;
  assertEquals(nc.source_id, bf.id);
  assertEquals(await event(n.idempotency_key), { source_id: bf.id, chat_source_id: null });
}});

Deno.test({ name: "#4: a backfill send never changes the source of a chat that already exists", ...opts, fn: async () => {
  const bf = await backfillSource();
  const laptop = await makeSource(`test-laptop3-${run}`);
  const cli = `cli-${rid()}`;
  const first = envelope("turn", turn(cli, rid(), []));
  assertEquals((await post(first)).status, 200);              // the hook sent it with its own key
  assertEquals(await event(first.idempotency_key), { source_id: good.id, chat_source_id: null });
  const later = envelope("turn", { ...turn(cli, rid(), [], { turn_index: 1 }), source: laptop.name });
  assertEquals((await post(later, bf.key)).status, 200);
  const [chat] = await sql`select id, source_id from public.chats where cli_session_id = ${cli}`;
  assertEquals(chat.source_id, good.id);
  const [{ n }] = await sql`select count(*)::int as n from public.turns where chat_id = ${chat.id}`;
  assertEquals(n, 2);
  assertEquals(await event(later.idempotency_key), { source_id: bf.id, chat_source_id: good.id });
  // A backfill chunk for that chat is stored in the chat's own source folder, not data.source's.
  const text = '{"type":"user","message":"old"}\n';
  const chunk = { cli_session_id: cli, source: laptop.name, start_offset: 0, end_offset: 32, sha256: await sha256Hex(text), text };
  assertEquals((await post(envelope("transcript_chunk", chunk), bf.key)).status, 200);
  const [row] = await sql`select object_path from public.transcript_chunks where chat_id = ${chat.id}`;
  assertEquals(row.object_path, `${good.name}/${cli}/0.jsonl`);
  assertEquals(await readObject(`${good.name}/${cli}/0.jsonl`), text);
  const miss = await fetch(`${API_URL}/storage/v1/object/transcripts/${laptop.name}/${cli}/0.jsonl`, {
    headers: { authorization: `Bearer ${SERVICE_ROLE_KEY}`, apikey: SERVICE_ROLE_KEY },
  });
  await miss.body?.cancel();
  assert(miss.status >= 400, "nothing under the data.source folder");
}});

Deno.test({ name: "#4: data.source → 400 unless backfill key + existing non-revoked source; nothing written", ...opts, fn: async () => {
  const bf = await backfillSource();
  const laptop = await makeSource(`test-laptop2-${run}`);
  const gone = await makeSource(`test-gone-${run}`, true);
  // #7: the insights key's source exists and isn't revoked, but it's not an ingest source.
  const [existing] = await sql`select 1 from public.sources where name = 'insights'`;
  if (existing) throw new Error("a source named insights already exists in the local DB");
  await sql`insert into public.sources (name, key_hash, kind) values ('insights', ${await sha256Hex(rid())}, 'insights')`;
  const before = await counts();
  try {
    for (const source of [`no-such-source-${run}`, "backfill", gone.name, "insights", 7, ""]) {
      const r = await post(envelope("turn", { ...turn(`cli-${rid()}`, rid(), []), source }), bf.key);
      assertEquals([r.status, r.json.reason], [400, "unknown source"], `source=${source}`);
    }
  } finally {
    await sql`delete from public.sources where name = 'insights'`;
  }
  // Any other key: refused, not ignored (even naming a real source, or its own).
  for (const source of [laptop.name, good.name]) {
    const r = await post(envelope("turn", { ...turn(`cli-${rid()}`, rid(), []), source }));
    assertEquals([r.status, r.json.reason], [400, "source not allowed"], `source=${source}`);
  }
  assertEquals(await counts(), before);
}});

// ---------------------------------------------------------------------- pricing
Deno.test({ name: "turn cost: per-request pricing, [1m] suffix, Haiku 5.5 >100K tier, unknown model", ...opts, fn: async () => {
  const cli = `cli-${rid()}`;
  const r = await post(envelope("turn", turn(cli, rid(), [
    { model: "claude-opus-5-5[1m]", input_tokens: 1000, output_tokens: 1000, cache_read_tokens: 10000, cache_write_1h_tokens: 1000 },
    { model: "claude-haiku-5-5", input_tokens: 150000, output_tokens: 1000 },           // long-prompt tier
    { model: "claude-haiku-5-5", input_tokens: 50000, output_tokens: 1000 },            // standard tier
    { model: "claude-mystery-9", input_tokens: 5, output_tokens: 5 },                   // unpriced
  ])));
  assertEquals(r.status, 200);
  const [t] = await sql`select t.* from public.turns t join public.chats c on c.id = t.chat_id where c.cli_session_id = ${cli}`;
  // Opus 5.5: 1000*4 + 1000*20 + 10000*0.2 + 1000*8 = 34000 → $0.034
  // Haiku >100K: 150000*0.5 + 1000*2.5 = 77500 → $0.0775
  // Haiku std:   50000*0.1 + 1000*0.5  = 5500  → $0.0055
  assertEquals(Number(t.cost_usd), 0.117);
  assertEquals([t.long_prompt_requests, t.unpriced_requests], [1, 1]);
  assertEquals(Number(t.input_tokens), 201005);
  assertEquals(t.model, "claude-mystery-9");
}});

// ---------------------------------------------------------------------- ordering
Deno.test({ name: "an older sent_at doesn't overwrite newer chat totals", ...opts, fn: async () => {
  const cli = `cli-${rid()}`;
  const totals = (n: number) => ({
    input_tokens: n, output_tokens: n, cache_read_tokens: n, cache_write_5m_tokens: 0, cache_write_1h_tokens: 0, user_turns: n,
  });
  const newer = envelope("session_end", { cli_session_id: cli, ended_at: "2026-12-06T12:00:00Z", end_reason: "newer", totals: totals(500) },
    "2026-12-06T12:00:01Z");
  const older = envelope("receipt", { cli_session_id: cli, end_reason: "older", totals: { ...totals(7), cost_usd: 9.99, cost_basis: "list" } },
    "2026-12-06T11:00:00Z");
  const olderTurn = envelope("turn", turn(cli, rid(), [{ model: "claude-opus-5-5", input_tokens: 1, output_tokens: 1 }]),
    "2026-12-06T11:30:00Z");
  for (const b of [newer, older, olderTurn]) assertEquals((await post(b)).status, 200, b.kind);
  const [c] = await sql`select * from public.chats where cli_session_id = ${cli}`;
  assertEquals([Number(c.input_tokens), Number(c.output_tokens), Number(c.cache_read_tokens), c.user_turns], [500, 500, 500, 500]);
  assertEquals(c.end_reason, "newer");
  assertEquals(c.cost_basis, "computed");
  // The older turn is stored and its cost (a sum, order-independent) counts.
  assertEquals(Number(c.cost_usd), 0.000024);
  assertEquals(new Date(c.totals_sent_at).toISOString(), "2026-12-06T12:00:01.000Z");

  // A newer receipt does replace the totals.
  const newest = envelope("receipt", { cli_session_id: cli, totals: { ...totals(900), cost_usd: 1.5, cost_basis: "list" } },
    "2026-12-06T13:00:00Z");
  assertEquals((await post(newest)).status, 200);
  const [c2] = await sql`select * from public.chats where cli_session_id = ${cli}`;
  assertEquals([Number(c2.input_tokens), Number(c2.cost_usd), c2.cost_basis, c2.receipt_source], [900, 1.5, "list", "backfill"]);
}});

Deno.test({ name: "receipt links its parent, even when the parent arrives later", ...opts, fn: async () => {
  const child = `cli-${rid()}`, parent = `cli-${rid()}`;
  const parentCloud = `session_${rid().replaceAll("-", "")}`;
  const t = { input_tokens: 1, output_tokens: 1, cache_read_tokens: 0, cache_write_5m_tokens: 0, cache_write_1h_tokens: 0, user_turns: 1 };
  assertEquals((await post(envelope("receipt", { cli_session_id: child, parent_cloud_session_id: parentCloud, totals: t }))).status, 200);
  assertEquals((await post(envelope("receipt", { cli_session_id: parent, cloud_session_id: parentCloud, totals: t }))).status, 200);
  const [c] = await sql`
    select p.cli_session_id as parent from public.chats c join public.chats p on p.id = c.parent_chat_id
     where c.cli_session_id = ${child}`;
  assertEquals(c?.parent, parent);
}});

// ---------------------------------------------------------------------- chunks
Deno.test({ name: "same chunk offset with different content → conflict, original kept", ...opts, fn: async () => {
  const cli = `cli-${rid()}`;
  const a = '{"line":"original"}\n', b = '{"line":"different"}\n';
  const first = await post(envelope("transcript_chunk", { cli_session_id: cli, start_offset: 100, end_offset: 120, sha256: await sha256Hex(a), text: a }));
  assertEquals(first.json.status, "processed");

  // Same content under a new idempotency key: a duplicate.
  const again = await post(envelope("transcript_chunk", { cli_session_id: cli, start_offset: 100, end_offset: 120, sha256: await sha256Hex(a), text: a }));
  assertEquals(again.json, { ok: true, duplicate: true });

  const clash = envelope("transcript_chunk", { cli_session_id: cli, start_offset: 100, end_offset: 121, sha256: await sha256Hex(b), text: b });
  const r = await post(clash);
  assertEquals(r.status, 200);
  assertEquals(r.json.conflict, true);
  const [ev] = await sql`select status from public.ingest_events where idempotency_key = ${clash.idempotency_key}`;
  assertEquals(ev.status, "conflict");
  const rows = await sql`select tc.sha256, tc.end_offset from public.transcript_chunks tc join public.chats c on c.id = tc.chat_id
                           where c.cli_session_id = ${cli}`;
  assertEquals(rows.length, 1);
  assertEquals(rows[0].sha256, await sha256Hex(a));
  assertEquals(await readObject(`${good.name}/${cli}/100.jsonl`), a);
}});

Deno.test({ name: "a Storage failure → 500 with nothing written; the identical retry is then stored", ...opts, fn: async () => {
  const cli = `cli-${rid()}`;
  const text = '{"line":"retry me"}\n';
  const body = envelope("transcript_chunk", { cli_session_id: cli, start_offset: 0, end_offset: 20, sha256: await sha256Hex(text), text });
  const before = await counts();
  await sql`update storage.buckets set file_size_limit = 1 where id = 'transcripts'`;
  let r;
  try {
    r = await post(body);
  } finally {
    await sql`update storage.buckets set file_size_limit = null where id = 'transcripts'`;
  }
  assertEquals(r.status, 500);
  assertEquals(r.json, { error: "internal" });
  assertEquals(await counts(), before, "no event, chat, chunk or object left behind");

  const retry = await post(body);
  assertEquals(retry.status, 200);
  assertEquals(retry.json.duplicate, false, "the retry is processed, not mistaken for a duplicate");
  assertEquals(await readObject(`${good.name}/${cli}/0.jsonl`), text);
}});

Deno.test({ name: "a chunk that ends mid-line is stored as sent; chunks concatenate back to the file", ...opts, fn: async () => {
  const cli = `cli-${rid()}`;
  const file = '{"type":"user","n":1}\n{"type":"assistant","content":"a long line, split at a comma","n":2}\n{"type":"user","n":3}\n';
  const cut = file.indexOf(",", file.indexOf("a long line")) + 1; // first chunk ends mid-line, right after ","
  const enc = new TextEncoder();
  const parts = [file.slice(0, cut), file.slice(cut)];
  let offset = 0;
  for (const text of parts) {
    const len = enc.encode(text).byteLength;
    const r = await post(envelope("transcript_chunk", {
      cli_session_id: cli, start_offset: offset, end_offset: offset + len, sha256: await sha256Hex(text), text,
    }));
    assertEquals(r.status, 200);
    assertEquals(r.json.status, "processed");
    offset += len;
  }
  assert(!parts[0].endsWith("\n"), "first chunk really ends mid-line");
  const rows = await sql`select tc.start_offset, tc.end_offset, tc.object_path from public.transcript_chunks tc
                           join public.chats c on c.id = tc.chat_id where c.cli_session_id = ${cli} order by tc.start_offset`;
  assertEquals(rows.map((r) => [Number(r.start_offset), Number(r.end_offset)]), [[0, cut], [cut, enc.encode(file).byteLength]]);
  const joined = (await Promise.all(rows.map((r) => readObject(r.object_path)))).join("");
  assertEquals(joined, file);
  assertEquals(joined.trimEnd().split("\n").map((l) => JSON.parse(l).n), [1, 2, 3]);
}});

Deno.test({ name: "sha256 that doesn't match the text → 400", ...opts, fn: async () => {
  const r = await post(envelope("transcript_chunk", { cli_session_id: `cli-${rid()}`, start_offset: 0, end_offset: 5, sha256: "0".repeat(64), text: "hello" }));
  assertEquals(r.status, 400);
}});

// ---------------------------------------------------------------------- secrets
const vectors = patterns.patterns.map((p) => {
  const v = p.tests.match[0];
  const m = new RegExp(p.regex, p.flags).exec(v)!;
  return { type: p.type, vector: v, secret: p.keep_group1 ? m[0].slice(m[1].length) : m[0] };
});
export const SECRETS = vectors.map((v) => v.secret);

Deno.test({ name: "every secret type is stripped from chunks and fields before storage", ...opts, fn: async () => {
  const cli = `cli-${rid()}`;
  const lines = vectors.map((v) => JSON.stringify({ type: "user", message: `use ${v.vector} now` })).join("\n") + "\n";
  const text = lines + "already [REDACTED:anthropic_key] by the hook\n";
  const chunk = envelope("transcript_chunk", {
    cli_session_id: cli, title: `title ${vectors[1].vector}`, start_offset: 0, end_offset: text.length,
    sha256: await sha256Hex(text), text, redaction_count: 1,
  });
  const r = await post(chunk);
  assertEquals(r.status, 200);
  assertEquals(r.json.redactions, vectors.length + 1); // every line + the title

  const [row] = await sql`select tc.redaction_count, tc.object_path from public.transcript_chunks tc
                            join public.chats c on c.id = tc.chat_id where c.cli_session_id = ${cli}`;
  assertEquals(row.redaction_count, vectors.length + 1); // receiver's chunk count + the hook's 1
  const stored = await readObject(row.object_path);
  for (const v of vectors) {
    assert(stored.includes(`[REDACTED:${v.type}]`), `marker for ${v.type}`);
    assert(!stored.includes(v.secret), `${v.type} leaked into Storage`);
  }

  // A turn's text fields are stripped too.
  const t = envelope("turn", turn(cli, rid(), [], { title: `fix ${vectors[2].vector}`, git_branch: vectors[3].vector }));
  assertEquals((await post(t)).status, 200);

  const [chat] = await sql`select * from public.chats where cli_session_id = ${cli}`;
  const events = await sql`select payload::text as p, coalesce(error, '') as e from public.ingest_events
                             where idempotency_key in (${chunk.idempotency_key}, ${t.idempotency_key})`;
  assertEquals(events.length, 2);
  const everything = JSON.stringify(chat) + events.map((e) => e.p + e.e).join("");
  for (const v of vectors) assert(!everything.includes(v.secret), `${v.type} leaked into the database`);
  for (const e of events) assert(!e.p.includes('"text"'), "chunk text is not copied into ingest_events");
}});

// ---------------------------------------------------------------------- fix round 1
Deno.test({ name: "B2: NUL characters are stripped, not a 500", ...opts, fn: async () => {
  const cli = `cli-${rid()}`;
  const body = envelope("turn", turn(cli, rid(), [], { title: "a\u0000b" }));
  (body.data as Json).unknown = { nested: "x\u0000y", ["k\u0000"]: 1 };
  const r = await post(body);
  assertEquals(r.status, 200);
  const [c] = await sql`select title from public.chats where cli_session_id = ${cli}`;
  assertEquals(c.title, "ab");
}});

Deno.test({ name: "B2: values Postgres can't hold get a 400, not a 500", ...opts, fn: async () => {
  const before = await counts();
  const cases: [string, Json][] = [
    ["huge token count", envelope("turn", turn(`cli-${rid()}`, rid(), [{ model: "claude-opus-5-5", output_tokens: Number.MAX_SAFE_INTEGER }]))],
    ["year 0000", envelope("compact", { cli_session_id: `cli-${rid()}`, trigger: "auto", occurred_at: "2026-12-06T10:00:00Z", dedupe_key: "d" }, "0000-01-01T00:00:00Z")],
    ["year 2101", envelope("turn", turn(`cli-${rid()}`, rid(), [], { started_at: "2101-01-01T00:00:00Z" }))],
    // Passes validation but overflows numeric(18,10): the SQLSTATE 22 safety net.
    ["cost overflow", envelope("turn", turn(`cli-${rid()}`, rid(),
      Array.from({ length: 4 }, () => ({ model: "claude-fable-5-1", output_tokens: 1e12 }))))],
  ];
  for (const [name, b] of cases) {
    const r = await post(b);
    assertEquals(r.status, 400, name);
    assertEquals(r.json.error, "bad_request", name);
  }
  assertEquals(await counts(), before);
}});

Deno.test({ name: "B3: a newer turn after a receipt adds to the receipt's totals and keeps list", ...opts, fn: async () => {
  const cli = `cli-${rid()}`;
  const receipt = envelope("receipt", { cli_session_id: cli, last_seen_at: "2026-11-20T11:42:00Z",
    totals: { input_tokens: 4200, output_tokens: 91000, cache_read_tokens: 8800000, cache_write_5m_tokens: 0,
              cache_write_1h_tokens: 410000, user_turns: 44, cost_usd: 6.0312, cost_basis: "list" } }, "2026-12-01T08:00:00Z");
  assertEquals((await post(receipt)).status, 200);
  const t = envelope("turn", turn(cli, rid(), [{ model: "claude-opus-5-5", input_tokens: 1000, output_tokens: 1000 }],
    { started_at: "2026-12-06T10:00:00Z", ended_at: "2026-12-06T10:01:00Z" }), "2026-12-06T10:01:01Z");
  assertEquals((await post(t)).status, 200);
  const [c] = await sql`select * from public.chats where cli_session_id = ${cli}`;
  assertEquals([c.user_turns, Number(c.input_tokens), Number(c.output_tokens), Number(c.cache_read_tokens)], [45, 5200, 92000, 8800000]);
  assertEquals([Number(c.cost_usd), c.cost_basis], [6.0552, "list"]); // 6.0312 + 1000*4/1e6 + 1000*20/1e6

  // A late turn from before the receipt is already in the receipt: not added again.
  const old = envelope("turn", turn(cli, rid(), [{ model: "claude-opus-5-5", input_tokens: 7, output_tokens: 7 }],
    { started_at: "2026-11-20T10:00:00Z", ended_at: "2026-11-20T10:01:00Z" }), "2026-11-20T10:01:01Z");
  assertEquals((await post(old)).status, 200);
  const [c2] = await sql`select * from public.chats where cli_session_id = ${cli}`;
  assertEquals([c2.user_turns, Number(c2.input_tokens), Number(c2.cost_usd)], [45, 5200, 6.0552]);
}});

Deno.test({ name: "B4: secrets in object keys are stripped too", ...opts, fn: async () => {
  const body = envelope("turn", turn(`cli-${rid()}`, rid(), []));
  const secret = vectors.find((v) => v.type === "anthropic_key")!.secret;
  (body.data as Json).extra = { [secret]: "value" };
  assertEquals((await post(body)).status, 200);
  const [ev] = await sql`select payload::text as p from public.ingest_events where idempotency_key = ${body.idempotency_key}`;
  assert(!ev.p.includes(secret), "secret key stored raw");
  assert(ev.p.includes("[REDACTED:anthropic_key]"));
}});

Deno.test({ name: "B5: cli_session_id can't escape the source folder", ...opts, fn: async () => {
  const before = await counts();
  for (const cli of ["..", "../x", "a/b", "a b", "%2e%2e", ""]) {
    const text = "x\n";
    const r = await post(envelope("transcript_chunk", { cli_session_id: cli, start_offset: 777, end_offset: 779, sha256: await sha256Hex(text), text }));
    assertEquals(r.status, 400, cli);
  }
  assertEquals(await counts(), before);
}});

Deno.test({ name: "a continuation turn adds tokens and cost but not user_turns", ...opts, fn: async () => {
  const cli = `cli-${rid()}`, prompt = rid();
  const req = { model: "claude-opus-5-5", input_tokens: 1000, output_tokens: 1000 }; // $0.024
  assertEquals((await post(envelope("turn", turn(cli, prompt, [req], { carried_requests: 0 })))).status, 200);
  const cont = envelope("turn", turn(cli, `${prompt}@184220`, [req],
    { continuation_of: prompt, carried_requests: 1, started_at: "2026-12-06T10:02:00Z", ended_at: "2026-12-06T10:03:00Z" }));
  assertEquals((await post(cont)).status, 200);
  const [c] = await sql`select * from public.chats where cli_session_id = ${cli}`;
  assertEquals([c.user_turns, Number(c.input_tokens), Number(c.cost_usd)], [1, 2000, 0.048]);
  const [t] = await sql`select t.continuation_of from public.turns t where t.chat_id = ${c.id} and t.turn_key = ${prompt + "@184220"}`;
  assertEquals(t.continuation_of, prompt);
  // Usage before the first real prompt: continuation_of "start" (not a uuid).
  // Several continuation turns per chat are fine.
  for (const off of [10, 20]) {
    const r = await post(envelope("turn", turn(cli, `start@${off}`, [req], { continuation_of: "start", turn_index: 0 })));
    assertEquals(r.status, 200);
  }
  const [c2] = await sql`select * from public.chats where cli_session_id = ${cli}`;
  assertEquals([c2.user_turns, Number(c2.input_tokens), Number(c2.cost_usd)], [1, 4000, 0.096]);

  const bad = await post(envelope("turn", turn(cli, rid(), [], { continuation_of: "" })));
  assertEquals(bad.status, 400);
}});

// ---------------------------------------------------------------------- fix round 2
Deno.test({ name: "R2.1: a continuation needs ended_at, isn't double-counted after session_end, never reopens", ...opts, fn: async () => {
  const cli = `cli-${rid()}`, prompt = rid();
  const req = (out: number) => [{ model: "claude-opus-5-5", output_tokens: out }];
  assertEquals((await post(envelope("turn", turn(cli, prompt, req(80),
    { started_at: "2026-12-06T10:00:00Z", ended_at: "2026-12-06T10:01:00Z" }), "2026-12-06T10:01:01Z"))).status, 200);
  assertEquals((await post(envelope("session_end", { cli_session_id: cli, ended_at: "2026-12-06T10:05:00Z", end_reason: "other",
    totals: { input_tokens: 0, output_tokens: 80, cache_read_tokens: 0, cache_write_5m_tokens: 0, cache_write_1h_tokens: 0, user_turns: 1 } },
    "2026-12-06T10:05:00Z"))).status, 200);

  // No ended_at: rejected (it couldn't be placed against the baseline).
  const noTime = { cli_session_id: cli, turn_key: `${prompt}@1`, turn_index: 0, continuation_of: prompt, requests: req(30) };
  assertEquals((await post(envelope("turn", noTime, "2026-12-06T10:05:01Z"))).status, 400);

  // Usage from before the session_end: already in its totals.
  assertEquals((await post(envelope("turn", { ...noTime, ended_at: "2026-12-06T10:04:00Z" }, "2026-12-06T10:05:01Z"))).status, 200);
  let [c] = await sql`select * from public.chats where cli_session_id = ${cli}`;
  assertEquals([Number(c.output_tokens), c.user_turns, c.end_reason], [80, 1, "other"]);
  assert(c.ended_at !== null, "still ended");

  // Usage after the end: added, but a continuation never reopens the chat.
  assertEquals((await post(envelope("turn", { ...noTime, turn_key: `${prompt}@2`, started_at: "2026-12-06T10:06:00Z",
    ended_at: "2026-12-06T10:06:30Z" }, "2026-12-06T10:06:31Z"))).status, 200);
  [c] = await sql`select * from public.chats where cli_session_id = ${cli}`;
  assertEquals([Number(c.output_tokens), c.user_turns], [110, 1]);
  assert(c.ended_at !== null, "a continuation doesn't clear ended_at");
}});

Deno.test({ name: "R2.2: a late session_end doesn't mark a resumed chat as ended", ...opts, fn: async () => {
  const cli = `cli-${rid()}`;
  for (const [h, sent] of [["10", "2026-12-06T10:01:01Z"], ["11", "2026-12-06T11:01:01Z"]]) {
    assertEquals((await post(envelope("turn", turn(cli, rid(), [{ model: "claude-opus-5-5", output_tokens: 10 }],
      { started_at: `2026-12-06T${h}:00:00Z`, ended_at: `2026-12-06T${h}:01:00Z` }), sent))).status, 200);
  }
  assertEquals((await post(envelope("session_end", { cli_session_id: cli, ended_at: "2026-12-06T10:30:00Z", end_reason: "other",
    totals: { input_tokens: 0, output_tokens: 10, cache_read_tokens: 0, cache_write_5m_tokens: 0, cache_write_1h_tokens: 0, user_turns: 1 } },
    "2026-12-06T10:30:00Z"))).status, 200);
  const [c] = await sql`select * from public.chats where cli_session_id = ${cli}`;
  assertEquals([c.ended_at, c.end_reason], [null, null]);
  assertEquals([Number(c.output_tokens), c.user_turns], [20, 2]); // its totals + the 11:00 turn
}});

Deno.test({ name: "R2.3: a lone UTF-16 surrogate doesn't lose the event", ...opts, fn: async () => {
  const cli = `cli-${rid()}`;
  const body = envelope("turn", turn(cli, rid(), [], { title: "emoji cut \ud83d" }));
  (body.data as Json)["key \udc00"] = "v";
  const r = await post(body);
  assertEquals(r.status, 200);
  const [c] = await sql`select title from public.chats where cli_session_id = ${cli}`;
  assertEquals(c.title, "emoji cut �");
}});

// ---------------------------------------------------------------------- keys
async function issueKey(...args: string[]) {
  const out = await new Deno.Command(Deno.execPath(), {
    args: ["run", "--config", new URL("../../../deno.json", import.meta.url).pathname, "--allow-net", "--allow-env",
      new URL("../../../scripts/issue-key.ts", import.meta.url).pathname, ...args],
    env: { DB_URL: need("DB_URL") },
    stdout: "piped",
    stderr: "piped",
  }).output();
  assertEquals(out.code, 0, new TextDecoder().decode(out.stderr));
  return new TextDecoder().decode(out.stdout).trim();
}

Deno.test({ name: "issue-key.ts: prints a working key once, stores only its hash, rotates and revokes", ...opts, fn: async () => {
  const name = `test-issued-${run}`;
  const key = await issueKey(name);
  assert(/^cudik_[A-Za-z0-9_-]{43}$/.test(key), "one key line on stdout");
  const [src] = await sql`select key_hash, revoked_at from public.sources where name = ${name}`;
  assertEquals(src.key_hash, await sha256Hex(key));
  const [{ n }] = await sql`select count(*)::int as n from public.sources where key_hash = ${key} or name = ${key}`;
  assertEquals(n, 0, "raw key is not stored");
  const body = (k: string) => envelope("turn", turn(`cli-${rid()}`, rid(), []), undefined, `key:${k.slice(-6)}:${rid()}`);
  assertEquals((await post(body(key), key)).status, 200);

  const rotated = await issueKey(name);
  assert(rotated !== key);
  assertEquals((await post(body(key), key)).status, 401, "old key stops working");
  assertEquals((await post(body(rotated), rotated)).status, 200);

  assertEquals(await issueKey(name, "--revoke"), "", "revoke prints no key");
  assertEquals((await post(body(rotated), rotated)).status, 401, "revoked key is refused");
}});

Deno.test({ name: "the function's log never contains payload text", ...opts, fn: async () => {
  const logFile = Deno.env.get("SERVE_LOG");
  if (!logFile) {
    throw new Error("SERVE_LOG not set: run via scripts/test-ingest.sh");
  }
  await new Promise((r) => setTimeout(r, 1500)); // let the runtime flush
  const log = await Deno.readTextFile(logFile);
  assert(log.includes('"fn":"ingest"'), "function log lines are captured");
  for (const s of SECRETS) assert(!log.includes(s), "a secret reached the log");
  assert(!log.includes("original"), "chunk text reached the log");
}});

Deno.test({ name: "close the DB connection", ...opts, fn: () => sql.end() });
