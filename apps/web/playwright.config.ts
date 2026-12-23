import { defineConfig, devices } from "@playwright/test";

const localUrl = "http://127.0.0.1:3110";

export default defineConfig({
  testDir: "./e2e",
  fullyParallel: true,
  workers: 2,
  reporter: "list",
  use: { trace: "retain-on-failure", ...devices["Desktop Chrome"] },
  projects: [
    {
      name: "screens",
      testDir: "./e2e/screens",
      use: { ...devices["Desktop Chrome"], baseURL: localUrl },
    },
  ],
  webServer: {
    command: "npm run dev -- --hostname 127.0.0.1 --port 3110",
    url: localUrl,
    reuseExistingServer: false,
    timeout: 120_000,
  },
  outputDir: "./test-results",
});
