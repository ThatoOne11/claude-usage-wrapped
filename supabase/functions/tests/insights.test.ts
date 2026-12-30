// Integration tests for the insights Edge Function against the local
// stack. Run with scripts/test-ingest.sh (it serves both functions).
//   INSIGHTS_URL  http://127.0.0.1:<api port>/functions/v1/insights
//   INGEST_URL    http://127.0.0.1:<api port>/functions/v1/ingest
//   DB_URL        postgresql://postgres:postgres@127.0.0.1:<db port>/postgres
//   SERVE_LOG     (optional) file holding the functions' log output
import { assert, assertEquals } from "@std/assert";
import postgres from "postgres";
import { lastWeek } from "../insights/validate.ts";

const need = (n: string) => {
  const v = Deno.env.get(n);
  if (!v) throw new Error(`set ${n} (use scripts/test-ingest.sh)`);
  return v;
};
const URL_ = need("INSIGHTS_URL");
const INGEST_URL = need("INGEST_URL");
const sql = postgres(need("DB_URL"), { max: 2, onnotice: () => {} });
const opts = { sanitizeResources: false, sanitizeOps: false };
const run = crypto.randomUUID().slice(0, 8);

async function sha256Hex(s: string) {
  const d = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
  return Array.from(new Uint8Array(d), (b) => b.toString(16).padStart(2, "0")).join("");
}
async function makeKey(name: string, kind: "ingest" | "insights", revoked = false) {
  const key = `test_${crypto.randomUUID()}${crypto.randomUUID()}`;
  const [row] = await sql`
    insert into public.sources (name, key_hash, kind, revoked_at)
    values (${name}, ${await sha256Hex(key)}, ${kind}, ${revoked ? new Date() : null}) returning id`;
  return { key, id: row.id as string };
}

const good = await makeKey(`test-ins-good-${run}`, "insights");
const revoked = await makeKey(`test-ins-revoked-${run}`, "insights", true);
const ingestKey = await makeKey(`test-ins-ingest-${run}`, "ingest");

// Weeks no other test touches (Feb 2026), cleaned up at the end.
const W1 = "2026-02-02", W2 = "2026-02-09";

type Json = Record<string, unknown>;
async function call(method: string, opts2: { key?: string | null; week?: string; redo?: boolean; body?: unknown; raw?: string } = {}) {
  const headers: Record<string, string> = { "content-type": "application/json" };
  const key = opts2.key === undefined ? good.key : opts2.key;
  if (key !== null) headers["x-ingest-key"] = key;
  const q = new URLSearchParams();
  if (opts2.week) q.set("week", opts2.week);
  if (opts2.redo) q.set("redo", "1");
  const url = q.size ? `${URL_}?${q}` : URL_;
  const body = opts2.raw ?? (opts2.body === undefined ? undefined : JSON.stringify(opts2.body));
  const res = await fetch(url, { method, headers, body });
  const text = await res.text();
  let json: Json = {};
  try {
    json = JSON.parse(text);
  } catch { /* not JSON */ }
  return { status: res.status, json, text };
}

const report = (over: Json = {}) => ({
  week_start: W1,
  summary: `REPORTTEXT-${run}: 2 chats, $7.50.`,
  sections: [{ title: "What changed", body: "First week with data." }],
  suggestions: [{ skill: "orchestrator", change: "Hand off at 30 prompts.", why: "1 chat passed 40.", status: "not_raised" }],
  model: "claude-opus-5-5",
  chats_covered: 2,
  cost_covered: 7.5,
  ...over,
});
const stored = async (week: string) => (await sql`select * from public.insights_reports where week_start = ${week}`)[0];

Deno.test({ name: "no key / wrong key / revoked key / an ingest key → 401 on GET and POST, nothing written", ...opts, fn: async () => {
  for (const key of [null, "wrong-key", revoked.key, ingestKey.key]) {
    assertEquals((await call("GET", { key })).status, 401);
    const r = await call("POST", { key, body: report() });
    assertEquals(r.status, 401);
    assertEquals(r.json, { error: "unauthorized" });
  }
  assertEquals(await stored(W1), undefined);
}});

Deno.test({ name: "the insights key doesn't work on ingest", ...opts, fn: async () => {
  const res = await fetch(INGEST_URL, { method: "POST", headers: { "x-ingest-key": good.key, "content-type": "application/json" }, body: "{}" });
  await res.body?.cancel();
  assertEquals(res.status, 401);
}});

