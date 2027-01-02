import { act, fireEvent, render, screen, within } from "@testing-library/preact";
import { beforeEach, describe, expect, test, vi } from "vitest";
import { App } from "../src/app/App";
import { Money, RollingMoney } from "../src/components/Money";
import { book, bot, fleet, held, point, real, type Replies, serve, sum, trip } from "./fixtures";

const tick = (ms: number) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
async function open(replies: Partial<Replies>) {
  const server = serve(replies);
  render(<App />);
  await tick(0);
  await tick(0);
  return server;
}
const figure = () => document.querySelector(".figure")!.textContent;
const notes = () => document.querySelector(".lead-figure .notes")!.textContent;
const bots = () => within(document.querySelector<HTMLElement>(".bots")!);
const row = (name: string) => bots().getByRole("link", { name }).closest("tr")!;
const cells = (tr: Element) => [...tr.children].map((c) => c.textContent);

beforeEach(() => {
  vi.useFakeTimers({ now: new Date("2026-12-29T22:00:00") });
});

describe("the lead figure", () => {
  test("the account's own net for this session, with what qualifies it", async () => {
    await open({
      fleet: fleet([bot({ trading_mode: "auto", pnl_session: 9999 })]),
      book: book({
        session: sum({ net_pnl: 302, gross_pnl: 350, trades: 1, wins: 1, estimated: 1, missing: 2 }),
        open_episode: {},
        broker_period: { value: -700, raw: -900, removed: -200, diff: -1002, open: false, agrees: false },
      }),
    });
    expect(screen.getByRole("heading", { name: "12/29 night: real net P&L" })).toBeTruthy();
    expect(figure()).toBe("+302");
    expect(notes()).toBe(
      "Broker -700 -1,002 off the figure above" +
        "Position still open, part not counted2 trips unpriced, left out1 trip estimated",
    );
  });

  test("no figure at all until the book has answered", async () => {
    serve({ fleet: fleet([bot({ trading_mode: "auto", real: real() })]), book: book() });
    const answer = globalThis.fetch;
    let release = () => {};
    const held = new Promise<void>((go) => {
      release = go;
    });
    vi.stubGlobal("fetch", async (url: string) => {
      if (url.startsWith("/api/portfolio")) await held;
      return answer(url);
    });
    render(<App />);
    await tick(100);
    expect(document.querySelector(".figure")).toBeNull();
    release();
    await tick(0);
    expect(figure()).toBe("0");
  });

  test("closed trades that all lack a price are unknown, not zero", async () => {
    await open({ book: book({ session: sum({ missing: 1 }) }) });
    expect(figure()).toBe("—");
  });

  test("a day session also says the trading day's total, so it agrees with the chart", async () => {
    await open({
      fleet: fleet([bot({ trading_day_start: "2026-12-28" })], { shown: { date: "2026-12-29", slot: "DAY" } }),
      book: book({ session: sum({ net_pnl: 100, trades: 1 }), today: sum({ net_pnl: 350, trades: 2 }) }),
    });
    expect(notes()).toBe("With 12/28 night: +350");
  });

  test("without an account book, the bots' recorded fills", async () => {
    await open({
      fleet: fleet([
        bot({ trading_mode: "auto", real: real({ trades_session: 2, trades_session_real: 1, pnl_session_real: 80 }) }),
      ]),
    });
    expect(figure()).toBe("+80");
    expect(notes()).toMatch(/1 more without an actual fill price, not counted/);
    expect(screen.queryByText("Account net")).toBeNull();
    expect(screen.getByText("In a position")).toBeTruthy();
  });

  test("paper when nothing is real, and then real cannot be chosen", async () => {
    await open({ fleet: fleet([bot({ pnl_session: 40 }), bot({ id: "b", bot_name: "b", pnl_session: 2 })]) });
    expect(figure()).toBe("+42");
    const choice = screen.getByRole<HTMLInputElement>("radio", { name: "Real" });
    expect([choice.disabled, choice.checked]).toEqual([true, false]);
    expect(choice.closest("label")!.title).toBe("No real fill with a confirmable price");
  });

  test("paper on request; a look at another view keeps it, a new visit does not", async () => {
    await open({ fleet: fleet([bot({ trading_mode: "auto", pnl_session: 7, real: real() })]), book: book() });
    fireEvent.click(screen.getByRole("radio", { name: "Paper" }));
    expect(figure()).toBe("+7");
    for (const hash of ["#news", "#"])
      await act(() => {
        location.hash = hash;
        window.dispatchEvent(new HashChangeEvent("hashchange"));
      });
    expect(figure()).toBe("+7");
    expect(Object.keys(localStorage)).not.toContain("paper");
  });
});

