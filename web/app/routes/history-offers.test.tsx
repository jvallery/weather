// SPDX-License-Identifier: MIT
import { afterEach, expect, test, vi } from "vitest";
import { createMemoryRouter, RouterProvider } from "react-router";
import { renderToStaticMarkup } from "react-dom/server";
import registry from "../fixtures/metric-registry.json";
import HistoryPage, { loader } from "./history";
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); vi.useRealTimers(); });

/** Renders one History page against the server's registry: its markup, its aggregate request and its links. */
async function visit(query: string, metrics: unknown = registry) {
  const requests: string[] = [];
  vi.stubEnv("API_ORIGIN", "http://api");
  vi.stubGlobal("fetch", vi.fn(async (url: URL) => {
    if (url.pathname.endsWith("/metrics")) return new Response(JSON.stringify(metrics));
    requests.push(url.pathname + url.search);
    return new Response(JSON.stringify({ generated_at: "2026-11-05T18:30:00Z", start: "2026-11-04T18:30:00Z", end: "2026-11-05T18:30:00Z", resolution: "300", items: [] }));
  }));
  const router = createMemoryRouter([{ path: "/weather/history/", loader, Component: HistoryPage }], { initialEntries: [`/weather/history/?${query}`] });
  if (!router.state.initialized) await new Promise<void>((resolve) => {
    const unsubscribe = router.subscribe((state) => {
      if (state.initialized) { unsubscribe(); resolve(); }
    });
  });
  expect(router.state.errors).toBeNull();
  const markup = renderToStaticMarkup(<RouterProvider router={router} />).replaceAll("&amp;", "&");
  router.dispose();
  const links = [...markup.matchAll(/href="\/weather\/history\/\?([^"]*)"/g)].map((match) => match[1]);
  const exports = [...markup.matchAll(/href="(\/api\/v1\/weather\/observations\?[^"]*)"/g)].map((match) => match[1]);
  return { markup, requests, links, exports };
}
const ranges = (links: string[], metric: string) => [...new Set(links.filter((link) => link.endsWith(`metric=${metric}`) && link.startsWith("range=")).map((link) => new URLSearchParams(link).get("range")))];

// app/tests/test_api.py sends each of these to the real API limits. After a change of the page: vitest run -u.
test("every request the page offers is in the contract file that the API test replays", async () => {
  vi.useFakeTimers({ now: Date.parse("2026-11-05T18:30:42Z"), toFake: ["Date"] });
  const offered = new Set<string>();
  // The date form across the end of daylight time: 1, 7, 31 and 365 local days, the first three an hour longer.
  const dates = ["from=2026-11-01&to=2026-11-01", "from=2026-10-26&to=2026-11-01", "from=2026-10-02&to=2026-11-01", "from=2025-11-02&to=2026-11-01"];
  const queue = ["metric=temperature", ...dates.map((date) => `${date}&metric=temperature`)];
  const seen = new Set(queue);
  for (const query of queue) {
    const page = await visit(query);
    expect(page.requests).toHaveLength(1);
    for (const request of [...page.requests, ...page.exports]) offered.add(request);
    for (const link of page.links) if (!seen.has(link)) { seen.add(link); queue.push(link); }
  }
  const charted = registry.metrics.filter((item) => item.statistics.length > 0);
  expect(new Set(queue.map((query) => new URLSearchParams(query).get("metric")))).toEqual(new Set(charted.map((item) => item.metric)));
  await expect(`${JSON.stringify([...offered].sort(), null, 2)}\n`).toMatchFileSnapshot("../../../docs/contracts/history-requests.json");
});

test("a measurement offers only the ranges and the export its limits allow", async () => {
  const week = await visit("range=7d&metric=wind_speed");
  expect(ranges(week.links, "wind_speed")).toEqual(["7d"]);
  expect(week.markup).toContain("up to 7 days for this measurement");
  expect(week.exports).toEqual([]);
  expect(week.markup).toContain("export up to 1 day at a time");
  expect((await visit("metric=wind_speed")).exports).toHaveLength(1);
  expect(ranges((await visit("metric=humidity")).links, "humidity")).toEqual(["7d", "31d", "90d", "365d"]);
});

test("a selection longer than the measurement allows shows its last part, says so and stays in the links", async () => {
  vi.useFakeTimers({ now: Date.parse("2026-11-20T18:30:00Z"), toFake: ["Date"] });
  const year = await visit("range=365d&metric=wind_speed");
  const read = new URL(year.requests[0], "http://api").searchParams;
  expect([read.get("start"), read.get("end"), read.get("resolution")]).toEqual(["2026-11-13T18:30:00.000Z", "2026-11-20T18:30:00.000Z", "3600"]);
  expect(year.markup).toContain("The last 7 days of the selected period are shown.");
  expect(year.markup).toMatch(/aria-current="page"[^>]*>7 days</);
  expect(year.links).toContain("range=365d&metric=temperature");
  const dates = await visit("from=2026-10-01&to=2026-10-31&metric=wind_speed");
  expect(dates.markup).toMatch(/name="from"[^>]*value="2026-10-25"/);
  expect((await visit("range=7d&metric=wind_speed")).markup).not.toContain("of the selected period");
});

test("a registry without limits, from an API of the version before, keeps the station-report ranges", async () => {
  const old = { metrics: registry.metrics.map((item) => ({ ...item, longest_aggregate_seconds: undefined, longest_raw_seconds: undefined })) };
  const page = await visit("range=31d&metric=humidity", old);
  expect(ranges(page.links, "humidity")).toEqual(["7d", "31d", "90d", "365d"]);
  expect(page.exports).toHaveLength(1);
});
