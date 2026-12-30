// Handler unit tests that need no stack (fake DB, counted request body).
import { assert, assertEquals } from "@std/assert";
import { makeHandler } from "../ingest/handler.ts";

// A DB that knows no source: every key is unknown.
const noSources = (() => Promise.resolve([])) as unknown as Parameters<typeof makeHandler>[0]["sql"];
const handle = makeHandler({ sql: noSources, storageUrl: "http://unused", serviceKey: "unused", log: () => {} });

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

for (const key of [null, "wrong-key"]) {
  Deno.test(`401 (${key ?? "no key"}) reads at most ~1 MiB of an unauthenticated body`, async () => {
    const body = countedBody(32 * 1024 * 1024);
    const headers: Record<string, string> = {};
    if (key) headers["x-ingest-key"] = key;
    const res = await handle(new Request("http://x/ingest", { method: "POST", headers, body: body.stream }));
    assertEquals(res.status, 401);
    assert(body.pulled() <= 1024 * 1024 + 2 * 64 * 1024, `read ${body.pulled()} bytes`);
  });
}

Deno.test("401 still drains a small body completely (keeps the connection usable)", async () => {
  const body = countedBody(512 * 1024);
  const res = await handle(new Request("http://x/ingest", { method: "POST", headers: { "x-ingest-key": "k" }, body: body.stream }));
  assertEquals(res.status, 401);
  assertEquals(body.pulled(), 512 * 1024);
});
