import { HttpError } from "./httpError.ts";

/** POST `body` to an SSE endpoint and hand each frame's event name and raw
 *  data to `onEvent`, resolving when the stream ends. */
export async function postSse(url: string, body: unknown, onEvent: (event: string, data: string) => void): Promise<void> {
  const resp = await fetch(url, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  if (!resp.ok || !resp.body) throw new HttpError(url, resp.status);
  const reader = resp.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    // sse_starlette frames are CRLF-delimited; normalize so the blank-line
    // split works regardless of the server's line endings.
    buf = (buf + dec.decode(value, { stream: true })).replace(/\r\n/g, "\n");
    const frames = buf.split("\n\n");
    buf = frames.pop() ?? "";
    for (const f of frames) {
      const ev = /event: (\w+)/.exec(f)?.[1];
      const data = /data: (.*)/s.exec(f)?.[1];
      if (ev && data) onEvent(ev, data);
    }
  }
}

/** POST a batch whose items stream back one `result` frame each, in any order.
 *  Every item in `numbers` reaches `onResult` exactly once: one the stream ended
 *  without answering is an `error` when the server refused the batch, and
 *  `tracking-lost` when the connection dropped. */
export async function postBatch<R>(url: string, body: unknown, numbers: number[], numberOf: (r: R) => number,
  onResult: (r: R) => void, unanswered: (n: number, status: "error" | "tracking-lost", detail: string) => R): Promise<void> {
  const pending = new Set(numbers);
  let refusal: string | null = null;
  try {
    await postSse(url, body, (ev, data) => {
      if (ev === "error") refusal = data;
      if (ev !== "result") return;
      const r = JSON.parse(data) as R;
      pending.delete(numberOf(r));
      onResult(r);
    });
  } catch (e) {
    if (e instanceof HttpError) refusal = e.message;
  }
  for (const n of pending) {
    onResult(refusal === null
      ? unanswered(n, "tracking-lost", "lost the connection before a result came back; it may have gone through")
      : unanswered(n, "error", refusal));
  }
}
