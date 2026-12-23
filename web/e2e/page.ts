// SPDX-License-Identifier: MIT
import AxeBuilder from "@axe-core/playwright";
import { expect, type Page } from "@playwright/test";

/** Waits until the page has fetched everything. Playwright 1.64 can lose "networkidle": when nothing was in flight for
 * half a second before the load event and another request ended before it too, as on a busy machine, Playwright takes
 * the state back at that event and does not look again before one more request has ended. This is that request; in
 * Chromium it ends only when its body is read. */
export async function networkIdle(page: Page) {
  await page.evaluate(async () => { await (await fetch("/healthz")).text(); });
  await page.waitForLoadState("networkidle");
}

/** What axe finds against WCAG 2.2 AA. By default axe opens a second page only to join the results of a page and its
 * frames, and lists every element that passes. No page of the app has a frame, so legacy mode, which stays in the
 * page, finds the same. */
export async function violations(page: Page) {
  expect(page.frames()).toHaveLength(1);
  const axe = new AxeBuilder({ page }).options({ resultTypes: ["violations"] }).withTags(["wcag2a", "wcag2aa", "wcag21aa", "wcag22aa"]);
  return (await axe.setLegacyMode().analyze()).violations;
}
