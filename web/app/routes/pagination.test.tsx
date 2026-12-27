// SPDX-License-Identifier: MIT
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderToStaticMarkup } from "react-dom/server";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import catalog from "../fixtures/catalog.json";
import events from "../fixtures/events.json";
import Archive, { loader as archive } from "./archive";
import Day, { loader as day } from "./day";
import VideoPage, { loader as video } from "./video";

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

function page(Component: typeof Day, data: unknown) {
  const router = createMemoryRouter([{ id: "page", path: "/", Component }], {
    hydrationData: { loaderData: { page: data } },
  });
  return renderToStaticMarkup(<QueryClientProvider client={new QueryClient()}><RouterProvider router={router} /></QueryClientProvider>);
}

const args = {
  request: new Request("https://weather.example/"),
  params: { date: "2026-10-31", camera: "skycam_east", segment: "overnight", year: "2026", month: "10" },
} as unknown as Parameters<typeof day>[0];

test("a day with another events page identifies the partial list", async () => {
  vi.stubEnv("API_ORIGIN", "http://api");
  vi.stubGlobal("fetch", async (url: URL) => Response.json(url.pathname.endsWith("/events") ? { ...events, next_cursor: "more" } : {}));
  const html = page(Day, await day(args));
  expect(html).toContain("Showing the first");
  expect(html).toContain("/events/?day=2026-10-31");
});

test("overnight recordings flag truncation even when only the second day has more events", async () => {
  vi.stubEnv("API_ORIGIN", "http://api");
  vi.stubGlobal("fetch", async (url: URL) => Response.json(url.pathname.endsWith("/events")
    ? { ...events, items: [], next_cursor: url.searchParams.get("day") === "2026-11-01" ? "more" : null }
    : url.pathname.endsWith("/timelapses") ? catalog : {}));
  const html = page(VideoPage, await video(args));
  expect(html).toContain("Weather events in this recording");
  expect(html).not.toContain("No weather events recorded");
  expect(html).toContain("Some events may be missing");
  expect(html).toContain("/events/?day=2026-11-01&amp;camera=skycam_east");
});

test("a failed second archive page leaves the first visible and marked incomplete", async () => {
  vi.stubEnv("API_ORIGIN", "http://api");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json({ items: [{
    video_id: "00000000-0000-4000-8000-000000000001", camera: "skycam_east", cycle_date: "2026-10-01",
    segment: "daytime", state: "partial", reason: "low_coverage",
  }], next_cursor: "more" })).mockResolvedValueOnce(new Response(null, { status: 503 })));
  const html = page(Archive, await archive(args));
  expect(html).toContain("1 recording");
  expect(html).toContain("This month is incomplete");
  expect(html).not.toContain("No recordings");
});
