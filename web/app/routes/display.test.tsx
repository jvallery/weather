// SPDX-License-Identifier: MIT
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test } from "vitest";
import { hours } from "../lib/almanac";
import { offsetLabel } from "../components/stills";
import About from "./about";

test("rounded durations carry into the larger unit", () => {
  expect(hours(35999)).toBe("10 h");
  expect(offsetLabel(-119.99)).toBe("−2 min 0.0 s from :30");
});

test("About explains the imported station history", () => {
  expect(renderToStaticMarkup(<About />)).toContain("imported observations");
});
