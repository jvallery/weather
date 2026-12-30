// @vitest-environment jsdom
// SPDX-License-Identifier: MIT
import { act, cleanup, render } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import Events, { loader as eventsLoader } from "./events";
import Stills, { loader as stillsLoader } from "./stills";
import events from "../fixtures/events.json";
import stills from "../fixtures/stills.json";
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

test.each([["/events/", events, eventsLoader, Events], ["/stills/", stills, stillsLoader, Stills]] as const)("the filters of %s keep metric units", async (path, fixture, loader, Component) => {
  vi.stubEnv("API_ORIGIN", "http://api");
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(fixture))));
  for (const [search, expected] of [["?units=metric", "metric"], ["", null]] as const) {
    const router = createMemoryRouter([{ path, loader, Component }], { initialEntries: [path + search] });
    await act(async () => { render(<RouterProvider router={router} />); });
    await vi.waitFor(() => expect(document.querySelector("form.filters")).toBeTruthy());
    expect(new FormData(document.querySelector<HTMLFormElement>("form.filters")!).get("units")).toBe(expected);
    router.dispose(); cleanup();
  }
});
