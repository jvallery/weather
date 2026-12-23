// SPDX-License-Identifier: MIT
import { defineConfig, devices } from "@playwright/test";
import { ports, WORKERS } from "./e2e/ports.mjs";

/** The servers of one worker. The fixtures share a process, and find their ports as the tests do, by the worker's number. */
function servers(worker: number) {
  const { ingress, api, web, metrics } = ports(worker);
  const server = (command: string, port: number, env: Record<string, string> = {}) => ({
    command, url: `http://localhost:${port}/healthz`, reuseExistingServer: false, timeout: 30_000,
    env: { WEATHER_CI_IN_CLUSTER: "1", TEST_PARALLEL_INDEX: String(worker), ...env },
  });
  return [
    server("node server.mjs", web, { NODE_ENV: "production", API_ORIGIN: `http://localhost:${api}`, PORT: String(web), METRICS_PORT: String(metrics) }),
    server("node --import ./e2e/fixture-api.mjs e2e/fixture-ingress.mjs", ingress),
  ];
}

export default defineConfig({
  testDir: "./e2e", testMatch: "**/*.spec.ts", fullyParallel: true, workers: WORKERS,
  // weather#209: e2e/warm-up.ts renders every route once before any engine runs.
  globalSetup: "./e2e/warm-up.ts",
  timeout: 30_000, retries: 0, outputDir: "../artifacts/playwright",
  reporter: [["list"], ["json", { outputFile: "../artifacts/playwright-results.json" }]],
  // No trace: recording one slows every test, and nobody could read it, because the files of a CI job go with the job.
  // The report prints what failed.
  use: { baseURL: `http://localhost:${ports().ingress}`, trace: "off" },
  projects: [
    { name: "chromium", use: { ...devices["Desktop Chrome"] } },
    // Without a graphics card Mesa draws for WebKit on the processor, by default with a thread for every processor of the
    // machine. One thread draws as fast for less than half of the work. The device has two pixels for a CSS pixel in
    // both directions; with one, as in the other engines, the job needs 250 MiB less memory. The tests that can see a
    // difference still get two (plotTest in e2e/public.spec.ts).
    { name: "webkit", timeout: 45_000, use: { ...devices["Desktop Safari"], deviceScaleFactor: 1, launchOptions: { env: { ...process.env, LP_NUM_THREADS: "1" } } } },
    { name: "firefox", timeout: 45_000, use: { ...devices["Desktop Firefox"] } },
  ],
  webServer: Array.from({ length: WORKERS }, (_, worker) => servers(worker)).flat(),
});
