# Ingest contract (v1)

_6 Dec 2026. The hooks and the backfill send to this endpoint. Changes to this file or to `shared/secret-patterns.json` are announced to the orchestrator first._

## Endpoint
- `POST https://<project-ref>.supabase.co/functions/v1/ingest` (locally: `http://127.0.0.1:<api port>/functions/v1/ingest`).
- `verify_jwt` is off: there is no Supabase `Authorization` header. Auth is the ingest key.
- Headers:
  - `x-ingest-key: <raw key>` (required). One key per source. The source is looked up from the key's sha256; a source name in the body is ignored; `data.source` is accepted only from the `backfill` key (see "Backfill key" below). Only keys of kind `ingest` work here: the `insights` key gets 401.
  - `content-type: application/json`.
- Sources (one key each, issued with `scripts/issue-key.ts`): `laptop`, `cloud-default`, `cloud-work`, `cloud-side`, `backfill`.

## Envelope
```json
{
  "v": 1,
  "kind": "turn",
  "idempotency_key": "turn:6f1c0b9e-2a7d-4c43-9a51-1f0e2d3c4b5a:9d8e7f60-1a2b-4c3d-8e9f-0a1b2c3d4e5f",
  "sent_at": "2026-12-06T21:14:03.120Z",
  "client": { "cc_version": "2.1.340", "hook_version": "1.0.0", "os": "darwin" },
  "data": { }
}
```

| Field | Rule |
|---|---|
| `v` | Must be `1`. |
| `kind` | `turn`, `compact`, `session_end`, `transcript_chunk` or `receipt`. Anything else → 400. |
| `idempotency_key` | String, 8–256 chars, unique across all sources and kinds. The same key is always the same event: resend the **byte-identical** envelope on retry. Recommended forms are under each kind. |
| `sent_at` | ISO-8601 timestamp with a timezone, set **when the envelope is created**, not when it is (re)sent. Used to order totals (see "Ordering"). |

**Value ranges (every kind).** Every timestamp must fall in years 2020–2100. Token counts, offsets and `pre_tokens` / `context_tokens` are integers from 0 to 1e12; other counts are from 0 to 2,147,483,647. A value outside these ranges, or one Postgres still can't store (e.g. a cost that overflows), gets a 400 rather than a 500, so it isn't retried forever.
| `client` | Object. `cc_version`, `hook_version`, `os` are strings (each optional, max 64 chars). `cc_version` becomes the turn's / compaction's `cc_version` and the chat's `last_cc_version`. |
| `data` | Object; shape per kind below. |

