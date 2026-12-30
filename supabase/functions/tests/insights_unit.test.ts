// Insights function tests that need no stack: report validation, week
// rules, and the handler with a fake DB (auth before body, size cap).
import { assert, assertEquals } from "@std/assert";
import { makeHandler, MAX_BODY_BYTES } from "../insights/handler.ts";
import { checkWeek, lastWeek, NOT_RECENT, thisMonday, validateReport } from "../insights/validate.ts";

// Monday 7 Dec 2026, 07:00 SAST = 05:00 UTC: when the scheduled task runs.
const RUN = new Date("2026-12-07T05:00:00Z");

const report = (over: Record<string, unknown> = {}) => ({
  week_start: "2026-11-30",
  summary: "Last week: 12 chats, $40.",
  sections: [{ title: "What changed", body: "Cost went up." }],
  suggestions: [{ skill: "orchestrator", change: "Hand off at 30 prompts.", why: "3 chats passed 40.", status: "proposed", proposal: "c-1" }],
  model: "claude-opus-5-5",
  chats_covered: 12,
  cost_covered: 40.25,
  ...over,
});

Deno.test("weeks are SAST Mondays: a Monday 07:00 run reports on the week before", () => {
  assertEquals(thisMonday(RUN), "2026-12-07");
  assertEquals(lastWeek(RUN), "2026-11-30");
  // Sunday 23:30 SAST is still the old week; Monday 00:30 SAST is the new one.
  assertEquals(thisMonday(new Date("2026-12-06T21:30:00Z")), "2026-11-30");
  assertEquals(thisMonday(new Date("2026-12-06T22:30:00Z")), "2026-12-07");
});

Deno.test("checkWeek: only real Mondays, not before 2026 or after this week", () => {
  assertEquals(checkWeek("2026-11-30", RUN), null);
  assertEquals(checkWeek("2026-12-07", RUN), null, "this (partial) week is allowed");
  assertEquals(checkWeek("2026-12-14", RUN), "week out of range");
  assertEquals(checkWeek("2025-12-29", RUN), "week out of range");
  assertEquals(checkWeek("2026-12-01", RUN), "week must be a Monday");
  assertEquals(checkWeek("2026-02-30", RUN), "week must be a real date");
  assertEquals(checkWeek("30 Nov", RUN), "week must be YYYY-MM-DD");
  assertEquals(checkWeek(20261130, RUN), "week must be YYYY-MM-DD");
});

Deno.test("validateReport: a full report and a minimal one pass", () => {
  assertEquals(validateReport(report(), RUN), null);
  assertEquals(validateReport(report({ sections: [], suggestions: [], model: null }), RUN), null);
  const { model: _m, ...noModel } = report();
  assertEquals(validateReport(noModel, RUN), null);
  assertEquals(validateReport(report({ suggestions: [{ skill: "worker-rules", change: "c", why: "w", status: "not_raised" }] }), RUN), null);
});

Deno.test("validateReport: every bad shape gets a reason naming the field", () => {
  const cases: [unknown, string][] = [
    [[], "body must be a JSON object"],
    [report({ extra: 1 }), "unknown field"],
    [report({ week_start: "2026-12-01" }), "week_start must be a Monday"],
    [report({ week_start: "2026-12-14" }), "week_start out of range"],
    [report({ summary: "" }), "summary"],
    [report({ summary: "   " }), "summary"],
    [report({ summary: "x".repeat(2001) }), "summary"],
    [report({ summary: "a\u0000b" }), "summary"],
    [report({ sections: {} }), "sections"],
    [report({ sections: Array(9).fill({ title: "t", body: "b" }) }), "sections"],
    [report({ sections: [{ title: "t" }] }), "sections item"],
    [report({ sections: [{ title: "t", body: "b", html: "<b>" }] }), "sections item"],
    [report({ suggestions: Array(4).fill(report().suggestions[0]) }), "suggestions"],
    [report({ suggestions: [{ skill: "ship-local", change: "c", why: "w", status: "proposed" }] }), "suggestions item"],
    [report({ suggestions: [{ skill: "orchestrator", change: "c", why: "w", status: "applied" }] }), "suggestions item"],
    [report({ suggestions: [{ skill: "orchestrator", change: "", why: "w", status: "proposed" }] }), "suggestions item"],
    [report({ model: 5 }), "model"],
    [report({ chats_covered: 1.5 }), "chats_covered"],
    [report({ chats_covered: -1 }), "chats_covered"],
    [report({ cost_covered: "40" }), "cost_covered"],
    [report({ cost_covered: -0.01 }), "cost_covered"],
    // Lone UTF-16 surrogates (what JSON "\ud800" parses to) aren't storable text.
    [report({ summary: "cut \ud83d" }), "summary"],
    [report({ sections: [{ title: "t", body: "\udc00 x" }] }), "sections item"],
    [report({ suggestions: [{ skill: "orchestrator", change: "c\ud800", why: "w", status: "proposed" }] }), "suggestions item"],
    [report({ model: "m\udfff" }), "model"],
  ];
  for (const [body, reason] of cases) assertEquals(validateReport(body, RUN), reason, JSON.stringify(body).slice(0, 80));
});