Deno.test({ name: "GET with no week → last full SAST week and the 4 before", ...opts, fn: async () => {
  const r = await call("GET");
  assertEquals(r.status, 200);
  assertEquals(r.json.week_start, lastWeek(new Date()));
  const weeks = r.json.weeks as Json[];
  assertEquals(weeks.length, 5);
  assertEquals(weeks[0]!.week_start, r.json.week_start);
  assert(r.text.length < 20_000, `small reply (${r.text.length} bytes)`);
}});

Deno.test({ name: "GET ?week: that week's numbers from the views, no chat titles", ...opts, fn: async () => {
  const [chat] = await sql`
    insert into public.chats (cli_session_id, source_id, title, repo, receipt_source, first_seen_at, last_seen_at, cost_usd, user_turns)
    values (${`ins-${run}`}, ${ingestKey.id}, ${`TITLEMARK-${run} #2445`}, 'you/insights-test', 'hook',
            '2026-02-03T08:00:00Z', '2026-02-03T09:00:00Z', 7.5, 3)
    returning id`;
  try {
    const r = await call("GET", { week: W1 });
    assertEquals(r.status, 200);
    const w0 = (r.json.weeks as Json[])[0]!;
    assertEquals(w0.week_start, W1);
    assertEquals(Number(w0.cost_usd), 7.5);
    assertEquals((w0.chats_started as Json).count, 1);
    assertEquals((r.json.top_repos as Json[])[0]!.repo, "you/insights-test");
    assertEquals((r.json.top_tickets as Json[])[0]!.ticket_number, 2445);
    assert(!r.text.includes("TITLEMARK"), "no chat title in the reply");
  } finally {
    await sql`delete from public.chat_tickets where chat_id = ${chat.id}`;
    await sql`delete from public.chats where id = ${chat.id}`;
  }
}});

Deno.test({ name: "GET with a bad week → 400 with a reason", ...opts, fn: async () => {
  for (const [week, reason] of [["2026-02-03", "week must be a Monday"], ["Feb", "week must be YYYY-MM-DD"], ["2099-01-05", "week out of range"]]) {
    const r = await call("GET", { week });
    assertEquals(r.status, 400);
    assertEquals(r.json.reason, reason);
  }
}});

Deno.test({ name: "POST stores the week's report; a re-run replaces it and keeps created_at", ...opts, fn: async () => {
  assertEquals((await call("GET", { week: W1 })).json.stored_report, null, "no report saved yet");
  const first = await call("POST", { redo: true, body: report() });
  assertEquals(first.status, 200);
  assertEquals(first.json, { ok: true, week_start: W1, replaced: false });
  const a = await stored(W1);
  assertEquals(a.summary, report().summary);
  assertEquals(a.sections, report().sections);
  assertEquals(a.suggestions, report().suggestions);
  assertEquals(Number(a.cost_covered), 7.5);
  assertEquals(a.chats_covered, 2);
  assertEquals(a.tab_lines, {}, "a report without tab_lines stores {}");

  const g = await call("GET", { week: W1 });
  assertEquals((g.json.stored_report as Json).suggestions, report().suggestions, "GET returns the saved suggestions");

  const again = await call("POST", { redo: true, body: report({ summary: "Re-run.", suggestions: [], model: null }) });
  assertEquals(again.json, { ok: true, week_start: W1, replaced: true });
  const b = await stored(W1);
  assertEquals(b.summary, "Re-run.");
  assertEquals(b.suggestions, []);
  assertEquals(b.model, null);
  assertEquals(b.created_at.getTime(), a.created_at.getTime());
  assert(b.updated_at.getTime() > a.updated_at.getTime());
  const [{ n }] = await sql`select count(*)::int as n from public.insights_reports where week_start = ${W1}`;
  assertEquals(n, 1);

  const lines = { spending: "Spending: $8, the first week with data.", chats: "No orchestrator chats.", size: "One auto-compact, at 150K." };
  assertEquals((await call("POST", { redo: true, body: report({ tab_lines: lines }) })).status, 200);
  assertEquals((await stored(W1)).tab_lines, lines, "#19: the tab lines are stored");
  const tooLong = await call("POST", { redo: true, body: report({ tab_lines: { size: "x".repeat(161) } }) });
  assertEquals(tooLong.status, 400);
  assertEquals(tooLong.json.reason, "tab_lines");
  assertEquals((await stored(W1)).tab_lines, lines, "a refused POST leaves the row as it was");
}});

Deno.test({ name: "POST: an older week needs ?redo=1; last week needs nothing", ...opts, fn: async () => {
  const r = await call("POST", { body: report({ week_start: W2 }) });
  assertEquals([r.status, r.json.reason], [400, "week_start must be last week or this week (add ?redo=1 to redo an older week)"]);
  assertEquals(await stored(W2), undefined);
  const lw = lastWeek(new Date());
  const [had] = await sql`select 1 from public.insights_reports where week_start = ${lw}`;
  if (had) throw new Error(`a report for ${lw} already exists in the local DB`);
  try {
    const ok = await call("POST", { body: report({ week_start: lw }) });
    assertEquals([ok.status, ok.json.replaced], [200, false]);
  } finally {
    await sql`delete from public.insights_reports where week_start = ${lw}`;
  }
}});

Deno.test({ name: "POST with a bad body → 400 and nothing stored; over 64 KiB → 413; PUT → 405", ...opts, fn: async () => {
  const bad: [unknown, string][] = [
    [report({ week_start: W2, extra: true }), "unknown field"],
    [report({ week_start: "2026-02-10" }), "week_start must be a Monday"],
    [report({ week_start: W2, suggestions: Array(4).fill(report().suggestions[0]) }), "suggestions"],
    [report({ week_start: W2, summary: "nul \u0000" }), "summary"],
  ];
  for (const [body, reason] of bad) {
    const r = await call("POST", { redo: true, body });
    assertEquals(r.status, 400);
    assertEquals(r.json.reason, reason);
  }
  assertEquals((await call("POST", { raw: "{not json" })).json.reason, "malformed JSON");
  // A lone surrogate, as raw JSON escapes: refused, naming the field (not a 500).
  const lone = JSON.stringify(report({ week_start: W2, summary: "SURR" })).replace("SURR", "cut \\ud83d");
  const s = await call("POST", { redo: true, raw: lone });
  assertEquals([s.status, s.json.reason], [400, "summary"]);
  assertEquals((await call("POST", { redo: true, raw: JSON.stringify(report({ week_start: W2, summary: "x".repeat(70_000) })) })).status, 413);
  assertEquals((await call("PUT", { body: report({ week_start: W2 }) })).status, 405);
  assertEquals(await stored(W2), undefined);
}});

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

Deno.test({ name: "issue-key.ts insights makes an insights key: works here, not on ingest; revoke stops it", ...opts, fn: async () => {
  const [existing] = await sql`select 1 from public.sources where name = 'insights'`;
  if (existing) throw new Error("a source named insights already exists in the local DB");
  try {
    const key = await issueKey("insights");
    const [src] = await sql`select kind, key_hash from public.sources where name = 'insights'`;
    assertEquals(src.kind, "insights");
    assertEquals(src.key_hash, await sha256Hex(key));
    assertEquals((await call("GET", { key })).status, 200);
    const res = await fetch(INGEST_URL, { method: "POST", headers: { "x-ingest-key": key }, body: "{}" });
    await res.body?.cancel();
    assertEquals(res.status, 401);
    await issueKey("insights", "--revoke");
    assertEquals((await call("GET", { key })).status, 401);
  } finally {
    await sql`delete from public.sources where name = 'insights'`;
  }
}});

Deno.test({ name: "the function's log never contains report text", ...opts, fn: async () => {
  const logFile = Deno.env.get("SERVE_LOG");
  if (!logFile) throw new Error("SERVE_LOG not set: run via scripts/test-ingest.sh");
  await new Promise((r) => setTimeout(r, 1500));
  const log = await Deno.readTextFile(logFile);
  assert(log.includes('"fn":"insights"'), "insights log lines are captured");
  assert(!log.includes("REPORTTEXT") && !log.includes("Re-run.") && !log.includes("Hand off at 30"), "report text reached the log");
}});

Deno.test({ name: "clean up and close the DB connection", ...opts, fn: async () => {
  await sql`delete from public.insights_reports where week_start in (${W1}, ${W2})`;
  await sql.end();
}});
