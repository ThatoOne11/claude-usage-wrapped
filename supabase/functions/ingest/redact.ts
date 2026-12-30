// Secret stripping. Patterns are shared with the hooks:
// shared/secret-patterns.json at the repo root (the hook reads that one).
// Byte-identical copy of shared/secret-patterns.json (deploy bundles only
// supabase/functions); supabase/functions/tests/redact.test.ts checks it.
import patternFile from "../_shared/secret-patterns.json" with { type: "json" };

interface PatternSpec {
  type: string;
  regex: string;
  flags: string;
  keep_group1: boolean;
}

const compiled = (patternFile.patterns as PatternSpec[]).map((p) => ({
  type: p.type,
  keep: p.keep_group1,
  re: new RegExp(p.regex, p.flags.includes("g") ? p.flags : p.flags + "g"),
}));

/** Replace every secret in `text` with [REDACTED:<type>]. */
export function redact(text: string): { text: string; count: number } {
  let count = 0;
  let out = text;
  for (const { type, keep, re } of compiled) {
    re.lastIndex = 0;
    out = out.replace(re, (_m: string, g1?: unknown) => {
      count++;
      const prefix = keep && typeof g1 === "string" ? g1 : "";
      return `${prefix}[REDACTED:${type}]`;
    });
  }
  return { text: out, count };
}

/**
 * Redact every string in a JSON value, object keys included, drop NUL
 * characters and replace lone surrogates (Postgres jsonb can store neither;
 * real transcripts have both).
 * Two keys that redact to the same text get a "#2", "#3"... suffix.
 */
export function redactDeep(value: unknown): { value: unknown; count: number } {
  let count = 0;
  const str = (s: string) => {
    // Lone UTF-16 surrogates (e.g. an emoji cut in half) become U+FFFD:
    // jsonb rejects them (22P02), which would drop the whole event.
    const clean = s.isWellFormed() ? s : s.toWellFormed();
    const r = redact(clean.includes("\u0000") ? clean.replaceAll("\u0000", "") : clean);
    count += r.count;
    return r.text;
  };
  const walk = (v: unknown): unknown => {
    if (typeof v === "string") return str(v);
    if (Array.isArray(v)) return v.map(walk);
    if (v !== null && typeof v === "object") {
      const o: Record<string, unknown> = {};
      for (const [k, x] of Object.entries(v as Record<string, unknown>)) {
        const base = str(k);
        let key = base;
        for (let n = 2; Object.hasOwn(o, key); n++) key = `${base}#${n}`;
        o[key] = walk(x);
      }
      return o;
    }
    return v;
  };
  const out = walk(value);
  return { value: out, count };
}
