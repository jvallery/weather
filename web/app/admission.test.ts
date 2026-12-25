// SPDX-License-Identifier: MIT
import { expect, test } from "vitest";
import { createAdmission } from "../admission.mjs";

test("ten slow history requests from one address leave a slot for another visitor", () => {
  const admit = createAdmission();
  const slow = Array.from({ length: 10 }, () => admit("192.0.2.1", true));
  expect(slow.filter((slot) => slot.release)).toHaveLength(2);
  expect(slow.filter((slot) => slot.refused === "client_limit")).toHaveLength(8);
  expect(admit("192.0.2.1", false).release).toBeDefined();
  expect(admit("192.0.2.1", false).refused).toBe("client_limit");
  expect(admit("192.0.2.2", true).release).toBeDefined();
});
test("a slot is released once, and the totals still hold without an address", () => {
  const admit = createAdmission();
  const slots = Array.from({ length: 4 }, (_, index) => admit(undefined, index < 3));
  expect(slots.every((slot) => slot.release)).toBe(true);
  expect(admit(undefined, false).refused).toBe("overloaded");
  slots[0].release!(); slots[0].release!();
  expect(admit(undefined, true).release).toBeDefined();
  expect(admit(undefined, false).refused).toBe("overloaded");
});
