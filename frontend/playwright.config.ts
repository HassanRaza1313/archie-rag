import { defineConfig } from "@playwright/test";

const port = Number(process.env.ARCHIE_E2E_PORT ?? 8770);

// Browser tests of whole user journeys against a real Archie whose models are stand-ins (tests/demo_server.py).
export default defineConfig({
  testDir: "e2e",
  workers: 1, // one server, one story: later steps build on earlier ones
  timeout: 60_000,
  expect: { timeout: 15_000 },
  reporter: process.env.CI ? [["github"], ["list"]] : "list",
  use: {
    baseURL: `http://127.0.0.1:${port}`,
    channel: process.env.PLAYWRIGHT_CHANNEL, // e.g. msedge, to use an installed browser
    actionTimeout: 10_000,
    trace: "retain-on-failure",
  },
  webServer: {
    command: `uv run --frozen python -m tests.demo_server ${port}`,
    cwd: "../backend",
    url: `http://127.0.0.1:${port}/api/system/health`,
    timeout: 120_000,
  },
});
