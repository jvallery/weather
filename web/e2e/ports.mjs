// SPDX-License-Identifier: MIT
/** Every Playwright worker has a fixture API, a web server and an ingress of its own (playwright.config.ts): a test
 * sets the state of the API for itself and counts what the web server has in hand. */
export const WORKERS = 3;

/** The ports of one worker. Playwright numbers its workers from 0 in TEST_PARALLEL_INDEX, and a worker that replaces
 * another one after a failure keeps its number.
 * @param {number} [worker] */
export function ports(worker = Number(process.env.TEST_PARALLEL_INDEX ?? 0)) {
  const first = 4173 + 10 * worker;
  return { ingress: first, api: first + 1, web: first + 2, metrics: first + 3 };
}
