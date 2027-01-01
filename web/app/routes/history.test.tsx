// SPDX-License-Identifier: MIT
import { afterEach, expect, test, vi } from "vitest";
import { createMemoryRouter, RouterProvider } from "react-router";
import { renderToStaticMarkup } from "react-dom/server";
import HistoryPage, { loader, resolutionFor } from "./history";
import registry from "../fixtures/metric-registry.json";
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });
const DAY = 86_400_000;

test("windows longer than 31 days use one point per local day", () => {
  expect(resolutionFor(DAY)).toBe("300");
  expect(resolutionFor(31 * DAY)).toBe("10800");
  expect(resolutionFor(90 * DAY)).toBe("day");
  expect(resolutionFor(365 * DAY)).toBe("day");
});

async function run(query: string) {
  vi.stubEnv("API_ORIGIN", "http://api");
  const fetch = vi.fn(async () => new Response(JSON.stringify({ code: "unavailable" }), { status: 503 }));
  vi.stubGlobal("fetch", fetch);
  return { fetch, result: loader({ request: new Request(`https://weather.example/weather/history/?${query}`), params: {}, context: {} } as unknown as Parameters<typeof loader>[0]) };
}

test("a local date range spans whole America/Denver days, inclusive, across DST", async () => {
  const { fetch, result } = await run("from=2025-11-01&to=2026-10-31&metric=temperature");
  const data = await result;
  // Nov 1 2025 starts at MDT midnight (06:00Z); the day after Oct 31 2026 starts at MDT midnight too.
  expect([data.start, data.end]).toEqual(["2025-11-01T06:00:00.000Z", "2026-11-01T06:00:00.000Z"]);
  expect(data.resolution).toBe("day");
  expect([data.from, data.to]).toEqual(["2025-11-01", "2026-10-31"]);
  // A year is past the raw export's 31-day page budget: no export link.
  expect(data.exportUrl).toBeNull();
  const aggregate = fetch.mock.calls.map((call) => String(call[0])).find((url) => url.includes("/aggregates"));
  expect(aggregate).toContain("resolution=day");
});

test("more than a year, or a malformed range, is rejected", async () => {
  for (const query of ["from=2025-01-01&to=2026-06-01", "from=2026-06-01", "from=junk&to=2026-06-01", "from=2026-06-01&to=junk", "from=junk&to=2026-06-01"]) {
    const { result } = await run(query);
    await expect(result).rejects.toBeInstanceOf(Response);
  }
});

test("relative and explicit windows are whole minutes, and an unknown range is rejected", async () => {
  vi.useFakeTimers({ now: Date.parse("2026-11-20T18:30:42.517Z"), toFake: ["Date"] });
  try {
    const week = await (await run("range=7d")).result;
    expect([week.start, week.end, week.range]).toEqual(["2026-11-13T18:30:00.000Z", "2026-11-20T18:30:00.000Z", "7d"]);
    const fixed = await (await run("start=2026-11-01T06:00:12.345Z&end=2026-11-01T06:00:20Z")).result;
    expect([fixed.start, fixed.end, fixed.range]).toEqual(["2026-11-01T06:00:00.000Z", "2026-11-01T06:01:00.000Z", null]);
  } finally { vi.useRealTimers(); }
  for (const query of ["range=8d", "range=toString", "start=invalid"]) await expect((await run(query)).result).rejects.toBeInstanceOf(Response);
});

async function hrefs(query: string) {
  await run(query); // stubs the API
  const router = createMemoryRouter([{ path: "/weather/history/", loader, Component: HistoryPage }], { initialEntries: [`/weather/history/?${query}`] });
  await vi.waitFor(() => expect(router.state.initialized).toBe(true));
  return [...renderToStaticMarkup(<RouterProvider router={router} />).matchAll(/href="\/weather\/history\/\?([^"]*)"/g)].map((match) => match[1].replaceAll("&amp;", "&"));
}
test("range links are relative, so a page never links a new instant", async () => {
  expect(await hrefs("metric=humidity")).toEqual(["metric=humidity", "range=7d&metric=humidity", "range=31d&metric=humidity", "range=90d&metric=humidity", "range=365d&metric=humidity"]);
  expect((await hrefs("from=2026-11-01&to=2026-11-02")).join()).not.toMatch(/start=|end=/);
});

