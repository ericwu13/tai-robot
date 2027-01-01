import { act, render, screen, within } from "@testing-library/preact";
import { describe, expect, test, vi } from "vitest";
import { App } from "../src/app/App";
import { workflowsTexts } from "../src/i18n/workflows";
import { nextDue } from "../src/views/workflows/rules";
import { type Replies, serve, workflow, workflows } from "./fixtures";
import { legacyFunction, legacyWords } from "./legacy";

async function open(over: Partial<Replies> = {}) {
  const server = serve(over);
  location.hash = "#workflows";
  render(<App />);
  await screen.findByText(/This machine|could not be read|settings not found/);
  return server;
}
const pass = (ms: number) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
const row = (name: string) => within(screen.getByRole("row", { name: new RegExp(name) }));

describe("when a run is due", () => {
  test.each(["zh", "en"] as const)("is said as on the current page, %s", (lang) => {
    const now = "2026-10-23T22:00:00+08:00";
    vi.useFakeTimers({ now: Date.parse(now) });
    const words = legacyWords(lang);
    vi.stubGlobal("t", (key: string, p: Record<string, unknown> = {}) =>
      words[key]!.replace(/\{(\w+)\}/g, (_, name) => String(p[name])),
    );
    const theirs = legacyFunction("fmtUntil");
    const minutes = [-500, -1, 0, 0.4, 0.6, 1, 59, 60, 61, 119, 120, 1439, 1440, 3000];
    for (const at of [null, "", "soon", ...minutes.map((m) => new Date(Date.parse(now) + m * 60_000).toISOString())])
      expect(nextDue(workflowsTexts[lang], at, now)).toBe(theirs(at));
  });
});

describe("the workflows", () => {
  test("say when each ran, when it runs next and how it went", async () => {
    await open({
      workflows: workflows({
        rows: [
          workflow(),
          workflow({
            id: "W4", name: "Positioning", status: "bad", status_label: "Failed", source: "state", host: "",
            error: "HTTP 503", warning: "1 of 2 missing", result: "no-data", next_due: null,
          }),
          workflow({ id: "W2", name: "Quotes", runs_24h: 1204, fails_24h: 3, status: "stale", status_label: "Stale" }),
          workflow({
            id: "W5", name: "Manual", status: "off", status_label: "Not deployed", source: "none",
            last_run: null, age_s: null, result: "", note: "Not on this machine",
          }),
        ],
      }),
    });
    expect(row("W3").getByText("10m ago").textContent).toBe("10m ago10-23 21:50");
    expect(row("W3").getByText("22:30 (in 30 min)")).toBeTruthy();
    expect(row("W3").getByText("OK").dataset.tone).toBe("ok");
    expect(row("W4").getByText("Failed").dataset.tone).toBe("bad");
    for (const words of ["HTTP 503", "1 of 2 missing", "no-data"]) expect(row("W4").getByText(words)).toBeTruthy();
    // No log of its runs: not a count of none.
    expect(row("W4").getByTitle("The older bridge does not record each run").textContent).toBe("—");
    expect(row("W2").getByText("Stale").dataset.tone).toBe("warn");
    expect(row("W2").getByText("1,204").textContent).toBe("1,204 (failed 3)");
    expect(row("W5").getByText("Not deployed").dataset.tone).toBe("off");
    expect(row("W5").getByText("Not on this machine")).toBeTruthy();
  });

  test("say which machine the figures come from", async () => {
    const { replies } = await open();
    expect(screen.getByText("Data host = this machine").className).toBe("");
    vi.useFakeTimers();
    for (const [over, words] of [
      [{ data_hosts: ["STEVEN", "B"], foreign_host: true }, "Data host: STEVEN, B (not this machine)"],
      [{ data_hosts: [] }, "Data host: not recorded"],
    ] as const) {
      replies.workflows = workflows(over as object);
      document.dispatchEvent(new Event("visibilitychange"));
      await pass(0);
      expect(screen.getByText(words)).toBeTruthy();
    }
    expect(screen.queryByRole("alert")).toBeNull();
    replies.workflows = workflows({ all_stale: true });
    document.dispatchEvent(new Event("visibilitychange"));
    await pass(0);
    expect(screen.getByRole("alert").textContent).toMatch(/^Every bridge feed is stale/);
  });

  test("say so when there are no settings", async () => {
    await open({ workflows: { available: false } });
    expect(screen.queryByRole("table")).toBeNull();
  });

  test("say so when they cannot be read, and keep the last reply", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { replies } = await open({ down: ["/api/workflows"] });
    expect(screen.getByText(/could not be read/)).toBeTruthy();
    replies.down = [];
    await pass(30_000);
    expect(screen.getByRole("table")).toBeTruthy();
    replies.down = ["/api/workflows"];
    await pass(30_000);
    expect(screen.getByText(/latest reply failed/)).toBeTruthy();
    expect(screen.getByRole("table")).toBeTruthy();
  });

  test("ask in the page's language", async () => {
    localStorage.setItem("dashboardLang", "zh");
    const { calls } = serve();
    location.hash = "#workflows";
    render(<App />);
    expect(await screen.findByText("資料主機＝本機")).toBeTruthy();
    expect(calls).toContain("/api/workflows?lang=zh");
  });
});
