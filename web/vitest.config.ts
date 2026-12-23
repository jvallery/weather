// SPDX-License-Identifier: MIT
import { defineConfig } from "vitest/config";
export default defineConfig({ test: { maxWorkers: 3, include: ["app/**/*.test.{ts,tsx}"] } });
