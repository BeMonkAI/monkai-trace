// Run with: node --test vercel-proxy/test/ (Node >= 23.6 strips TS types natively).
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import handler from "../api/proxy.ts";

const realFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = realFetch;
});

function mockFetch(impl: (url: string, init: RequestInit) => Promise<Response>) {
  const calls: { url: string; init: RequestInit }[] = [];
  globalThis.fetch = ((url: string, init: RequestInit) => {
    calls.push({ url, init });
    return impl(url, init);
  }) as typeof fetch;
  return calls;
}

test("non-/trace path returns structured 404 without calling upstream", async () => {
  const calls = mockFetch(async () => new Response("unreachable"));
  const res = await handler(new Request("https://api.monkai.com.br/other"));
  assert.equal(res.status, 404);
  const body = await res.json();
  assert.equal(body.error.code, "not_found");
  assert.equal(body.error.request_id, res.headers.get("x-request-id"));
  assert.equal(calls.length, 0);
});

test("strips /trace prefix and passes upstream status and body through", async () => {
  const calls = mockFetch(async () => new Response('{"ok":true}', { status: 201 }));
  const res = await handler(
    new Request("https://api.monkai.com.br/trace/v1/sessions/create?x=1"),
  );
  assert.equal(res.status, 201);
  assert.equal(await res.text(), '{"ok":true}');
  assert.ok(calls[0].url.endsWith("/functions/v1/monkai-api/v1/sessions/create?x=1"));
  assert.ok(calls[0].init.signal instanceof AbortSignal);
});

test("upstream network error returns JSON 502 with request_id", async () => {
  mockFetch(async () => {
    throw new TypeError("fetch failed");
  });
  const res = await handler(new Request("https://api.monkai.com.br/trace/v1/ping"));
  assert.equal(res.status, 502);
  const body = await res.json();
  assert.equal(body.error.code, "upstream_unavailable");
  assert.ok(body.error.request_id);
});

test("upstream timeout returns JSON 504", async () => {
  mockFetch(async () => {
    throw new DOMException("timed out", "TimeoutError");
  });
  const res = await handler(new Request("https://api.monkai.com.br/trace/v1/ping"));
  assert.equal(res.status, 504);
  assert.equal((await res.json()).error.code, "upstream_timeout");
});
