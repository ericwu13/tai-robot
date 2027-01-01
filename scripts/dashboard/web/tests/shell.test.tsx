import { act, fireEvent, render, renderHook, screen } from "@testing-library/preact";
import { describe, expect, test, vi } from "vitest";
import { App } from "../src/app/App";
import { usePoll } from "../src/app/usePoll";

const fleet = {
  host: "TRADER", now: "2026-12-29 22:00:00", bots: [],
  market: { session: "NIGHT", closes_at: "05:00", next_open: "", degraded: false },
  dashboard: { version: "2.19.59", commit: "", started_at: "" },
};
let online = true;
function serve(book: unknown = { available: false }) {
  online = true;
  const calls: string[] = [];
  vi.stubGlobal("fetch", async (url: string) => {
    calls.push(url);
    if (!online) throw new TypeError("offline");
    return new Response(JSON.stringify(url.startsWith("/api/fleet") ? fleet : book));
  });
  return calls;
}
function hide(hidden: boolean) {
  vi.spyOn(document, "hidden", "get").mockReturnValue(hidden);
  document.dispatchEvent(new Event("visibilitychange"));
}
const tick = (ms: number) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });

describe("usePoll", () => {
  test("stops while the tab is hidden and refreshes once on return", async () => {
    vi.useFakeTimers();
    const load = vi.fn(async () => "x");
    renderHook(() => usePoll(load, 5000));
    await tick(10_000);
    expect(load).toHaveBeenCalledTimes(3);
    hide(true);
    await tick(600_000);
    expect(load).toHaveBeenCalledTimes(3);
    hide(false);
    await tick(0);
    expect(load).toHaveBeenCalledTimes(4);
    await tick(5000);
    expect(load).toHaveBeenCalledTimes(5);
  });

  test("a slow reply is never overtaken, and one that hangs is given up", async () => {
    vi.useFakeTimers();
    const signals: AbortSignal[] = [];
    const load = vi.fn((signal: AbortSignal) => {
      signals.push(signal);
      return new Promise<string>((_, no) => signal.addEventListener("abort", () => no(signal.reason)));
    });
    const { result } = renderHook(() => usePoll(load, 5000));
    await tick(14_000);
    expect(load).toHaveBeenCalledTimes(1);
    await tick(1_000);
    expect(signals[0]!.aborted).toBe(true);
    expect(result.current.failed).toBe(true);
    await tick(5_000);
    expect(load).toHaveBeenCalledTimes(2);
  });

  test("a failure keeps the last data; leaving does not count as one", async () => {
    vi.useFakeTimers();
    let ok = true;
    const load = async () => {
      if (!ok) throw new Error("down");
      return "figures";
    };
    const { result } = renderHook(() => usePoll(load, 5000));
    await tick(0);
    ok = false;
    await tick(5000);
    expect(result.current).toMatchObject({ data: "figures", failed: true });
    ok = true;
    await tick(5000);
    hide(true);
    expect(result.current.failed).toBe(false);
  });
});

describe("App", () => {
  test("shows the session, the host and four views, and follows the hash", async () => {
    serve();
    render(<App />);
    expect(await screen.findByText("Night session · closes 05:00")).toBeTruthy();
    expect(screen.getByText("TRADER")).toBeTruthy();
    const links = screen.getAllByRole("link").filter((a) => a.closest("nav"));
    expect(links.map((a) => a.getAttribute("href"))).toEqual(["#", "#news", "#workflows", "#loops"]);

    await act(() => {
      location.hash = "#news";
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    });
    expect(screen.getByRole("link", { current: "page" }).textContent).toBe("News signals");
    expect(screen.getByRole("link", { name: "See News signals on the current dashboard" }).getAttribute("href")).toBe(
      "/legacy#news",
    );
    expect(document.title).toBe("News signals | Bot monitor");
  });

  test("a bot link keeps its bot", async () => {
    serve();
    location.hash = "#bot=TMF00_%E6%B8%AC";
    render(<App />);
    expect(screen.getByRole("link", { name: "See TMF00_測 on the current dashboard" }).getAttribute("href")).toBe(
      "/legacy#bot=TMF00_%E6%B8%AC",
    );
    expect(screen.getByRole("link", { current: "page" }).textContent).toBe("Bots");
  });

  test("English and dark until chosen otherwise; choices are kept", async () => {
    serve();
    const first = render(<App />);
    const root = document.documentElement;
    expect([root.lang, root.dataset.theme]).toEqual(["en", "dark"]);
    fireEvent.click(screen.getByRole("radio", { name: "中文" }));
    fireEvent.click(screen.getByRole("radio", { name: "淺色" }));
    expect([root.lang, root.dataset.theme]).toEqual(["zh-Hant-TW", "light"]);
    expect(localStorage.getItem("dashboardLang")).toBe("zh");
    first.unmount();
    render(<App />);
    expect(await screen.findByText("夜盤交易中・05:00 收盤")).toBeTruthy();
    expect(root.dataset.theme).toBe("light");
  });

  test("still switches when the browser refuses storage", () => {
    serve();
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("private mode");
    });
    render(<App />);
    fireEvent.click(screen.getByRole("radio", { name: "中文" }));
    expect(document.documentElement.lang).toBe("zh-Hant-TW");
  });

  test("warns while the server is unreachable, and says when it is back", async () => {
    vi.useFakeTimers();
    serve();
    render(<App />);
    await tick(0);
    expect(screen.queryByRole("alert")).toBeNull();
    online = false;
    await tick(5000);
    expect(screen.getByRole("alert").textContent).toMatch(/may be stale/);
    await tick(30_000);
    expect(screen.getByText("Updated 22:00:00 (35s ago)")).toBeTruthy();
    online = true;
    await tick(5000);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("status").textContent).toBe("Connected again");
    await tick(6000);
    expect(screen.getByRole("status").textContent).toBe("");
  });

  test("flags a portfolio that runs another version", async () => {
    serve({ available: true, app_version: "2.19.58" });
    render(<App />);
    expect(await screen.findByText("Versions differ")).toBeTruthy();
    expect(screen.getByText(/Portfolio v2\.19\.58/)).toBeTruthy();
  });
});