### Backfill key
The `backfill` key sends old chats on behalf of where they happened, so `data.source` (optional, any kind) is accepted from that key only:
- With the `backfill` key it must name an existing, **non-revoked** ingest source (not `insights`) other than `backfill` (`laptop`, `cloud-default`, …). Anything else (unknown, revoked, `backfill`, not a string, empty) → 400 `unknown source`, nothing written.
- With **any other key**, a `data.source` (non-null) → 400 `source not allowed`, nothing written. It is refused, not ignored.
- It sets the source of a chat the event **creates**. A chat that already exists **keeps its source** (e.g. a laptop chat the hook already sent stays `laptop`). A chunk is stored under the **chat's** source folder (`transcripts/<chat's source>/…`), never under a `data.source` that differs from it.
- Audit trail (0009): `ingest_events.source_id` is always the **sending key's** source (`backfill`); `ingest_events.chat_source_id` is the source of the chat the event was applied to. It is null for every event without `data.source`.
- `data.source: null` or absent: the key's own source, as for every key.

### Chat identity (in `data` of every kind)
| Field | Rule |
|---|---|
| `cli_session_id` | **Required**, matching `^[A-Za-z0-9_-]{1,200}$` (a uuid in practice). The Claude Code session id (the JSONL file name). It becomes a Storage path segment, so dots, slashes and spaces are rejected with a 400. |
| `cloud_session_id` | Optional. Must start with `session_` when present. |
| `title`, `cwd`, `repo`, `git_branch` | Optional strings (max 2000 chars). |

The receiver finds the chat by `cli_session_id`, then by `cloud_session_id`; if neither exists it **creates the chat** (out-of-order is fine: any kind can create it). A chat keeps the source that created it. Chat metadata (`title`, `cwd`, `repo`, `git_branch`, `last_model`, `last_cc_version`) is updated from an envelope only if its `sent_at` is not older than the newest one already applied (`chats.meta_sent_at`); nulls never erase a value. `first_seen_at` / `last_seen_at` widen to the event's own time (turn end, compaction, session end, receipt's `first_seen_at`/`last_seen_at`, else `sent_at`).

Unknown fields are ignored (and still secret-stripped before the raw event is logged).

## Kinds

### `turn` – one finished turn
Sent from the `Stop` hook after every turn. Recommended key: `turn:<cli_session_id>:<turn_key>`.

| Field | Rule |
|---|---|
| `turn_key` | Required string: the user prompt's uuid. Unique per chat. |
| `turn_index` | Required integer ≥ 0 (0-based position of the user prompt in the chat). |
| `started_at`, `ended_at` | Optional timestamps. |
| `model` | Optional: the turn's main model. Defaults to the last request's model. |
| `requests` | Required array (may be empty): **one entry per API request** in the turn, deduplicated by message id (streaming writes the same usage more than once). Each: `{model, input_tokens, output_tokens, cache_read_tokens, cache_write_5m_tokens, cache_write_1h_tokens}`, token counts integers ≥ 0 (missing = 0), `model` required. Subagent requests go as their own usage-only turns (see `continuation_of`). |
| `context_tokens` | Optional integer ≥ 0: chat size at the end of the turn. |
| `user_prompt_chars` | Optional integer ≥ 0. |
| `tool_calls` | Optional integer ≥ 0. |
| `continuation_of` | Optional string (1–200 chars): marks a usage-only turn. The hook sends one at **any** `Stop` where there is usage but no new prompt, so a chat can have several. Its `turn_key` is `<prompt uuid>@<offset>` and `continuation_of` is that prompt's uuid, or the literal `start` for usage before the chat's first real prompt (e.g. a chat that opens with `/review`). Subagent requests are continuation turns too, one per request: `turn_key` = `agent-<agentId>@<message id>`, `continuation_of` = the parent prompt, `model` = the subagent's model; since 0010 such a turn (`continuation_of` set and `turn_key` starting `agent-`) **never moves chat metadata** (title, cwd, repo, branch, `last_model`, `last_cc_version`, `meta_sent_at`), the metrics views leave it out of idle detection and `turns_stored`, and its tokens and cost count as usual (`data.subagent` is informational and ignored). It **requires `ended_at`**: the time of its last usage, which places it against a `session_end` / `receipt` baseline (see "Ordering"). Its requests, tokens and cost are stored and counted as usual, but it is **not** counted in `user_turns`, and it never reopens an ended chat. Any non-null value is treated the same. |
| `carried_requests` | Optional; ignored by the receiver (the hook's count of earlier prompt-less requests folded into this turn). |

The receiver sums `requests` into the turn's token columns and prices **each request** (see "Cost"). A repeat of the same `turn_key` for the chat is ignored.

```json
{
  "v": 1, "kind": "turn",
  "idempotency_key": "turn:6f1c0b9e-2a7d-4c43-9a51-1f0e2d3c4b5a:9d8e7f60-1a2b-4c3d-8e9f-0a1b2c3d4e5f",
  "sent_at": "2026-12-06T21:14:03.120Z",
  "client": { "cc_version": "2.1.340", "hook_version": "1.0.0", "os": "darwin" },
  "data": {
    "cli_session_id": "6f1c0b9e-2a7d-4c43-9a51-1f0e2d3c4b5a",
    "cloud_session_id": null,
    "title": "Fix the ingest tests",
    "cwd": "/Users/you/code/recipe-box",
    "repo": "you/claude-usage-dashboard",
    "git_branch": "feat/2-ingest",
    "turn_key": "9d8e7f60-1a2b-4c3d-8e9f-0a1b2c3d4e5f",
    "turn_index": 3,
    "started_at": "2026-12-06T21:12:40.002Z",
    "ended_at": "2026-12-06T21:14:02.871Z",
    "model": "claude-opus-5-5",
    "requests": [
      { "model": "claude-opus-5-5[1m]", "input_tokens": 12, "output_tokens": 410, "cache_read_tokens": 81234, "cache_write_5m_tokens": 0, "cache_write_1h_tokens": 2210 },
      { "model": "claude-haiku-5-5", "input_tokens": 140210, "output_tokens": 95, "cache_read_tokens": 0, "cache_write_5m_tokens": 0, "cache_write_1h_tokens": 0 }
    ],
    "context_tokens": 83856,
    "user_prompt_chars": 212,
    "tool_calls": 4
  }
}
```

### `compact` – one compaction
Sent from the `PreCompact` hook. Recommended key: `compact:<cli_session_id>:<dedupe_key>`.

| Field | Rule |
|---|---|
| `trigger` | Required: `auto` or `manual`. |
| `occurred_at` | Required timestamp. |
| `dedupe_key` | Required string naming the compaction: the `compact_boundary` line's uuid (the hook's fallback is `precompact:<byte offset>`). A **uuid** key is unique across all chats: if a compaction with that uuid (any case) is already stored under any chat, the new one is not stored, the event is logged `processed` with error `duplicate_compaction`, and the reply is `{ "duplicate": true }` (a resumed / forked transcript repeats its parent's boundary, #9). Any other key is unique per chat. |
| `pre_tokens`, `context_window`, `user_prompts_since_last` | Optional integers ≥ 0. |
| `model` | Optional. |

```json
{
  "v": 1, "kind": "compact",
  "idempotency_key": "compact:6f1c0b9e-2a7d-4c43-9a51-1f0e2d3c4b5a:4b3c2d1e-0f9a-4b8c-8d7e-6f5a4b3c2d1e",
  "sent_at": "2026-12-06T22:01:10.000Z",
  "client": { "cc_version": "2.1.340", "hook_version": "1.0.0", "os": "darwin" },
  "data": {
    "cli_session_id": "6f1c0b9e-2a7d-4c43-9a51-1f0e2d3c4b5a",
    "trigger": "auto",
    "occurred_at": "2026-12-06T22:01:09.500Z",
    "dedupe_key": "4b3c2d1e-0f9a-4b8c-8d7e-6f5a4b3c2d1e",
    "pre_tokens": 187400,
    "context_window": 200000,
    "model": "claude-opus-5-5",
    "user_prompts_since_last": 17
  }
}
```

### `session_end` – end reason and final totals
Sent from the `SessionEnd` hook. Recommended key: `session_end:<cli_session_id>:<sent_at>`.

| Field | Rule |
|---|---|
| `ended_at` | Required timestamp. |
| `end_reason` | Required string (Claude Code's `reason`, e.g. `clear`, `logout`, `prompt_input_exit`, `other`). |
| `totals` | Required: `{input_tokens, output_tokens, cache_read_tokens, cache_write_5m_tokens, cache_write_1h_tokens, user_turns}` (integers ≥ 0, whole chat), optional `context_window`. |

No cost is sent: the chat's cost stays the sum of its priced turns (`cost_basis = 'computed'`).

```json
{
  "v": 1, "kind": "session_end",
  "idempotency_key": "session_end:6f1c0b9e-2a7d-4c43-9a51-1f0e2d3c4b5a:2026-12-06T22:30:00.000Z",
  "sent_at": "2026-12-06T22:30:00.000Z",
  "client": { "cc_version": "2.1.340", "hook_version": "1.0.0", "os": "darwin" },
  "data": {
    "cli_session_id": "6f1c0b9e-2a7d-4c43-9a51-1f0e2d3c4b5a",
    "ended_at": "2026-12-06T22:29:58.000Z",
    "end_reason": "prompt_input_exit",
    "totals": {
      "input_tokens": 1520, "output_tokens": 48211, "cache_read_tokens": 5120944,
      "cache_write_5m_tokens": 0, "cache_write_1h_tokens": 210554, "user_turns": 31,
      "context_window": 200000
    }
  }
}
```

### `transcript_chunk` – new JSONL lines
Sent after each turn (and on `PreCompact` / `SessionEnd`) with the lines appended since the last acknowledged send. Recommended key: `chunk:<cli_session_id>:<start_offset>:<sha256>`.

| Field | Rule |
|---|---|
| `start_offset`, `end_offset` | Required integers: byte offsets in the JSONL file, `end_offset > start_offset`. |
| `sha256` | Required: lowercase hex sha256 of `text` exactly as sent (UTF-8). Mismatch → 400. |
| `text` | Required string, **at most 4 MiB** (UTF-8 bytes), and the whole body at most 5 MiB (see Limits); the hook splits bigger ranges at line boundaries. |
| `redaction_count` | Optional integer ≥ 0: secrets the hook already replaced in `text`. |

- Chunks are contiguous byte ranges. A chunk ends at a line boundary unless one line is larger than the limit; then it may end mid-line. Readers concatenate a chat's chunks in `start_offset` order before parsing lines. The receiver never parses `text`: it checks the sha256 and size, strips secrets and stores it, so a chunk that ends mid-line (or with no trailing newline) is stored as sent.
- When the hook splits one line that is over the limit into pieces, each piece's byte range is **proportional**, not the exact byte count of its text. The ranges stay contiguous and together cover the line, and readers still concatenate in `start_offset` order. So the receiver only checks `end_offset > start_offset`, never that the range equals the length of `text`.
- Secret stripping runs on each chunk separately, so a secret cut in two by a chunk boundary would be missed. The hook should therefore strip **before** it splits. Splitting at a `,` also keeps keys and tokens whole, since none of them contain commas (a password inside a connection string or a PEM body could, so stripping first is what makes it safe).
- Stored at `transcripts/<source name>/<cli_session_id>/<start_offset>.jsonl` (private bucket).
- `transcript_chunks.redaction_count` = the hook's `redaction_count` + what the receiver strips on top.
- `transcript_chunks.sha256` is the hook's sha (the chunk's identity), even if the receiver strips more.
- Same chat + same `start_offset` + same `sha256` (different idempotency key) → reply `duplicate: true`, nothing new stored.
- Same chat + same `start_offset` + **different** `sha256` → the original is kept, the new chunk is not stored, the event is logged with `status = 'conflict'` and the reply is 200 `{ conflict: true }`. Don't retry it.

```json
{
  "v": 1, "kind": "transcript_chunk",
  "idempotency_key": "chunk:6f1c0b9e-2a7d-4c43-9a51-1f0e2d3c4b5a:184220:3f0a…(64 hex)",
  "sent_at": "2026-12-06T21:14:03.400Z",
  "client": { "cc_version": "2.1.340", "hook_version": "1.0.0", "os": "darwin" },
  "data": {
    "cli_session_id": "6f1c0b9e-2a7d-4c43-9a51-1f0e2d3c4b5a",
    "start_offset": 184220,
    "end_offset": 191804,
    "sha256": "3f0a9c1e5b7d2f4a6c8e0b1d3f5a7c9e1b3d5f7a9c1e3b5d7f9a1c3e5b7d9f1a",
    "text": "{\"type\":\"user\",\"uuid\":\"…\",\"message\":{…}}\n{\"type\":\"assistant\",…}\n",
    "redaction_count": 1
  }
}
```

### `receipt` – one chat's totals from the backfill
Sent by the backfill, one per chat. Recommended key: `receipt:<cli_session_id>:<sent_at>`.

| Field | Rule |
|---|---|
| `parent_cloud_session_id` | Optional (`session_…`): the chat this one was forked/continued from. The receiver links `parent_chat_id` when that chat exists, now or when it arrives later. |
| `first_seen_at`, `last_seen_at`, `ended_at` | Optional timestamps. |
| `end_reason`, `last_model`, `last_cc_version` | Optional strings. |
| `totals` | Required: as `session_end`, plus optional `cost_usd` (number ≥ 0) and `cost_basis` (`list` = a cost Claude reported, `computed` = priced by the sender). Without `cost_usd`, cost is the sum of the chat's priced turns. |

```json
{
  "v": 1, "kind": "receipt",
  "idempotency_key": "receipt:0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d:2026-12-07T08:00:00.000Z",
  "sent_at": "2026-12-07T08:00:00.000Z",
  "client": { "cc_version": null, "hook_version": "backfill-1.0.0", "os": "darwin" },
  "data": {
    "cli_session_id": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
    "cloud_session_id": "session_01AbCdEfGhIjKlMnOpQrStUv",
    "parent_cloud_session_id": "session_01ZyXwVuTsRqPoNmLkJiHgFe",
    "title": "Fix the checkout",
    "cwd": "/home/user/web-shop",
    "repo": "you/web-shop",
    "git_branch": "main",
    "first_seen_at": "2026-11-20T09:00:00Z",
    "last_seen_at": "2026-11-20T11:42:00Z",
    "ended_at": "2026-11-20T11:42:00Z",
    "end_reason": "other",
    "last_model": "claude-opus-5-5",
    "last_cc_version": "2.1.330",
    "totals": {
      "input_tokens": 4200, "output_tokens": 91000, "cache_read_tokens": 8800000,
      "cache_write_5m_tokens": 0, "cache_write_1h_tokens": 410000, "user_turns": 44,
      "context_window": 200000, "cost_usd": 6.0312, "cost_basis": "list"
    }
  }
}
```

### Receipts file
The cloud backfill (Part A) can't send with the `backfill` key, so it writes its receipts to a file and the laptop sends it (`python3 hook/backfill.py --receipts <file>`):
- UTF-8 JSON lines, one **complete `receipt` envelope** per line (`v`, `kind: "receipt"`, `idempotency_key`, `sent_at`, `client`, `data`), exactly as it should reach the receiver. Blank lines are skipped.
- `data.source` is **required**: the session's environment source (`cloud-default`, `cloud-work`, `cloud-side`), see "Backfill key". A line without it is rejected by the sender (it would otherwise be labelled `backfill`).
- Idempotency key per #4: `receipt:<cloud session id>:<result uuid>`; `sent_at` = the time the receipt was read, fixed in the file. The sender sends each line's bytes as they are, so a re-run is byte-identical and answered `duplicate`.
- The sender checks each line first (v 1, kind `receipt`, key 8–256 chars, `sent_at`, `data.cli_session_id`, `data.totals`, `data.source`, body ≤ 5,000,000 bytes); a bad line is reported with its line number and reason and not sent. The report also lists every valid line the receiver refused or that wasn't sent because the run stopped. Either makes the run exit 1 (a bad line does in a dry run too).

## Ordering (chat totals)
Chat totals (token columns, `user_turns`, `cost_usd`, `cost_basis`, `context_window`) = **baseline + every stored turn after it**. They are recomputed from stored rows on every event, so arrival order doesn't matter.
- **Baseline:** the totals of the newest `session_end` or `receipt` by `sent_at` (`chats.totals_sent_at`). An older one never replaces a newer one. It covers the chat up to its "as of" time: `session_end.ended_at`, or the receipt's `last_seen_at`, else its `ended_at`, else its `sent_at`.
- **Turns after the baseline:** a turn whose time (`ended_at`, else `started_at`, else its envelope's `sent_at`) is after the baseline's "as of" time is **added** to the baseline. An earlier turn is already counted in the baseline, so it isn't added again, even if it arrives late.
- **No baseline yet:** totals are the sums of all stored turns, `user_turns` is their count, and `cost_basis = 'computed'`.
- **Cost:** the baseline's `cost_usd` plus the cost of the turns after it, keeping the baseline's `cost_basis` (a `list` receipt stays `list`). A baseline with no cost (`session_end`, or a receipt without `cost_usd`) counts the turns before it at their computed cost, with `cost_basis = 'computed'`.
- A turn that started after the chat's `ended_at` clears `ended_at` / `end_reason` (the session was resumed); a `continuation_of` turn never does.
- A `session_end` sets `ended_at` / `end_reason` only if no stored non-continuation turn started after its `ended_at`. Otherwise it arrived late for a chat that was resumed, though its totals still apply as the baseline if it is the newest by `sent_at`.

## Cost (receiver)
- Model ids are normalised before lookup: lower-cased, a trailing `[…]` suffix (e.g. `[1m]`) and a trailing `-YYYYMMDD` date removed.
- Price row: the latest `model_prices.effective_from` on or before the turn's date (`started_at`, else `ended_at`, else `sent_at`); if the turn is older than every row, the earliest row.
- **Long-prompt tiers (decision for Haiku 5.5's >100K tier):** the receiver computes it. Table `model_price_tiers` holds prices that apply when one request's prompt (`input + cache_read + cache_write_5m + cache_write_1h`) is **over** `above_prompt_tokens`. Seeded: `claude-haiku-5-5` above 100,000 tokens = $0.50 input / $2.50 output, cache read $0.05 (0.1x), 5-min write $0.625 (1.25x), 1-hour write $1.00 (2x). Pricing is per request, which is why `turn.requests` lists each request rather than turn totals. `turns.long_prompt_requests` counts requests priced at a long-prompt tier.
- **Known approximation:** a `continuation_of` turn may hold the late-flushed tail of a request that an earlier turn already counted. Token sums stay correct, but that fragment is priced on its own size, so it gets the base tier even when the whole request was over a long-prompt threshold.
- A request whose model has no price is costed at 0 and counted in `turns.unpriced_requests`.

## Secrets
- Patterns: `shared/secret-patterns.json` (v4), including `ingest_key` for this dashboard's own `cudik_…` keys. It is a list of `{type, regex, flags, keep_group1, tests}`. Apply the patterns in order with a global replace; a match becomes `[REDACTED:<type>]`, keeping group 1 when `keep_group1` is true. The regexes use only syntax JavaScript and Python 3 share (the only lookbehind is a one-character negative class), and the worst case is linear: repeats are bounded, except jwt, bearer, connection_string and assignment values, which are unbounded so long secrets are stripped whole. Their starts can't overlap, or the value is captured atomically (`(?=(X))\N`), so they don't backtrack. A private key is stripped up to its END line (headers such as `Proc-Type:` included) or about 256 KiB. `stress_fragments` are inputs the timing tests repeat to 4 MiB; every pattern must finish each one in under 1 s (`python3 -I shared/check_patterns.py` checks the vectors and timings in Python). The receiver uses a byte-identical copy at `supabase/functions/_shared/secret-patterns.json`, which a test checks; the hook reads `shared/`.
- **`assignment` rule:** three entries of type `assignment`, applied in this order.
  - **Separator (all three):** `=` or `:`, quoted or not (`KEY=`, `KEY: `, `"key": "`).
  - **Value (all three):** runs to whitespace, a quote or a backslash, and the whole run is stripped (so `&`, `;`, `=` and `:` inside it are stripped too). It must be at least 8 characters. It is left alone when it is a reference rather than a secret: it starts with `$`, `process.env.` or `os.environ`, or is an identifier followed by `(` or `[` within 64 characters (`getToken()`, `os.environ['X']`).
  1. **UPPERCASE / env-style names** (case-sensitive): `[A-Z0-9_]*` ending in `KEY`, `PASS`, `PASSWORD`, `PASSWD`, `SECRET` or `TOKEN`. Any value. So `PGPASSWORD=correcthorsebattery`, `WEBHOOK_SECRET=whsec_…`, `MAPBOX_KEY=…`, `DB_PASS=…` and `GITHUB_TOKEN: …` match; `MAX_TOKENS=4096` and `TOKEN: string` don't.
  2. **`x-` header names** (case-insensitive): `x-…` ending in `key`, `token`, `secret` or `password`, e.g. `x-api-key:`, `x-auth-token:`. Any value.
  3. **lower / camelCase names** (case-insensitive): a word ending in `pass`, `password`, `passwd`, `secret` or `token`, or in a key word such as `api_key`, `access_key`, `secret_key`, `private_key`, `client_key`, `auth_key`, `service_key`, `role_key`, `session_key`, `signing_key`, `master_key` or `encryption_key` (`_` optional before `key`). The value must also contain a digit before any `=` or `:`, within its first 64 characters. That keeps type names (`token: string`), dotted variables (`password = config.dbPassword`), prose (`Secret: keeping the scope small`) and keys like `cache_key`, `primary_key` and `idempotency_key` readable.
  - **Trade-off:** an all-letter lower-case password (`password=hunter`) isn't caught; an UPPERCASE name assigned a dotted variable (`DB_PASSWORD = config.dbPassword`) is stripped.
