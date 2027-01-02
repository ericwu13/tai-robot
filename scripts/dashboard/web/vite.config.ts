import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import type { Plugin } from "vite";
import { defineConfig } from "vitest/config";

// The build index.html already pins for its CDN fallback.
const CHARTS_SHA384 = "JZigAjwiaZtkUbA44CWkPaT3iBb/mU5pO6QOANp+OqHd4q+1+7MG1kzp2OOP9ZfP";

/** Copies lightweight-charts from node_modules byte for byte, for both pages. */
function vendorCharts(): Plugin {
  return {
    name: "vendor-charts",
    apply: "build",
    generateBundle() {
      const file = "node_modules/lightweight-charts/dist/lightweight-charts.standalone.production.js";
      const source = readFileSync(new URL(file, import.meta.url));
      if (createHash("sha384").update(source).digest("base64") !== CHARTS_SHA384) {
        this.error("lightweight-charts is not the pinned 4.1.3 build");
      }
      this.emitFile({ type: "asset", fileName: "vendor/lightweight-charts-4.1.3.js", source });
    },
  };
}

export default defineConfig(({ command }) => ({
  // Vite serves the source at / in development; the server owns /static/app/.
  base: command === "build" ? "/static/app/" : "/",
  plugins: [vendorCharts()],
  build: { outDir: "../static/app", emptyOutDir: true, target: "es2022" },
  server: {
    // The mock server (e2e/mock_server.py), never the live dashboard on 8765.
    proxy: Object.fromEntries(
      ["/api", "/pnl-history", "/position-log", "/static/lwc.js", "/legacy"].map((path) => [
        path,
        "http://127.0.0.1:8799",
      ]),
    ),
  },
  test: {
    environment: "happy-dom",
    include: ["tests/**/*.test.tsx"],
    setupFiles: ["tests/setup.ts"],
  },
}));
