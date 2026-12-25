// SPDX-License-Identifier: MIT
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router";
import { expect, test } from "vitest";
import { Pager } from "../components/common";
import { adjacentDays, FIRST_DAY, neighbours } from "./format";

const today = "2026-11-20";
test("day links stop at the first and the last day", () => {
  expect(adjacentDays("2026-11-01", today)).toEqual({ previous: "2026-10-31", next: "2026-11-02" });
  expect(adjacentDays(FIRST_DAY, today)).toEqual({ previous: null, next: "2026-10-25" });
  expect(adjacentDays(today, today)).toEqual({ previous: "2026-11-19", next: null });
});
test("a week step never passes an end, and a page outside links back to it", () => {
  expect(adjacentDays("2026-10-27", today, 7)).toEqual({ previous: FIRST_DAY, next: "2026-11-03" });
  expect(adjacentDays("2026-11-18", today, 7)).toEqual({ previous: "2026-11-11", next: today });
  expect(adjacentDays("1990-01-01", today)).toEqual({ previous: null, next: FIRST_DAY });
  expect(adjacentDays("2050-01-01", today)).toEqual({ previous: today, next: null });
});
test("month links stop at the first and the current month", () => {
  expect(neighbours("2026-10", "2026-09", "2026-11", "2026-10", "2026-11")).toEqual({ previous: null, next: "2026-11" });
  expect(neighbours("2026-11", "2026-10", "2026-12", "2026-10", "2026-11")).toEqual({ previous: "2026-10", next: null });
});
test("the pager renders no link past an end", () => {
  const html = renderToStaticMarkup(<MemoryRouter><Pager label="Days" previous={null} next="/day/2026-10-25/" previousLabel="Previous day" nextLabel="Next day" /></MemoryRouter>);
  expect(html).not.toContain("Previous day"); expect(html).toContain('href="/day/2026-10-25/"');
});
