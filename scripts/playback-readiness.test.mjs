// SPDX-License-Identifier: MIT
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

// Exercise the Playwright setup with a virtual clock and no browser dependencies.
// Only these helpers are needed. Remove their parameter annotations for plain Node.
const spec = readFileSync(new URL("../web/e2e/public.spec.ts", import.meta.url), "utf8");
const source = spec.match(/^async function (?:mappedCursor|ready)\(.*?^}/gms)
  .join("\n").replaceAll(": Page", "").replaceAll(": HTMLVideoElement", "");

test("metadata can arrive more than one assertion window before the first mapped frame", async () => {
  let now = 0;
  const mappedAt = 6000;
  const document = {
    getElementById: () => ({ dataset: { frame: now >= mappedAt ? "0" : "" } }),
    querySelector: () => null,
  };
  const page = {
    async waitForFunction(predicate) {
      if (!predicate()) now = mappedAt;
      assert.ok(predicate());
    },
    locator: () => ({ evaluate: (read) => read({ readyState: 4 }) }),
    getByRole: () => ({}),
  };
  const expect = Object.assign(() => ({
    toHaveCount: (count) => assert.equal(count, 0),
    toBeVisible() {},
    toHaveAttribute(name, pattern) {
      assert.equal(name, "data-frame");
      assert.match(now + 5000 >= mappedAt ? "0" : "", pattern);
    },
  }), { poll: (read) => ({ toBeGreaterThanOrEqual: async (value) => assert.ok(await read() >= value) }) });
  const ready = runInNewContext(source + "\nready", { document, expect });
  await ready(page);
  assert.equal(now, mappedAt);
});
