import { cleanup, render, screen } from "@testing-library/preact";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../src/app/App";
import { readLang } from "../src/i18n";

afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.unstubAllGlobals();
});

const answer = (body: unknown, status = 200) =>
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(body), { status })));

test("shows the running version and the way to the current dashboard", async () => {
  answer({ dashboard: { version: "2.19.59", commit: null } });
  render(<App lang="en" />);
  expect(await screen.findByText("2.19.59")).toBeTruthy();
  const link = screen.getByRole("link", { name: "Open the current dashboard" });
  expect(link.getAttribute("href")).toBe("/");
});

test("says so when the server fails, and keeps the link", async () => {
  answer({ error: "internal error" }, 500);
  render(<App lang="zh" />);
  expect(await screen.findByText(/沒有回應/)).toBeTruthy();
  expect(screen.getByRole("link", { name: "開啟現有的 dashboard" })).toBeTruthy();
});

test("uses the language chosen on the current page, English otherwise", () => {
  expect(readLang()).toBe("en");
  localStorage.setItem("dashboardLang", "zh");
  expect(readLang()).toBe("zh");
});
