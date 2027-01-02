import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "e2e",
  outputDir: "test-results",
  reporter: "list",
  use: { baseURL: "http://127.0.0.1:8799", channel: "chrome" },
  projects: [
    { name: "desktop", use: { viewport: { width: 1440, height: 900 } } },
    { name: "phone", use: { viewport: { width: 390, height: 844 }, hasTouch: true } },
  ],
  webServer: {
    command: "python e2e/mock_server.py",
    url: "http://127.0.0.1:8799/api/fleet",
    reuseExistingServer: false,
  },
});