Deno.test("validateReport: without redo only last week or this week; redo allows an older week", () => {
  assertEquals(validateReport(report({ week_start: "2026-11-30" }), RUN), null, "last week");
  assertEquals(validateReport(report({ week_start: "2026-12-07" }), RUN), null, "this week");
  assertEquals(validateReport(report({ week_start: "2026-11-23" }), RUN), NOT_RECENT);
  assertEquals(validateReport(report({ week_start: "2026-01-05" }), RUN), NOT_RECENT);
  assertEquals(validateReport(report({ week_start: "2026-11-23" }), RUN, true), null);
  assertEquals(validateReport(report({ week_start: "2026-12-14" }), RUN, true), "week_start out of range", "redo never allows the future");
  assertEquals(validateReport(report({ summary: "ok 😀" }), RUN), null, "a proper surrogate pair is fine");
});

Deno.test("validateReport: tab_lines (#19) is optional; one line per tab, 1-160 chars", () => {
  const lines = { spending: "Spending: $40, up from $30.", chats: "3 orchestrator chats, 9 builders.", size: "Auto-compacts near 160K." };
  assertEquals(validateReport(report({ tab_lines: lines }), RUN), null, "all three");
  assertEquals(validateReport(report({ tab_lines: { size: "x".repeat(160) } }), RUN), null, "one, at the limit");
  assertEquals(validateReport(report({ tab_lines: {} }), RUN), null, "empty object");
  assertEquals(validateReport(report(), RUN), null, "missing is fine (older prompts)");
  const bad: unknown[] = [
    { spending: "x".repeat(161) },
    { chats: "" },
    { size: "   " },
    { spending: 5 },
    { spending: null },
    { overview: "Not a tab Claude writes for." },
    { spending: "ok", runs: "internal tab name, not the field" },
    { size: "cut \ud83d" },
    ["spending"],
    "spending",
    null,
  ];
  for (const t of bad) assertEquals(validateReport(report({ tab_lines: t }), RUN), "tab_lines", JSON.stringify(t));
});

// ---------------------------------------------------------------- handler, fake DB
function countedBody(totalBytes: number) {
  let pulled = 0;
  const chunk = new Uint8Array(64 * 1024);
  const stream = new ReadableStream<Uint8Array>({
    pull(ctrl) {
      if (pulled >= totalBytes) return ctrl.close();
      pulled += chunk.byteLength;
      ctrl.enqueue(chunk);
    },
  });
  return { stream, pulled: () => pulled };
}

type Sql = Parameters<typeof makeHandler>[0]["sql"];
const fakeSql = (known: boolean) => {
  const calls: string[] = [];
  const fn = ((strings: TemplateStringsArray) => {
    calls.push(strings.join("?"));
    return Promise.resolve(known && strings.join("?").includes("from public.sources") ? [{ name: "insights" }] : []);
  }) as unknown as Sql;
  (fn as unknown as { json: (v: unknown) => unknown }).json = (v) => v;
  return { sql: fn, calls };
};

