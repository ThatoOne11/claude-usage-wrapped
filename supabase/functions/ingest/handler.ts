// Ingest receiver. Contract: docs/ingest-contract.md.
//
// Never log payload text or error messages from Postgres (they can quote
// row values): logs carry kind, source name, status, sizes and timings only.
import postgres from "postgres";
import { redact, redactDeep } from "./redact.ts";
import { MAX_CHUNK_TEXT_BYTES, validateEnvelope } from "./validate.ts";
import { drain, json, readCapped, sha256Hex, TooLarge } from "../_shared/http.ts";

export const MAX_BODY_BYTES = 5 * 1024 * 1024;
const BUCKET = "transcripts";
const BACKFILL_SOURCE = "backfill";

export interface Deps {
  sql: postgres.Sql;
  storageUrl: string; // e.g. https://<ref>.supabase.co/storage/v1
  serviceKey: string;
  log?: (entry: Record<string, unknown>) => void;
}

export function makeHandler(deps: Deps) {
  const log = deps.log ?? ((e) => console.log(JSON.stringify(e)));

  return async function handle(req: Request): Promise<Response> {
    const started = Date.now();
    const entry: Record<string, unknown> = { fn: "ingest" };
    const done = (res: Response) => {
      entry.http = res.status;
      entry.ms = Date.now() - started;
      log(entry);
      return res;
    };

    try {
      if (req.method !== "POST") {
        await drain(req);
        return done(json(405, { error: "method_not_allowed" }));
      }

      // Auth: the source comes from the key, never from the body.
      const key = req.headers.get("x-ingest-key");
      if (!key || key.length > 512) {
        await drain(req);
        return done(json(401, { error: "unauthorized" }));
      }
      const keyHash = await sha256Hex(key);
      const [source] = await deps.sql<{ id: string; name: string }[]>`
        select id, name from public.sources where key_hash = ${keyHash} and revoked_at is null and kind = 'ingest'`;
      if (!source) {
        await drain(req);
        return done(json(401, { error: "unauthorized" }));
      }
      entry.source = source.name;

      let raw: Uint8Array;
      try {
        raw = await readCapped(req, MAX_BODY_BYTES);
      } catch (e) {
        if (e instanceof TooLarge) return done(json(413, { error: "payload_too_large" }));
        throw e;
      }
      entry.bytes = raw.byteLength;

      let env: Record<string, unknown>;
      try {
        env = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(raw));
      } catch {
        return done(json(400, { error: "bad_request", reason: "malformed JSON" }));
      }
      const reason = validateEnvelope(env);
      if (typeof env === "object" && env !== null && typeof env.kind === "string" && reason !== "unknown kind") {
        entry.kind = env.kind;
      }
      if (reason) {
        entry.reason = reason;
        return done(json(400, { error: "bad_request", reason }));
      }

      const kind = env.kind as string;
      const data = env.data as Record<string, unknown>;

      // The backfill key sends old chats on behalf of where they happened
      // (laptop, a cloud env), so for that key only, `data.source` names the
      // source a NEW chat gets: an existing, non-revoked source other than
      // backfill. A chat that already exists keeps its source. Any other key
      // sending `data.source` is refused (400), not silently ignored.
      let chatSource = source;
      if (data.source !== undefined && data.source !== null) {
        const [named] = source.name === BACKFILL_SOURCE && typeof data.source === "string" &&
            data.source !== BACKFILL_SOURCE
          ? await deps.sql<{ id: string; name: string }[]>`
              select id, name from public.sources where name = ${data.source} and revoked_at is null and kind = 'ingest'`
          : [];
        if (!named) {
          entry.reason = source.name === BACKFILL_SOURCE ? "unknown source" : "source not allowed";
          return done(json(400, { error: "bad_request", reason: entry.reason }));
        }
        chatSource = named;
        entry.as = named.name;
      }

      // Chunk text: check integrity, size, then strip.
      let chunkText: string | null = null;
      let chunkRedactions = 0;
      if (kind === "transcript_chunk") {
        const text = data.text as string;
        const bytes = new TextEncoder().encode(text);
        if (bytes.byteLength > MAX_CHUNK_TEXT_BYTES) return done(json(413, { error: "payload_too_large" }));
        if ((await sha256Hex(bytes)) !== data.sha256) {
          entry.reason = "sha256 mismatch";
          return done(json(400, { error: "bad_request", reason: "sha256 does not match text" }));
        }
        const r = redact(text);
        chunkText = r.text;
        chunkRedactions = r.count;
      }

      // Strip every other string value before anything is stored.
      const { text: _omit, ...dataWithoutText } = data;
      const strippedData = redactDeep(kind === "transcript_chunk" ? dataWithoutText : data);
      const strippedClient = redactDeep(env.client ?? {});
      const redactions = strippedData.count + strippedClient.count + chunkRedactions;
      entry.redactions = redactions;

      const stored: Record<string, unknown> = {
        v: env.v,
        kind,
        idempotency_key: env.idempotency_key,
        sent_at: env.sent_at,
        client: strippedClient.value,
        data: strippedData.value,
      };

      let objectPath: string | null = null;
      const cli = data.cli_session_id as string;
      const cloud = typeof data.cloud_session_id === "string" ? data.cloud_session_id : null;

      const result = await deps.sql.begin(async (tx) => {
        if (kind === "transcript_chunk") {
          // Storage folder = the chat's source. With a backfill data.source,
          // a chat that already exists keeps its own source, so look it up
          // (same lookup order as private.ingest_chat: cli id, then cloud id).
          let folder = chatSource.name;
          if (chatSource.id !== source.id) {
            const [existing] = await tx<{ name: string }[]>`
              select s.name from public.chats c join public.sources s on s.id = c.source_id
               where c.cli_session_id = ${cli}
                  or (${cloud}::text is not null and c.cloud_session_id = ${cloud}::text)
               order by (c.cli_session_id = ${cli}) desc
               limit 1`;
            if (existing) folder = existing.name;
          }
          objectPath = `${folder}/${encodeURIComponent(cli)}/${data.start_offset}.jsonl`;
          (stored.data as Record<string, unknown>).object_path = objectPath;
          (stored.data as Record<string, unknown>).receiver_redaction_count = chunkRedactions;
        }
        const [{ r }] = await tx<{ r: Record<string, unknown> }[]>`
          select private.ingest_apply(${chatSource.id}::uuid, ${tx.json(stored as postgres.JSONValue)}) as r`;
        if (chatSource.id !== source.id) {
          // Audit: the event keeps the sending key's source; chat_source_id
          // (0009) records the source of the chat it was applied to. Only the
          // row this transaction inserted matches received_at = now().
          await tx`
            update public.ingest_events e
               set source_id = ${source.id}::uuid,
                   chat_source_id = (
                     select c.source_id from public.chats c
                      where c.cli_session_id = ${cli}
                         or (${cloud}::text is not null and c.cloud_session_id = ${cloud}::text)
                      order by (c.cli_session_id = ${cli}) desc
                      limit 1)
             where e.idempotency_key = ${env.idempotency_key as string} and e.received_at = now()`;
        }
        if (r.action !== "store_chunk") return r;

        await uploadChunk(deps, objectPath!, chunkText!);
        const total = ((data.redaction_count as number | undefined) ?? 0) + chunkRedactions;
        const [{ r: r2 }] = await tx<{ r: Record<string, unknown> }[]>`
          select private.ingest_chunk_stored(
            ${r.event_id as string}::uuid, ${r.chat_id as string}::uuid,
            ${data.start_offset as number}, ${data.end_offset as number},
            ${data.sha256 as string}, ${objectPath!}, ${total}) as r`;
        return r2;
      });

      if (result.duplicate) {
        entry.status = "duplicate";
        return done(json(200, { ok: true, duplicate: true }));
      }
      if (result.conflict) {
        entry.status = "conflict";
        return done(json(200, { ok: true, duplicate: false, conflict: true, status: "conflict" }));
      }
      entry.status = "processed";
      return done(json(200, { ok: true, duplicate: false, kind, status: "processed", redactions }));
    } catch (e) {
      // Error name and SQLSTATE only: messages can contain payload values.
      const code = (e as { code?: string })?.code;
      entry.error = code ?? (e as Error)?.name ?? "unknown";
      // Safety net: data exceptions (22xxx) and integrity violations (23xxx)
      // will fail the same way on every retry, so they are the sender's 400.
      // 23505 (unique violation) is the exception: it comes from a race
      // (two first events for one chat) that a retry resolves.
      if (code && /^2[23]/.test(code) && code !== "23505") {
        return done(json(400, { error: "bad_request", reason: "invalid value" }));
      }
      return done(json(500, { error: "internal" }));
    }
  };
}

async function uploadChunk(deps: Deps, path: string, text: string) {
  const url = `${deps.storageUrl}/object/${BUCKET}/${path}`;
  const res = await fetch(url, {
    method: "POST",
    headers: {
      authorization: `Bearer ${deps.serviceKey}`,
      apikey: deps.serviceKey,
      "content-type": "application/x-ndjson",
      // Safe: a row for this (chat, offset) doesn't exist (checked under an
      // advisory lock), so anything at this path is an orphan from a failed
      // earlier attempt.
      "x-upsert": "true",
    },
    body: text,
  });
  await res.body?.cancel();
  if (!res.ok) {
    const err = new Error("storage upload failed");
    err.name = `StorageError${res.status}`;
    throw err;
  }
}