describe("the account strip", () => {
  const account = { status: "fresh", equity: 512340, available: 388120, updated_at: "2026-12-29T21:59:00" };

  test("equity turns stale on a page left open, even with no new reply", async () => {
    const { replies } = await open({ account });
    expect(screen.getByText("512,340")).toBeTruthy();
    expect(screen.queryByText(/Stale/)).toBeNull();
    replies.down = ["/api/account"];
    await tick(121_000);
    expect(screen.getByText("Stale 12-29 21:59")).toBeTruthy();
  });

  test("a balance with a part missing is unavailable, never zero", async () => {
    await open({ account: { ...account, available: undefined } });
    expect(screen.getByText("Unavailable")).toBeTruthy();
  });

  test("one real position without a price makes the sum unknown", async () => {
    await open({
      fleet: fleet([
        bot({ trading_mode: "auto", position: held() }),
        bot({ id: "b", bot_name: "b", trading_mode: "auto", position: held({ unrealized: null }) }),
      ]),
      book: book({ net_qty: 2, avg_entry: 45000 }),
    });
    expect(screen.getByText("Account net").parentElement!.textContent).toBe(
      "Account netLong 2Avg 45,000Unrealized —",
    );
  });

  test("the orders line speaks up only when something is not normal", async () => {
    const { replies } = await open({ book: book() });
    expect(screen.queryByText(/Automatic orders/)).toBeNull();
    replies.book = book({
      guard: { halted: false, paused: true, reason: "limit", fill_pending: true }, pending_target_net: -1,
    });
    await tick(5000);
    const line = screen.getByText(/^Automatic orders/, { selector: "p" });
    expect(line.textContent).toBe(
      "Automatic orders Daily loss limit hit · new entries paused Awaiting fill confirmation Order working: target Short 1",
    );
  });

  test("a failed book keeps its last figures and says so", async () => {
    const { replies } = await open({ book: book({ net_qty: 1 }) });
    replies.down = ["/api/portfolio"];
    await tick(5000);
    expect(screen.getByText("Long 1")).toBeTruthy();
    expect(screen.getByText(/Account book could not be read/)).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("the bots table", () => {
  const three = [
    bot({
      id: "r", bot_name: "r", trading_mode: "auto", pnl_session: 1, pnl_total: 2, win_rate: null,
      position: held({ real_entry_price: 45012, size: 2 }),
      real: real({ pnl_total: -3176, trades_session: 1, trades_session_real: 1, pnl_session_real: -578 }),
    }),
    bot({ id: "x", bot_name: "x", trading_mode: "auto", real: real({ trades: 0, missing: 2 }) }),
    bot({ id: "p", bot_name: "p", pnl_session: -390, pnl_total: 10060, state: "HUNG", heartbeat_age_s: 3700 }),
  ];

  test("real rows show real fills; only paper rows are added up", async () => {
    await open({ fleet: fleet(three), book: book() });
    expect(cells(row("r"))).toEqual(["r", "Long 2 lots @ 45,012", "+100", "-578", "-3,176", "—"]);
    expect(cells(row("x"))).toEqual(["x", "Flat", "", "—", "No trusted price", "50%"]);
    expect(cells(row("p"))).toEqual(["pHung1h ago", "Flat", "", "-390", "+10,060", "50%"]);
    const [realSection, paperSection] = [...document.querySelectorAll(".bots .section")].map(cells);
    expect(realSection).toEqual(["Real, 2 bots", "+100", "", "", ""]);
    expect(paperSection).toEqual(["Paper, 1 bot", "", "-390", "+10,060", ""]);
  });

  test("on paper every row is simulated, and both sections add up", async () => {
    await open({ fleet: fleet(three), book: book() });
    fireEvent.click(screen.getByRole("radio", { name: "Paper" }));
    expect(cells(row("r")).slice(3, 5)).toEqual(["+1", "+2"]);
    expect(cells(document.querySelector(".bots .section")!)).toEqual(["Real, 2 bots", "+100", "+1", "+2", ""]);
  });

  test("a row opens its bot, and the name is a link of its own", async () => {
    await open({ fleet: fleet(three) });
    const go = vi.spyOn(location, "assign").mockImplementation(() => {});
    fireEvent.click(within(row("p")).getByText("Flat"));
    expect(go).toHaveBeenCalledExactlyOnceWith("#bot=p");
    fireEvent.click(bots().getByRole("link", { name: "p" }));
    expect(go).toHaveBeenCalledTimes(1);
  });

  test("the filters are kept, and the chart follows them", async () => {
    const { calls } = await open({ fleet: fleet(three) });
    fireEvent.click(screen.getByRole("checkbox", { name: "Real only" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Include retired" }));
    await tick(0);
    expect(screen.getByText("(1 paper hidden)")).toBeTruthy();
    expect(bots().queryByRole("link", { name: "p" })).toBeNull();
    expect(calls.filter((url) => url.startsWith("/pnl")).at(-1)).toBe("/pnl-history/fleet?retired=1&real=1");
    expect([localStorage.getItem("fleetRealOnly"), localStorage.getItem("showRetired")]).toEqual(["1", "1"]);
  });
});

describe("the chart", () => {
  const points = [point("2026-11-02", { sim_pnl: -9, sim_cumulative: -9 }), point("2026-12-29", { sim_pnl: 50, sim_cumulative: 41 })];

  test("sums the days on screen; the market is fetched only when asked for", async () => {
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(900);
    const { calls } = await open({ points });
    const summary = () => document.querySelector(".window")!.textContent;
    expect(summary()).toBe("Last 30 days+50Total is at its peak");
    fireEvent.click(screen.getByRole("radio", { name: "All" }));
    expect(summary()).toBe("All+41Total is at its peak");
    expect(localStorage.getItem("fleetPnlRange")).toBe("all");
    expect(document.querySelectorAll(".pnl-chart path.up, .pnl-chart path.down")).toHaveLength(2);
    expect(calls.some((url) => url.startsWith("/api/pnl-market"))).toBe(false);
    fireEvent.click(screen.getByRole("checkbox", { name: "Overlay TX futures" }));
    await tick(0);
    expect(calls.at(-1)).toBe("/api/pnl-market?since=2026-11-01");
    expect(summary()).toBe("All+41Total is at its peak");
  });

  test("the keyboard reads one day after another", async () => {
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(900);
    await open({ points: Array.from({ length: 20 }, (_, i) => point(`2026-12-${10 + i}`, { sim_pnl: i })) });
    const chart = screen.getByRole("slider", { name: "P&L per day and its running total" });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    expect(chart.getAttribute("aria-valuetext")).toBe("12/27 night + 12/28 day +18, Total 0");
  });

  test("a day says what it leaves out and what it estimates", async () => {
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(900);
    const day = { acct_pnl: 0, acct_cumulative: 5, acct_trips: 0, acct_missing: 1, acct_estimated: 2 };
    await open({ book: book(), points: [point("2026-12-28", day)] });
    const head = document.querySelector(".chart-head")!;
    expect(head.textContent).toBe("Net P&L per day");
    fireEvent.keyDown(screen.getByRole("slider"), { key: "End" });
    expect(head.textContent).toBe(
      "Net P&L per day12/27 night + 12/28 day—1 trip unpriced, left out2 trips estimated",
    );
  });

  test("says why it is empty", async () => {
    await open({});
    expect(screen.getByText("No closed trades yet")).toBeTruthy();
  });

  test("a failed history does not take the page with it", async () => {
    await open({ down: ["/pnl-history"] });
    expect(screen.getByText(/could not be read. Trying again/)).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("the book", () => {
  const full = book({
    sleeve_trips: [trip(), trip({ entry_price: null, missing: true, gross_pnl: null, net_pnl: null, unattributed: true })],
    days: [{ ...sum({ net_pnl: 302, trades: 1 }), trading_day: "2026-12-30", night: "2026-12-29" }],
    orders: [
      {
        seq: "1", time: "2026-12-29T18:01:00", side: "BUY", qty: 2, filled: 1, net_from: 0, net_to: 1,
        effect: "open", reason: "", price: 44709, price_source: "deal", estimated: true, today: true,
        legs: [{ bot_id: "r", sleeve: "s", strategy: "Band", action: "exit", side: "SHORT", real_price: 44709, open: false, hedge: true }],
      },
      {
        seq: "0", time: "2026-12-28T11:00:00", side: "SELL", qty: 1, filled: 1, net_from: 1, net_to: 0,
        effect: "close", reason: "r", price: null, price_source: "", estimated: false, today: false, legs: [],
      },
    ],
  });
  const ledger = () => document.querySelector<HTMLDetailsElement>("details.ledger")!;
  async function openBook() {
    localStorage.setItem("bookOpen", "1");
    return open({ book: full });
  }

  test("closed until opened, and then remembered", async () => {
    await open({ book: full });
    expect(ledger().querySelector("table")).toBeNull();
    await act(() => {
      ledger().open = true;
      ledger().dispatchEvent(new Event("toggle"));
    });
    expect(ledger().querySelector("table")).toBeTruthy();
    expect(localStorage.getItem("bookOpen")).toBe("1");
  });

  test("a trip that cannot be priced is never a zero", async () => {
    await openBook();
    const rows = [...ledger().querySelectorAll(".trips tbody tr")].map(cells);
    expect(rows[0]).toEqual(["Selected range 1 trade 1 won, 0 lost", "+100", "+52", "1 trip unpriced, left out"]);
    expect(rows[1]).toEqual(["12-29 16:31", "45,000", "12-29 18:01", "45,010", "Long", "1", "+100", "+52", "Win", "S"]);
    expect(rows[2]!.slice(6, 9)).toEqual(["Unattributed", "Unattributed", "Unattributed"]);
  });

  test("another range is asked of the server; the old rows wait dimmed", async () => {
    const { calls } = await openBook();
    const body = ledger().querySelector(".ledger-body")!;
    const range = screen.getByRole("combobox", { name: "Range" });
    expect([...range.children].map((o) => o.textContent)).toEqual(["12/29 night", "Last 7 days", "Last 30 days", "All"]);
    fireEvent.change(range, { target: { value: "30d" } });
    expect(body.getAttribute("aria-busy")).toBe("true");
    await tick(0);
    expect(calls.filter((url) => url.startsWith("/api/portfolio")).at(-1)).toBe("/api/portfolio?range=30d");
    expect(body.getAttribute("aria-busy")).toBe("false");
  });

  test("orders: this trading day first, earlier ones on request", async () => {
    await openBook();
    const rows = () => [...ledger().querySelectorAll(".orders tbody tr")].map(cells);
    expect(rows()).toEqual([
      ["18:01:00", "Buy", "1/2", "Flat → Long 1 open", "44,709 est.", "Band exit Short @44,709Netted", "—"],
    ]);
    fireEvent.click(screen.getByText("Show 1 earlier"));
    expect(rows()[1]).toEqual(["12-28 11:00", "Sell", "1", "Long 1 → Flat close", "—", "No sleeve", "r"]);
    expect(screen.getByText("Hide earlier")).toBeTruthy();
  });

  test("hidden without a book; two books are named as the problem", async () => {
    const { replies } = await open({});
    expect(document.querySelector(".ledger")).toBeNull();
    replies.book = { available: false, status: "ambiguous" };
    await tick(5000);
    expect(document.querySelector(".ledger")!.textContent).toMatch(/More than one portfolio_state.json/);
  });
});

describe("motion", () => {
  const animate = vi.fn();
  beforeEach(() => {
    animate.mockClear();
    Element.prototype.animate = animate;
  });
  const reduced = (matches: boolean) => vi.stubGlobal("matchMedia", () => ({ matches }));

  test("a live figure flashes once when it changes, for at most 200 ms", () => {
    reduced(false);
    const { rerender } = render(<Money value={100} live />);
    rerender(<Money value={100} live />);
    expect(animate).not.toHaveBeenCalled();
    rerender(<Money value={120} live />);
    expect(animate).toHaveBeenCalledOnce();
    expect(animate.mock.calls[0]![1].duration).toBeLessThanOrEqual(200);
  });

  test("only the digits that changed roll", () => {
    reduced(false);
    const { rerender } = render(<RollingMoney value={1302} />);
    rerender(<RollingMoney value={1352} />);
    expect(animate.mock.contexts.map((digit) => (digit as Element).textContent)).toEqual(["5"]);
  });

  test("nothing moves for people who asked for less motion", () => {
    reduced(true);
    const { rerender } = render(<RollingMoney value={1} />);
    rerender(<RollingMoney value={2} />);
    expect(animate).not.toHaveBeenCalled();
  });
});

test("the app never calls the control API", async () => {
  const { calls } = await open({ fleet: fleet([bot({ trading_mode: "auto" })]), book: book() });
  await tick(60_000);
  expect(new Set(calls.map((url) => url.split("?")[0]))).toEqual(
    new Set(["/api/fleet", "/api/portfolio", "/api/account", "/pnl-history/fleet"]),
  );
});
