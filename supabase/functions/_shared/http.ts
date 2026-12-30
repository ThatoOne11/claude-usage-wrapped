// HTTP helpers shared by the ingest and insights functions:
// key hashing, size-capped body reads, and draining a body before an early reply.
export const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

export async function sha256Hex(data: string | Uint8Array): Promise<string> {
  const bytes = typeof data === "string" ? new TextEncoder().encode(data) : data;
  const digest = await crypto.subtle.digest("SHA-256", bytes as Uint8Array<ArrayBuffer>);
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

export class TooLarge extends Error {}

// Before replying early, read and discard the body: replying before the
// client has finished sending breaks its keep-alive connection (the next
// request on it fails with a 502 from the gateway). Authenticated senders
// (413) get up to 64 MiB drained; unauthenticated ones (401/405) only 1 MiB,
// so anyone on the internet can't make the function read 64 MiB.
const MAX_DRAIN_BYTES = 64 * 1024 * 1024;
const MAX_UNAUTH_DRAIN_BYTES = 1024 * 1024;

export async function drainReader(reader: ReadableStreamDefaultReader<Uint8Array>, seen = 0, cap = MAX_DRAIN_BYTES) {
  let total = seen;
  while (total <= cap) {
    const next = await reader.read();
    if (next.done) return;
    total += next.value.byteLength;
  }
  await reader.cancel().catch(() => {});
}

/** Read and discard an unauthenticated body, up to 1 MiB. */
export async function drain(req: Request) {
  if (req.body && !req.bodyUsed) await drainReader(req.body.getReader(), 0, MAX_UNAUTH_DRAIN_BYTES).catch(() => {});
}

export async function readCapped(req: Request, max: number): Promise<Uint8Array> {
  if (!req.body) return new Uint8Array();
  const reader = req.body.getReader();
  const parts: Uint8Array[] = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > max) {
      parts.length = 0;
      await drainReader(reader, total);
      throw new TooLarge();
    }
    parts.push(value);
  }
  const out = new Uint8Array(total);
  let off = 0;
  for (const p of parts) {
    out.set(p, off);
    off += p.byteLength;
  }
  return out;
}
