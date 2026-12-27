// SPDX-License-Identifier: MIT
import { expect, test } from "vitest";
import { routeName, isHistory } from "../admission.mjs";
import { staticCacheControl } from "../security-headers.mjs";

test("only fingerprinted assets are immutable", () => {
  expect(staticCacheControl("/build/client/robots.txt")).toBe("public, max-age=300");
  expect(staticCacheControl("/build/client/assets/app-AbC123xy.js")).toContain("max-age=31536000, immutable");
});
test.each(["/stills", "/stills/", "/stills.data", "/stills/_.data"])("groups %s with stills", path => {
  expect(routeName(path)).toBe("/stills/");
});
test("data requests share bounded labels and history limits with documents", () => {
  expect(routeName("/_root.data")).toBe("/");
  expect(routeName("/day/2026-01-02.data")).toBe("/day/:date/");
  expect(routeName("/Weather/HISTORY/_.data")).toBe("/weather/history/");
  expect(isHistory("/Weather/HISTORY.data")).toBe(true);
  expect(isHistory("/weather/history-extra")).toBe(false);
});
