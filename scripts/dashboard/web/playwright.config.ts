import { defineConfig } from "@playwright/test";

const sizes = { desktop: { width: 1440, height: 900 }, phone: { width: 390, height: 844 } };

export default defineConfig({
  testDir: "e2e",
  outputDir: "test-results",
  reporter: "list",
  use: { baseURL: "http://127.0.0.1:8799", channel: "chrome" },
  projects: Object.entries(sizes).flatMap(([size, viewport]) =>
    (["dark", "light"] as const).map((colorScheme) => ({
      name: `${size}-${colorScheme}`,
      use: { viewport, colorScheme },
    })),
  ),
  webServer: {
    command: "python e2e/mock_server.py",
    url: "http://127.0.0.1:8799/api/fleet",
    reuseExistingServer: false,
  },
});
