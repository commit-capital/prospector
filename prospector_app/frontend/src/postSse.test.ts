import assert from "node:assert/strict";
import { test, type TestContext } from "node:test";
import { postBatch } from "./postSse.ts";

interface Result { pr: number; status: string }

const frame = (event: string, data: string) => `event: ${event}\r\ndata: ${data}\r\n\r\n`;
const result = (pr: number) => frame("result", JSON.stringify({ pr, status: "executed" }));

async function run(t: TestContext, answer: () => Response): Promise<Result[]> {
  t.mock.method(globalThis, "fetch", async () => answer());
  const seen: Result[] = [];
  await postBatch<Result>("/batch", {}, [1, 2, 3], (r) => r.pr, (r) => seen.push(r),
    (pr, status) => ({ pr, status }));
  return seen;
}

const partial = (end: (c: ReadableStreamDefaultController<Uint8Array>) => void) => () => {
  let sent = false;
  return new Response(new ReadableStream<Uint8Array>({
    pull(c) {
      if (sent) return end(c);
      sent = true;
      c.enqueue(new TextEncoder().encode(result(2)));
    },
  }));
};

const LOST = [
  { pr: 2, status: "executed" }, { pr: 1, status: "tracking-lost" }, { pr: 3, status: "tracking-lost" },
];

test("a dropped connection settles every unanswered item", async (t) => {
  assert.deepEqual(await run(t, partial((c) => c.error(new TypeError("network error")))), LOST);
});

test("a stream that ends early settles every unanswered item", async (t) => {
  assert.deepEqual(await run(t, partial((c) => c.close())), LOST);
});

test("a refused batch reports every item as an error", async (t) => {
  const refused = [1, 2, 3].map((pr) => ({ pr, status: "error" }));
  assert.deepEqual(await run(t, () => new Response(frame("error", "over the cap"))), refused);
  assert.deepEqual(await run(t, () => new Response(null, { status: 409 })), refused);
});

test("a complete batch reports each item once", async (t) => {
  const seen = await run(t, () => new Response([3, 1, 2].map(result).join("") + frame("done", "{}")));
  assert.deepEqual(seen.map((r) => r.pr), [3, 1, 2]);
});