for (const key of [null, "wrong-key"]) {
  Deno.test(`401 (${key ?? "no key"}) reads at most ~1 MiB of an unauthenticated body`, async () => {
    const db = fakeSql(false);
    const handle = makeHandler({ sql: db.sql, log: () => {}, now: () => RUN });
    const body = countedBody(32 * 1024 * 1024);
    const headers: Record<string, string> = {};
    if (key) headers["x-ingest-key"] = key;
    const res = await handle(new Request("http://x/insights", { method: "POST", headers, body: body.stream }));
    assertEquals(res.status, 401);
    assert(body.pulled() <= 1024 * 1024 + 2 * 64 * 1024, `read ${body.pulled()} bytes`);
    assert(!db.calls.some((c) => c.includes("insights_reports")), "nothing written");
  });
}

Deno.test("the key lookup only accepts insights keys", async () => {
  const db = fakeSql(false);
  await makeHandler({ sql: db.sql, log: () => {}, now: () => RUN })(
    new Request("http://x/insights", { headers: { "x-ingest-key": "k" } }),
  );
  assert(db.calls[0]!.includes("kind = 'insights'") && db.calls[0]!.includes("revoked_at is null"));
});

Deno.test("an over-long key is refused without a DB call", async () => {
  const db = fakeSql(true);
  const res = await makeHandler({ sql: db.sql, log: () => {}, now: () => RUN })(
    new Request("http://x/insights", { headers: { "x-ingest-key": "k".repeat(513) } }),
  );
  assertEquals(res.status, 401);
  assertEquals(db.calls.length, 0);
});

Deno.test("authenticated body over 64 KiB → 413, nothing written", async () => {
  const db = fakeSql(true);
  const handle = makeHandler({ sql: db.sql, log: () => {}, now: () => RUN });
  const big = JSON.stringify(report({ summary: "x".repeat(MAX_BODY_BYTES) }));
  const res = await handle(new Request("http://x/insights", { method: "POST", headers: { "x-ingest-key": "k" }, body: big }));
  assertEquals(res.status, 413);
  assert(!db.calls.some((c) => c.includes("insights_reports")));
});

Deno.test("PUT / DELETE → 405 before any DB call", async () => {
  for (const method of ["PUT", "DELETE"]) {
    const db = fakeSql(true);
    const res = await makeHandler({ sql: db.sql, log: () => {}, now: () => RUN })(
      new Request("http://x/insights", { method, headers: { "x-ingest-key": "k" } }),
    );
    assertEquals(res.status, 405);
    assertEquals(db.calls.length, 0);
  }
});

Deno.test("the log carries no report text", async () => {
  const db = fakeSql(true);
  const lines: string[] = [];
  const handle = makeHandler({ sql: db.sql, log: (e) => lines.push(JSON.stringify(e)), now: () => RUN });
  await handle(new Request("http://x/insights", { method: "POST", headers: { "x-ingest-key": "k" }, body: JSON.stringify(report({ summary: "LOGMARKER" })) }));
  await handle(new Request("http://x/insights", { method: "POST", headers: { "x-ingest-key": "k" }, body: JSON.stringify(report({ summary: "LOGMARKER", extra: 1 })) }));
  assertEquals(lines.length, 2);
  assert(lines.every((l) => !l.includes("LOGMARKER")));
});

Deno.test("POST stores tab_lines, and {} when the report has none (a re-run clears old lines)", async () => {
  const stored: unknown[] = [];
  const fn = ((strings: TemplateStringsArray, ...values: unknown[]) => {
    const q = strings.join("?");
    if (q.includes("from public.sources")) return Promise.resolve([{ name: "insights" }]);
    if (q.includes("insert into public.insights_reports")) {
      assert(q.includes("tab_lines") && q.includes("tab_lines = excluded.tab_lines"), "insert and upsert both set tab_lines");
      stored.push(values[values.length - 1]);
      return Promise.resolve([{ replaced: false }]);
    }
    return Promise.resolve([]);
  }) as unknown as Sql;
  (fn as unknown as { json: (v: unknown) => unknown }).json = (v) => v;
  const handle = makeHandler({ sql: fn, log: () => {}, now: () => RUN });
  const post = (body: unknown) =>
    handle(new Request("http://x/insights", { method: "POST", headers: { "x-ingest-key": "k" }, body: JSON.stringify(body) }));
  assertEquals((await post(report({ tab_lines: { spending: "S", chats: "C" } }))).status, 200);
  assertEquals((await post(report())).status, 200);
  assertEquals((await post(report({ tab_lines: { size: "x".repeat(161) } }))).status, 400);
  assertEquals(stored, [{ spending: "S", chats: "C" }, {}]);
});
