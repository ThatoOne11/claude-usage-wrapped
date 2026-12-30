// Unit tests for secret stripping against the shared test vectors.
// Run: deno test supabase/functions/tests/redact.test.ts
import { assert, assertEquals } from "@std/assert";
import patterns from "../../../shared/secret-patterns.json" with { type: "json" };
import { redact, redactDeep } from "../ingest/redact.ts";

for (const p of patterns.patterns) {
  for (const v of p.tests.match) {
    Deno.test(`${p.type}: redacts ${v.slice(0, 24)}…`, () => {
      const r = redact(`before ${v} after`);
      assertEquals(r.count, 1, r.text);
      assert(r.text.includes(`[REDACTED:${p.type}]`), r.text);
      const m = new RegExp(p.regex, p.flags).exec(v)!;
      const secret = p.keep_group1 ? m[0].slice(m[1].length) : m[0];
      assert(!r.text.includes(secret), "secret survived");
      // Stripping twice (hook, then receiver) changes nothing more.
      assertEquals(redact(r.text), { text: r.text, count: 0 });
    });
  }
  for (const v of p.tests.no_match) {
    Deno.test(`${p.type}: leaves ${v.slice(0, 24)}… alone`, () => {
      assert(!new RegExp(p.regex, p.flags).test(v));
      assertEquals(redact(v), { text: v, count: 0 });
    });
  }
}

Deno.test("redactDeep strips nested string values, not keys", () => {
  const r = redactDeep({ title: "pw password=fakehunter2", n: 3, list: ["ghp_FAKEfakeFAKEfakeFAKEfakeFAKEfakeFAKE"], password: null });
  assertEquals(r.count, 2);
  assertEquals(r.value, { title: "pw password=[REDACTED:assignment]", n: 3, list: ["[REDACTED:github_token]"], password: null });
});

Deno.test("ordinary transcript text is untouched", () => {
  const text = '{"type":"assistant","message":{"content":"Run `supabase db reset`, then set the secret in the dashboard. The password must be 12+ chars."}}';
  assertEquals(redact(text), { text, count: 0 });
});

Deno.test("the function's copy of the patterns is byte-identical to shared/secret-patterns.json", async () => {
  const shared = await Deno.readFile(new URL("../../../shared/secret-patterns.json", import.meta.url));
  const copy = await Deno.readFile(new URL("../_shared/secret-patterns.json", import.meta.url));
  assertEquals(copy, shared, "run: cp shared/secret-patterns.json supabase/functions/_shared/");
});

// Worst case: every pattern over 4 MiB of each stress fragment, < 1 s each.
// (Python runs the same check: shared/check_patterns.py.)
const STRESS_BYTES = 4 * 1024 * 1024;
for (const frag of patterns.stress_fragments) {
  Deno.test(`stress: every pattern on 4 MiB of ${JSON.stringify(frag).slice(0, 30)} < 1 s`, () => {
    const text = frag.repeat(Math.ceil(STRESS_BYTES / frag.length));
    for (const p of patterns.patterns) {
      const re = new RegExp(p.regex, p.flags + "g");
      const t0 = performance.now();
      text.replace(re, "");
      const ms = performance.now() - t0;
      assert(ms < 1000, `${p.type} took ${ms.toFixed(0)} ms`);
    }
    const t0 = performance.now();
    redact(text);
    assert(performance.now() - t0 < 2000, "redact() as a whole");
  });
}

Deno.test("long real secrets are stripped whole, with no tail left", () => {
  const cases: [string, string][] = [
    ["eyJ" + "a".repeat(5000) + ".eyJ" + "b".repeat(5000) + "." + "c".repeat(5000), "[REDACTED:jwt]"],
    ["Bearer " + "x".repeat(10000), "Bearer [REDACTED:bearer]"],
    ["postgres://u:" + "p".repeat(300) + "@h", "postgres://u:[REDACTED:connection_string]@h"],
    ["-----BEGIN PRIVATE KEY-----" + ("A".repeat(64) + "\\n").repeat(300) + "-----END PRIVATE KEY-----", "[REDACTED:private_key]"],
  ];
  for (const [text, want] of cases) assertEquals(redact(text).text, want);
});
