import { defineConfig, devices } from "@playwright/test";

const baseURL = process.env.LEDGERFLOW_WEB_URL ?? "http://127.0.0.1:3100";

export default defineConfig({
  testDir: "./e2e/live",
  testMatch: /.*\.live\.spec\.ts/,
  fullyParallel: false,
  workers: 1,
  reporter: "list",
  use: {
    ...devices["Desktop Chrome"],
    baseURL,
    trace: "off",
    video: "off",
    screenshot: "off",
  },
  outputDir: "./test-results/live",
});
