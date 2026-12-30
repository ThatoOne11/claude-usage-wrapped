// Envelope validation (docs/ingest-contract.md). Returns a reason string
// for a 400, or null when the envelope is valid. Reasons name the field,
// never its value.

export const KINDS = ["turn", "compact", "session_end", "transcript_chunk", "receipt"] as const;
export type Kind = typeof KINDS[number];

export const MAX_CHUNK_TEXT_BYTES = 4 * 1024 * 1024;

type Obj = Record<string, unknown>;

const isObj = (v: unknown): v is Obj => v !== null && typeof v === "object" && !Array.isArray(v);
// Years 2020-2100 only: Postgres rejects year 0000, and anything outside is a
// clock bug, not usage.
const MIN_TS = Date.parse("2020-01-01T00:00:00Z");
const MAX_TS = Date.parse("2101-01-01T00:00:00Z");
const isTs = (v: unknown) => {
  if (typeof v !== "string" || v.length > 64) return false;
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?(Z|[+-]\d{2}:?\d{2})$/i.test(v)) return false;
  const t = Date.parse(v);
  return !Number.isNaN(t) && t >= MIN_TS && t < MAX_TS;
};
// Token counts and offsets: at most 1e12, so sums stay far inside bigint.
export const MAX_COUNT = 1e12;
// cli_session_id becomes a Storage path segment: no dots, slashes or spaces.
const CLI_SESSION_ID = /^[A-Za-z0-9_-]{1,200}$/;
const isCount = (v: unknown, max = MAX_COUNT) =>
  typeof v === "number" && Number.isSafeInteger(v) && v >= 0 && v <= max;
const INT_MAX = 2147483647;
const isStr = (v: unknown, min: number, max: number) => typeof v === "string" && v.length >= min && v.length <= max;

function optional(d: Obj, field: string, check: (v: unknown) => boolean): string | null {
  const v = d[field];
  if (v === undefined || v === null) return null;
  return check(v) ? null : `invalid ${field}`;
}

function required(d: Obj, field: string, check: (v: unknown) => boolean): string | null {
  const v = d[field];
  if (v === undefined || v === null) return `missing ${field}`;
  return check(v) ? null : `invalid ${field}`;
}

const TOKEN_FIELDS = [
  "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens",
] as const;

function checkTotals(t: unknown, receipt: boolean): string | null {
  if (!isObj(t)) return "missing totals";
  for (const f of [...TOKEN_FIELDS, "user_turns"]) {
    const r = required(t, f, (v) => isCount(v, f === "user_turns" ? INT_MAX : undefined));
    if (r) return `totals: ${r}`;
  }
  const cw = optional(t, "context_window", (v) => isCount(v, INT_MAX));
  if (cw) return `totals: ${cw}`;
  if (receipt) {
    const c = optional(t, "cost_usd", (v) => typeof v === "number" && Number.isFinite(v) && v >= 0 && v < 1e8);
    if (c) return `totals: ${c}`;
    const b = optional(t, "cost_basis", (v) => v === "list" || v === "computed");
    if (b) return `totals: ${b}`;
  }
  return null;
}

export function validateEnvelope(env: unknown): string | null {
  if (!isObj(env)) return "body must be a JSON object";
  if (env.v !== 1) return "unsupported v";
  if (typeof env.kind !== "string" || !(KINDS as readonly string[]).includes(env.kind)) return "unknown kind";
  if (!isStr(env.idempotency_key, 8, 256) || (env.idempotency_key as string).includes("\u0000")) {
    return "invalid idempotency_key";
  }
  if (!isTs(env.sent_at)) return "invalid sent_at";
  if (env.client !== undefined && env.client !== null) {
    if (!isObj(env.client)) return "invalid client";
    for (const f of ["cc_version", "hook_version", "os"]) {
      const r = optional(env.client, f, (v) => isStr(v, 0, 64));
      if (r) return `client: ${r}`;
    }
  }
  const d = env.data;
  if (!isObj(d)) return "missing data";

  const checks: (string | null)[] = [
    required(d, "cli_session_id", (v) => typeof v === "string" && CLI_SESSION_ID.test(v)),
    optional(d, "cloud_session_id", (v) => isStr(v, 9, 200) && (v as string).startsWith("session_")),
    ...["title", "cwd", "repo", "git_branch"].map((f) => optional(d, f, (v) => isStr(v, 0, 2000))),
  ];

  switch (env.kind as Kind) {
    case "turn": {
      checks.push(
        required(d, "turn_key", (v) => isStr(v, 1, 200)),
        required(d, "turn_index", (v) => isCount(v, INT_MAX)),
        optional(d, "started_at", isTs),
        optional(d, "ended_at", isTs),
        optional(d, "model", (v) => isStr(v, 1, 200)),
        optional(d, "context_tokens", (v) => isCount(v)),
        optional(d, "user_prompt_chars", (v) => isCount(v, INT_MAX)),
        optional(d, "tool_calls", (v) => isCount(v, INT_MAX)),
        optional(d, "continuation_of", (v) => isStr(v, 1, 200)),
      );
      if (d.continuation_of != null && d.ended_at == null) return "missing ended_at (required with continuation_of)";
      if (!Array.isArray(d.requests)) return "missing requests";
      if (d.requests.length > 10000) return "invalid requests";
      for (const r of d.requests) {
        if (!isObj(r)) return "invalid requests";
        const m = required(r, "model", (v) => isStr(v, 1, 200));
        if (m) return `requests: ${m}`;
        for (const f of TOKEN_FIELDS) {
          const e = optional(r, f, (v) => isCount(v));
          if (e) return `requests: ${e}`;
        }
      }
      break;
    }
    case "compact":
      checks.push(
        required(d, "trigger", (v) => v === "auto" || v === "manual"),
        required(d, "occurred_at", isTs),
        required(d, "dedupe_key", (v) => isStr(v, 1, 200)),
        optional(d, "pre_tokens", (v) => isCount(v)),
        optional(d, "context_window", (v) => isCount(v, INT_MAX)),
        optional(d, "user_prompts_since_last", (v) => isCount(v, INT_MAX)),
        optional(d, "model", (v) => isStr(v, 1, 200)),
      );
      break;
    case "session_end":
      checks.push(
        required(d, "ended_at", isTs),
        required(d, "end_reason", (v) => isStr(v, 1, 200)),
        checkTotals(d.totals, false),
      );
      break;
    case "receipt":
      checks.push(
        optional(d, "parent_cloud_session_id", (v) => isStr(v, 9, 200) && (v as string).startsWith("session_")),
        optional(d, "first_seen_at", isTs),
        optional(d, "last_seen_at", isTs),
        optional(d, "ended_at", isTs),
        optional(d, "end_reason", (v) => isStr(v, 1, 200)),
        optional(d, "last_model", (v) => isStr(v, 1, 200)),
        optional(d, "last_cc_version", (v) => isStr(v, 0, 64)),
        checkTotals(d.totals, true),
      );
      break;
    case "transcript_chunk":
      checks.push(
        required(d, "start_offset", (v) => isCount(v)),
        required(d, "end_offset", (v) => isCount(v)),
        required(d, "sha256", (v) => typeof v === "string" && /^[0-9a-f]{64}$/.test(v)),
        required(d, "text", (v) => typeof v === "string"),
        optional(d, "redaction_count", (v) => isCount(v, INT_MAX)),
      );
      if (isCount(d.start_offset) && isCount(d.end_offset) && (d.end_offset as number) <= (d.start_offset as number)) {
        return "end_offset must be greater than start_offset";
      }
      break;
  }
  return checks.find((c) => c !== null) ?? null;
}