type Bin = { start: string; end: string; value: number | null; support: number };
/** The page's markup for these mean temperatures; the reads of aggregates are counted. */
async function show(query: string, bins: Bin[] = []) {
  vi.stubEnv("API_ORIGIN", "http://api");
  let reads = 0;
  const items = bins.map(({ start, end, value, support }) => {
    const expected = (Date.parse(end) - Date.parse(start)) / 1000;
    return { metric: "temperature", statistic: "mean", start, end, value, unit: "degC", coverage: { fraction: support / expected, support_seconds: support, expected_seconds: expected }, evidence_count: 1, evidence_hash: null, reason: null, direction_state: null, rose: null };
  });
  vi.stubGlobal("fetch", vi.fn(async (url: URL) => {
    if (url.pathname.endsWith("/metrics")) return new Response(JSON.stringify(registry));
    reads++;
    return new Response(JSON.stringify({ generated_at: "2026-11-20T00:00:00Z", start: bins[0]?.start, end: bins.at(-1)?.end, resolution: "300", items }));
  }));
  const router = createMemoryRouter([{ path: "/weather/history/", loader, Component: HistoryPage }], { initialEntries: [`/weather/history/?units=metric&${query}`] });
  await vi.waitFor(() => expect(router.state.initialized).toBe(true));
  expect(router.state.errors).toBeNull();
  const markup = renderToStaticMarkup(<RouterProvider router={router} />);
  router.dispose();
  const figure = (label: string) => markup.match(new RegExp(`<dt>${label}</dt><dd>([^<]*)`))?.[1];
  return { markup, reads, mean: figure("Mean"), coverage: figure("Coverage") };
}

test("weights the mean by covered time", async () => {
  const at = (time: string) => `2026-12-15T${time}:00Z`;
  // A partial first interval: 60 s at 0 and 540 s at 20 are 18, not 10.
  const first = await show("start=2026-12-15T19:39:00Z&end=2026-12-15T19:49:00Z", [{ start: at("19:39"), end: at("19:40"), value: 0, support: 60 }, { start: at("19:40"), end: at("19:49"), value: 20, support: 540 }]);
  expect([first.mean, first.coverage]).toEqual(["18 °C", "100%"]);
  // A partial last interval, and gaps: one interval half observed, one not at all.
  const gaps = await show("start=2026-12-15T19:40:00Z&end=2026-12-15T19:56:00Z", [
    { start: at("19:40"), end: at("19:45"), value: 10, support: 300 }, { start: at("19:45"), end: at("19:50"), value: 20, support: 150 },
    { start: at("19:50"), end: at("19:55"), value: null, support: 0 }, { start: at("19:55"), end: at("19:56"), value: 40, support: 60 },
  ]);
  // (10 * 300 + 20 * 150 + 40 * 60) / 510 and 510 of 960 seconds.
  expect([gaps.mean, gaps.coverage]).toEqual(["16.5 °C", "53%"]);
});
test("a local day of 25 or 23 hours counts with its own length", async () => {
  const autumn = await show("from=2026-11-01&to=2026-11-02", [{ start: "2026-11-01T06:00:00Z", end: "2026-11-02T07:00:00Z", value: 0, support: 90_000 }, { start: "2026-11-02T07:00:00Z", end: "2026-11-03T07:00:00Z", value: 49, support: 43_200 }]);
  expect([autumn.mean, autumn.coverage]).toEqual(["15.9 °C", "76%"]); // 49 * 12 / 37 h; 37 of 49 h
  const spring = await show("from=2026-03-08&to=2026-03-09", [{ start: "2026-03-08T07:00:00Z", end: "2026-03-09T06:00:00Z", value: 0, support: 82_800 }, { start: "2026-03-09T06:00:00Z", end: "2026-03-10T06:00:00Z", value: 47, support: 86_400 }]);
  expect([spring.mean, spring.coverage]).toEqual(["24 °C", "100%"]); // 47 * 24 / 47 h
});
test("the date form accepts a From date after the To date it was opened with", async () => {
  const { markup } = await show("from=2026-12-15&to=2026-12-16");
  const inputs = [...markup.matchAll(/<input type="date"[^>]*>/g)].map(([input]) => input);
  expect(inputs).toHaveLength(2);
  for (const input of inputs) expect(input).not.toMatch(/\s(min|max)=/);
});
test("dates in the wrong order are explained beside the form, which keeps them", async () => {
  for (const [from, to] of [["2026-06-02", "2026-06-01"], ["2026-06-02", "2024-06-01"]]) {
    const { markup, reads } = await show(`from=${from}&to=${to}&metric=humidity`);
    expect(reads).toBe(0);
    expect(markup).toContain(`From (${from}) is after To (${to}). Choose a From date on or before the To date.`);
    expect(markup).toMatch(new RegExp(`name="from"[^>]*value="${from}"`));
    expect(markup).toMatch(new RegExp(`name="to"[^>]*value="${to}"`));
    expect(markup).not.toMatch(/unavailable|Data table|<time/);
  }
});
test("366 local days with the extra autumn hour are a valid range", async () => {
  const data = await (await run("from=2027-11-07&to=2028-11-06")).result;
  expect([data.from, data.to, data.end]).toEqual(["2027-11-07", "2028-11-06", "2028-11-07T07:00:00.000Z"]);
  await expect((await run("from=2027-11-07&to=2028-11-07")).result).rejects.toBeInstanceOf(Response);
});
