// SPDX-License-Identifier: MIT
import { afterEach, expect, test, vi } from "vitest";
import { aggregatesRead, currentRead, LOADER_BUDGET_MS, publicRead } from "./public-api.server";
import { parseCurrent } from "./weather-api";
import fixture from "../fixtures/current.json";
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });
test("only the fixed API upstream is used; visitor URLs never become targets", async () => {
  vi.stubEnv("API_ORIGIN", "https://example.invalid/private");
  const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
  expect(await publicRead("/api/v1/weather/current", parseCurrent, new AbortController().signal)).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});
test("unknown upstream fields never reach the page and malformed bodies are unavailable", async () => {
  vi.stubEnv("API_ORIGIN", "http://api");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ ...fixture, private_notes: "synthetic private marker" }))));
  const parsed = await publicRead("/api/v1/weather/current", parseCurrent, new AbortController().signal);
  expect(parsed).not.toBeNull(); expect(JSON.stringify(parsed)).not.toContain("private");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ ...fixture, metrics: "synthetic" }))));
  expect(await publicRead("/api/v1/weather/current", parseCurrent, new AbortController().signal)).toBeNull();
});
test("concurrent requests retain their own result and receive no cookie forwarding", async () => {
  vi.stubEnv("API_ORIGIN", "http://api");
  const fetch = vi.fn().mockImplementationOnce(async () => new Response(JSON.stringify({ ...fixture, station_alias: "synthetic-A" }))).mockImplementationOnce(async () => new Response(JSON.stringify({ ...fixture, station_alias: "synthetic-B" })));
  vi.stubGlobal("fetch", fetch);
  const results = await Promise.all([publicRead("/api/v1/weather/current", parseCurrent, new AbortController().signal), publicRead("/api/v1/weather/current", parseCurrent, new AbortController().signal)]);
  expect(results.map((result) => result?.station_alias)).toEqual(["synthetic-A", "synthetic-B"]);
  expect(fetch.mock.calls.every((call) => Object.keys(call[1].headers).join() === "Accept")).toBe(true);
});

test("SSR API admission is bounded, reports overload as busy and releases capacity after completion", async () => {
  vi.stubEnv("API_ORIGIN", "http://api");
  const complete: Array<(response: Response) => void> = [];
  const fetch = vi.fn(() => new Promise<Response>((resolve) => complete.push(resolve)));
  vi.stubGlobal("fetch", fetch);
  const work = Array.from({ length: 18 }, () => publicRead("/api/v1/weather/current", parseCurrent, new AbortController().signal));
  expect(fetch).toHaveBeenCalledTimes(16);
  for (const resolve of complete) resolve(new Response(JSON.stringify(fixture)));
  const settled = await Promise.allSettled(work);
  expect(settled.filter((result) => result.status === "fulfilled" && result.value)).toHaveLength(16);
  // Overload is a distinct retryable state, never "API unavailable".
  expect(settled.filter((result) => result.status === "rejected").map((result) => (result as PromiseRejectedResult).reason)).toEqual(Array(2).fill(expect.objectContaining({ data: "busy", init: expect.objectContaining({ status: 503 }) })));
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(fixture))));
  expect(await publicRead("/api/v1/weather/current", parseCurrent, new AbortController().signal)).not.toBeNull();
});

test("bounded history input errors keep only safe codes and resolution suggestions", async () => {
  vi.stubEnv("API_ORIGIN", "http://api");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ code: "range_too_large", message: "synthetic private diagnostic", request_id: "synthetic-private-id", suggested_resolution_seconds: 3600 }), { status: 400 })));
  const result = await aggregatesRead(new Request("https://weather.example/history"), new URLSearchParams());
  expect(result).toEqual({ kind: "invalid", issue: { code: "range_too_large", suggestedResolutionSeconds: 3600 } });
  expect(JSON.stringify(result)).not.toContain("private");
});
test("a successful unavailable response is distinct from an upstream transport failure", async () => {
  vi.stubEnv("API_ORIGIN", "http://api");
  const unavailable = { ...fixture, data_state: "unavailable", metrics: [] };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify(unavailable))));
  expect((await currentRead(new Request("https://weather.example"))).apiUnavailable).toBe(false);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("{}", { status: 503 })));
  expect((await currentRead(new Request("https://weather.example"))).apiUnavailable).toBe(true);
});

test("a full API history queue is busy, never unavailable", async () => {
  vi.stubEnv("API_ORIGIN", "http://api");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("{}", { status: 429 })));
  await expect(aggregatesRead(new Request("https://weather.example/history"), new URLSearchParams())).rejects.toMatchObject({ data: "busy", init: { status: 503 } });
});
test("consecutive reads of one document share one budget below the server's 15 s", async () => {
  expect(LOADER_BUDGET_MS).toBeLessThan(15_000);
  vi.stubEnv("API_ORIGIN", "http://api");
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(fixture))));
  const limits = vi.spyOn(AbortSignal, "timeout"), clock = vi.spyOn(performance, "now").mockReturnValue(1000);
  try {
    const request = new Request("https://weather.example/history"), day = new URLSearchParams({ resolution: "day" });
    await aggregatesRead(request, day);
    clock.mockReturnValue(6000);
    await aggregatesRead(request, day);
    clock.mockReturnValue(60_000);
    await aggregatesRead(request, day);
    expect(limits.mock.calls.map(([ms]) => ms)).toEqual([LOADER_BUDGET_MS, LOADER_BUDGET_MS - 5000, 0]);
  } finally { clock.mockRestore(); limits.mockRestore(); }
});

test.each(["cursor=abc", "origin=toString"])("bad event filter %s yields a client error", async (query) => {
  const { loader } = await import("../routes/events");
  const fetch = vi.fn().mockResolvedValue(Response.json({ code: "invalid_cursor" }, { status: 400 }));
  vi.stubGlobal("fetch", fetch);
  const request = new Request(`https://weather.example/events/?${query}`);
  await expect(loader({ request } as Parameters<typeof loader>[0])).rejects.toMatchObject({ status: 400 });
  expect(fetch).toHaveBeenCalledTimes(query.startsWith("origin") ? 0 : 1);
});