- The receiver strips **every string** in `data` and `client` (object keys as well as values), and the chunk `text`, before anything is stored or logged. NUL (`\u0000`) characters are removed on both sides: the hook removes literal NULs before redaction, and the receiver drops them again from `data` / `client` strings, because Postgres jsonb can't store them (chunk `text` is stored as sent). An `idempotency_key` containing NUL is a 400. Re-stripping already-stripped text changes nothing and counts nothing.
- The receiver never logs payload text: logs carry only kind, source name, status, sizes and timings.

## Replies
| Status | Body | Sender should |
|---|---|---|
| 200 | `{ "ok": true, "duplicate": false, "kind": "…", "status": "processed", "redactions": 0 }` | Mark sent. |
| 200 | `{ "ok": true, "duplicate": true }` | Mark sent (already stored). |
| 200 | `{ "ok": true, "duplicate": false, "conflict": true, "status": "conflict" }` | Mark sent; log locally. Don't retry. |
| 400 | `{ "error": "bad_request", "reason": "…" }` (malformed JSON, unknown kind, bad field, value out of range or one Postgres can't store: reason `invalid value`) | Don't retry; log locally. |
| 401 | `{ "error": "unauthorized" }` (no / wrong / revoked key) | Don't retry until the key is fixed. |
| 405 | `{ "error": "method_not_allowed" }` | — |
| 413 | `{ "error": "payload_too_large" }` (body > 5 MiB, or chunk `text` > 4 MiB) | Split and resend as new events. |
| 5xx, or no reply (timeout, network error) | `{ "error": "internal" }` from the function (500); a gateway 502/503/504 may have any body | Retry later with the **byte-identical** envelope (same `idempotency_key`), with backoff. |

**Retry safety (5xx and timeouts).** Each request is one database transaction: the `ingest_events` row and every row it causes commit together or not at all, and the chunk upload to Storage happens inside that transaction, before the commit. So after a 5xx:
- if the transaction rolled back (DB or Storage error), **nothing** was written. The retry is processed as new (reply `duplicate: false`).
- if it committed but the reply was lost (timeout, gateway error), the retry replies `{ "duplicate": true }`, which also means "stored".
- the only thing a failed attempt can leave behind is an orphan Storage object at the chunk's path (uploaded, then the commit failed). No row points to it, and the retry overwrites it.

Limits: body ≤ 5 MiB (5,242,880 bytes); typical reply under 2 s. JSON-encoding JSONL escapes every quote, so 4 MiB of `text` can encode to more than 5 MiB: split on the **encoded body size** (aim for `text` ≤ 3 MiB). The reply never contains data from any chat.
