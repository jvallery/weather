// SPDX-License-Identifier: MIT
import { defineConfig } from "vitest/config";
// Each test file gets a fresh context of its own in one process. A process for each file does the same with three times
// the work.
export default defineConfig({ test: { pool: "vmThreads", maxWorkers: 1, include: ["app/**/*.test.{ts,tsx}"] } });
