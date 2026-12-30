// Weekly insights: hands out a week's numbers and stores the report written from them.
//   GET  ?week=YYYY-MM-DD  that week's numbers and the 4 weeks before (default: last full SAST week),
//                          plus `stored_report`: that week's saved suggestions, or null
//   POST [?redo=1]         store that week's report; a re-run replaces it. Without redo=1
//                          only last week or this week (SAST) is accepted.
// Auth: x-ingest-key of a non-revoked source of kind 'insights'. A bad key is
// refused (401) before any of the body is read beyond a 1 MiB drain.
// Logs carry method, week, status, size and timing only: never report text.
import postgres from "postgres";
import { drain, json, readCapped, sha256Hex, TooLarge } from "../_shared/http.ts";
import { checkWeek, lastWeek, validateReport } from "./validate.ts";

export const MAX_BODY_BYTES = 64 * 1024;

export interface Deps {
  sql: postgres.Sql;
  log?: (entry: Record<string, unknown>) => void;
  now?: () => Date;
}

interface Report {
  week_start: string;
  summary: string;
  sections: unknown[];
  suggestions: unknown[];
  model?: string | null;
  chats_covered: number;
  cost_covered: number;
  tab_lines?: Record<string, string>;
}

export function makeHandler(deps: Deps) {
  const log = deps.log ?? ((e) => console.log(JSON.stringify(e)));
  const now = deps.now ?? (() => new Date());

  return async function handle(req: Request): Promise<Response> {
    const started = Date.now();
    const entry: Record<string, unknown> = { fn: "insights", method: req.method };
    const done = (res: Response) => {
      entry.http = res.status;
      entry.ms = Date.now() - started;
      log(entry);
      return res;
    };

    try {
      if (req.method !== "GET" && req.method !== "POST") {
        await drain(req);
        return done(json(405, { error: "method_not_allowed" }));
      }

      const key = req.headers.get("x-ingest-key");
      if (!key || key.length > 512) {
        await drain(req);
        return done(json(401, { error: "unauthorized" }));
      }
      const [source] = await deps.sql<{ name: string }[]>`
        select name from public.sources
         where key_hash = ${await sha256Hex(key)} and revoked_at is null and kind = 'insights'`;
      if (!source) {
        await drain(req);
        return done(json(401, { error: "unauthorized" }));
      }
      entry.source = source.name;

      if (req.method === "GET") {
        await drain(req);
        const week = new URL(req.url).searchParams.get("week") ?? lastWeek(now());
        const reason = checkWeek(week, now());
        if (reason) {
          entry.reason = reason;
          return done(json(400, { error: "bad_request", reason }));
        }
        entry.week = week;
        const [row] = await deps.sql<{ d: Record<string, unknown> }[]>`
          select private.insights_week_data(${week}::date) as d`;
        // What a re-run needs to not raise the same proposals twice.
        const [saved] = await deps.sql<{ suggestions: unknown; updated_at: Date }[]>`
          select suggestions, updated_at from public.insights_reports where week_start = ${week}::date`;
        const stored_report = saved ? { suggestions: saved.suggestions, updated_at: saved.updated_at } : null;
        return done(json(200, { ...row.d, stored_report }));
      }

      let raw: Uint8Array;
      try {
        raw = await readCapped(req, MAX_BODY_BYTES);
      } catch (e) {
        if (e instanceof TooLarge) return done(json(413, { error: "payload_too_large" }));
        throw e;
      }
      entry.bytes = raw.byteLength;

      let body: unknown;
      try {
        body = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(raw));
      } catch {
        return done(json(400, { error: "bad_request", reason: "malformed JSON" }));
      }
      const redo = new URL(req.url).searchParams.get("redo") === "1";
      if (redo) entry.redo = true;
      const reason = validateReport(body, now(), redo);
      if (reason) {
        entry.reason = reason;
        return done(json(400, { error: "bad_request", reason }));
      }
      const r = body as Report;
      entry.week = r.week_start;
      const [row] = await deps.sql<{ replaced: boolean }[]>`
        insert into public.insights_reports
          (week_start, summary, sections, suggestions, model, chats_covered, cost_covered, tab_lines)
        values (${r.week_start}::date, ${r.summary}, ${deps.sql.json(r.sections as postgres.JSONValue)},
                ${deps.sql.json(r.suggestions as postgres.JSONValue)}, ${r.model ?? null},
                ${r.chats_covered}, ${r.cost_covered}, ${deps.sql.json((r.tab_lines ?? {}) as postgres.JSONValue)})
        on conflict (week_start) do update
          set summary = excluded.summary, sections = excluded.sections, suggestions = excluded.suggestions,
              model = excluded.model, chats_covered = excluded.chats_covered,
              cost_covered = excluded.cost_covered, tab_lines = excluded.tab_lines, updated_at = now()
        returning (xmax <> 0) as replaced`;
      entry.replaced = row.replaced;
      return done(json(200, { ok: true, week_start: r.week_start, replaced: row.replaced }));
    } catch (e) {
      entry.error = e instanceof Error ? e.name : "unknown";
      return done(json(500, { error: "internal" }));
    }
  };
}
