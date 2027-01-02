import { readFileSync } from "node:fs";
import { act, fireEvent, render, screen, within } from "@testing-library/preact";
import { beforeEach, describe, expect, test, vi } from "vitest";
import type { Candle } from "../src/api";
import { App } from "../src/app/App";
import { aggregate, INTERVALS, join, lastAt, NONE } from "../src/views/detail/bars";
import {
  at, bars, bot, candle, detail, fleet, held, point, real, regime, type Replies, serve, trade,
} from "./fixtures";

const tick = (ms: number) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
/** Long enough for replies, and for what they make the page load next. */
const settle = async () => {
  for (let i = 0; i < 6; i++) await tick(40);
};

/** Records what is asked of lightweight-charts. */
function fakeCharts() {
  const calls: [string, ...unknown[]][] = [];
  const log = (name: string, reply?: unknown) => (...args: unknown[]) => {
    calls.push([name, ...args]);
    return reply;
  };
  const state = {
    view: { from: 100, to: 160 } as { from: number; to: number } | null,
    onRange: (_: { from: number; to: number }) => {},
    onCross: (_: { time?: number }) => {},
  };
  const scale = {
    getVisibleLogicalRange: () => state.view,
    setVisibleLogicalRange: log("view"),
    subscribeVisibleLogicalRangeChange: (f: typeof state.onRange) => (state.onRange = f),
    fitContent: log("fit"),
  };
  const series = (kind: string) => () => {
    let last = 0;
    const draw = (name: string) => {
      const note = log(`${kind}.${name}`);
      return (drawn: { time: number } | { time: number }[]) => {
        const end = Array.isArray(drawn) ? (drawn.at(-1)?.time ?? 0) : drawn.time;
        // As the library does.
        if (!Array.isArray(drawn) && end < last) throw new Error("Cannot update oldest data");
        last = end;
        note(drawn);
      };
    };
    return {
      applyOptions: () => {},
      priceScale: () => ({ applyOptions: () => {} }),
      setData: draw("setData"),
      update: draw("update"),
      setMarkers: log("markers"),
      createPriceLine: log("line", "line"),
      removePriceLine: log("unline"),
    };
  };
  window.LightweightCharts = {
    createChart: () => ({
      addCandlestickSeries: series("candles"),
      addHistogramSeries: series("band"),
      addLineSeries: series("curve"),
      priceScale: () => ({ applyOptions: () => {} }),
      timeScale: () => scale,
      subscribeCrosshairMove: (f: typeof state.onCross) => (state.onCross = f),
      applyOptions: () => {},
      remove: log("remove"),
    }),
  } as never;
  const of = (name: string) => calls.filter(([n]) => n === name).map(([, arg]) => arg);
  return { calls, of, state };
}

let charts: ReturnType<typeof fakeCharts>;
beforeEach(() => {
  vi.useFakeTimers({ now: new Date("2026-12-29T22:00:00+08:00") });
  charts = fakeCharts();
});

async function open(replies: Partial<Replies>, id = "TMF00_a") {
  location.hash = `#bot=${id}`;
  const shown = replies.detail?.bot;
  const server = serve({ fleet: fleet(shown ? [shown] : []), ...replies });
  const view = render(<App />);
  await vi.dynamicImportSettled();
  await settle();
  return { ...server, ...view };
}
const texts = (selector: string) =>
  [...document.querySelectorAll(selector)].map((e) => e.textContent);
const tab = (name: string) => fireEvent.click(screen.getByRole("radio", { name }));

describe("candles out of one-minute bars", () => {
  const minutes = (from: string, n: number) =>
    Array.from({ length: n }, (_, i): Candle => {
      const open = 45000 + ((i * 37) % 23);
      const close = open + ((i * 11) % 17) - 8;
      const time = at(from) + i * 60;
      return { time, open, high: open + 9, low: open - 9 - (i % 4), close };
    });

  test("are the current page's, which are the bots' own", () => {
    const page = readFileSync("../static/index.html", "utf8").replaceAll("\r", "");
    const code = /\n  (aggregate\(bars, iv\) \{[\s\S]*?\n  \}),\n/.exec(page)![1];
    const current = new Function(`return function ${code}`)();
    // A day's end, a night over midnight to its close, the next open, and
    // minutes outside both sessions.
    const all = [
      ...minutes("2026-10-22 12:31", 74), ...minutes("2026-10-22 13:45", 1),
      ...minutes("2026-10-22 14:30", 2), ...minutes("2026-10-22 15:00", 71),
      ...minutes("2026-10-22 23:17", 80), ...minutes("2026-10-23 04:02", 58),
      ...minutes("2026-10-23 06:10", 1), ...minutes("2026-10-23 08:45", 67),
    ];
    for (const interval of INTERVALS)
      expect(aggregate(all, interval), `${interval}`).toEqual(current(all, interval));
  });

  test("replies join up: later ones win, order is by time", () => {
    const first = join(NONE, bars({
      bars: [candle("2026-12-29 09:00"), candle("2026-12-29 09:01")], oldest_day: "20261229", has_more: true,
      markers: [{ time: 1, kind: "entry", long: true, price: 5, pnl: null }],
    }));
    const second = join(first, bars({
      bars: [candle("2026-12-29 09:01", 45007), candle("2026-12-29 09:02")], oldest_day: "20261229",
      newest_day: "20261230",
      markers: [{ time: 1, kind: "entry", long: true, price: 5, pnl: null }, { time: 1, kind: "exit", long: true, price: 5, pnl: 0 }],
    }));
    expect(second.bars.map((b) => b.close)).toEqual([45000, 45007, 45000]);
    expect(second.markers).toHaveLength(2);
    // Older days are still to be had: only a reply about older days says not.
    expect(second).toMatchObject({ oldest: "20261229", newest: "20261230", more: true });
    const third = join(second, bars({ bars: [candle("2026-12-28 09:00")], oldest_day: "20261228", newest_day: "20261228" }), true);
    expect(third).toMatchObject({ oldest: "20261228", newest: "20261230", more: false });
    expect(third.bars[0]!.time).toBe(at("2026-12-28 09:00"));
    expect(join(third, bars({ oldest_day: "", newest_day: "" }), true)).toMatchObject({ oldest: "20261228", newest: "20261230" });
  });

  test("finds the last one at or before a time", () => {
    const items = [{ time: 10 }, { time: 20 }, { time: 30 }];
    expect([5, 10, 19, 20, 99].map((time) => lastAt(items, time))).toEqual([-1, 0, 0, 1, 2]);
  });
});

describe("the candle chart", () => {
  const day = (date: string, n: number) =>
    Array.from({ length: n }, (_, i) => ({ ...candle(`${date} 09:00`), time: at(`${date} 09:00`) + i * 60 }));

  test("opens on the bot's own candle length, or one minute when it is not offered", async () => {
    const { unmount } = await open({ detail: detail(), bars: bars({ bars: day("2026-12-29", 30) }) });
    expect(screen.getByRole<HTMLInputElement>("radio", { name: "15m" }).checked).toBe(true);
    unmount();
    await open({ detail: detail({ bot: bot({ interval_s: 14400 }) }), bars: bars({ bars: day("2026-12-29", 30) }) });
    expect(screen.getByRole<HTMLInputElement>("radio", { name: "1m" }).checked).toBe(true);
  });

  test("asks only for what is new, and draws only that", async () => {
    const { calls, replies } = await open({
      detail: detail({ bot: bot({ interval_s: 60 }) }),
      bars: bars({ bars: day("2026-12-29", 400) }),
    });
    expect(charts.of("candles.setData")).toHaveLength(1);
    expect(charts.of("view")).toEqual([{ from: 99, to: 402 }]);
    replies.bars = bars({ bars: day("2026-12-29", 401) });
    await tick(10_000);
    await settle();
    expect(calls.filter((url) => url.startsWith("/api/bars"))).toEqual([
      "/api/bars?id=TMF00_a", "/api/bars?id=TMF00_a&days=10&after=20261229",
    ]);
    expect(charts.of("candles.setData")).toHaveLength(1);
    expect(charts.of("candles.update")).toHaveLength(1);
    expect(charts.of("view")).toHaveLength(1);
  });

  test("older days come in front without moving what is in view", async () => {
    const asked: (string | null)[] = [];
    await open({
      detail: detail({ bot: bot({ interval_s: 60 }) }),
      bars: (query) => {
        const before = query.get("before");
        asked.push(before);
        return before
          ? bars({ bars: day("2026-12-28", 250), oldest_day: "20261228", newest_day: "20261228" })
          : bars({ bars: day("2026-12-29", 200), has_more: true });
      },
    });
    act(() => charts.state.onRange({ from: 80, to: 140 }));
    await settle();
    expect(asked).toEqual([null]);
    act(() => {
      charts.state.onRange({ from: 39, to: 99 });
      charts.state.onRange({ from: 30, to: 90 });
    });
    await settle();
    expect(asked).toEqual([null, "20261229"]);
    expect(charts.of("view").at(-1)).toEqual({ from: 350, to: 410 });
    // There is nothing older.
    act(() => charts.state.onRange({ from: 0, to: 60 }));
    await settle();
    expect(asked).toHaveLength(2);
  });

  test("another interval is drawn afresh, however few candles there are", async () => {
    await open({
      detail: detail({ bot: bot({ interval_s: 60 }) }),
      bars: bars({ bars: [candle("2026-12-29 09:00"), candle("2026-12-29 09:07")] }),
    });
    tab("5m");
    await settle();
    const drawn = charts.of("candles.setData").at(-1) as Candle[];
    expect(drawn.map((c) => c.time)).toEqual([at("2026-12-29 09:00"), at("2026-12-29 09:05")]);
    expect(charts.of("view")).toHaveLength(2);
  });

  test("starts over after sleeping longer than one reply holds", async () => {
    const { replies, calls } = await open({
      detail: detail({ bot: bot({ interval_s: 60 }) }), bars: bars({ bars: day("2026-12-10", 50), newest_day: "20261210" }),
    });
    replies.bars = (query) => bars({ bars: day("2026-12-29", 20), complete: !query.get("after") });
    await tick(10_000);
    await settle();
    expect(calls.filter((url) => url.startsWith("/api/bars")).at(-1)).toBe("/api/bars?id=TMF00_a");
    expect(charts.of("candles.setData").at(-1)).toHaveLength(20);
    expect(charts.of("view").at(-1)).toEqual({ from: 0, to: 22 });
  });

  test("marks trades on a candle, and the open position's entry as a line", async () => {
    await open({
      detail: detail({ bot: bot({ position: held({ entry_price: 44990, real_entry_price: 44993 }) }) }),
      bars: bars({
        bars: day("2026-12-29", 40),
        markers: [
          { time: at("2026-12-29 09:07"), kind: "entry", long: false, price: 45000, pnl: null },
          { time: at("2026-12-29 09:31"), kind: "exit", long: false, price: 44950, pnl: 500 },
        ],
      }),
    });
    expect(charts.of("markers").at(-1)).toMatchObject([
      { time: at("2026-12-29 09:00"), position: "aboveBar", shape: "arrowDown", text: "Short 45,000" },
      { time: at("2026-12-29 09:30"), position: "belowBar", shape: "arrowUp", text: "Exit +500" },
    ]);
    expect(charts.of("line")).toContainEqual(expect.objectContaining({ price: 44993, title: "Long" }));
  });

  test("colours the regime in force at each candle and reads it out", async () => {
    await open({
      detail: detail({
        regime: regime({ band: [
          { time: at("2026-12-29 09:20"), regime: "range-bound" }, { time: at("2026-12-29 09:40"), regime: "trending-up" },
        ] }),
      }),
      bars: bars({ bars: day("2026-12-29", 60) }),
    });
    const strip = charts.of("band.setData").at(-1) as { time: number }[];
    expect(strip.map((b) => b.time)).toEqual([at("2026-12-29 09:30"), at("2026-12-29 09:45")]);
    expect(texts(".read")[0]).toContain("12-29 09:45");
    expect(texts(".read")[0]).toContain("Trending up");
    act(() => charts.state.onCross({ time: at("2026-12-29 09:30") }));
    expect(texts(".read")[0]).toContain("Range");
  });

  test("is taken down with the page", async () => {
    const { unmount } = await open({
      detail: detail({ equity: [{ time: 1, value: 5 }] }), bars: bars({ bars: day("2026-12-29", 5) }),
    });
    unmount();
    await settle();
    expect(charts.of("remove")).toHaveLength(2);
  });

  test("says when there is nothing to draw, or no way to draw it", async () => {
    const { unmount } = await open({ detail: detail() });
    expect(texts(".candles .empty")).toEqual(["No candle data"]);
    unmount();
    await open({ detail: detail(), down: ["/api/bars"] });
    expect(texts(".candles .empty")[0]).toContain("could not be read");
  });
});

describe("the figures", () => {
  const cells = () => texts(".cells > div");

  test("lead with the money the bot makes now", async () => {
    await open({
      detail: detail({
        bot: bot({
          trading_mode: "auto", pnl_total: 900, pnl_session: 50, win_rate: 0.625, trades: 8,
          position: held({ side: "SHORT", size: 2, entry_price: 0, unrealized: -40 }),
          real: real({ trades: 6, pnl_total: 700, pnl_session: 30, slippage_total: -120, unreliable: 1, missing: 2 }),
        }),
      }),
    });
    expect(cells()).toEqual([
      expect.stringMatching(/^PositionShort 2 lots @ —Unrealized -40$/),
      "12/29 night, real+30Sim +50",
      "Real P&L, cumulative+700Sim +900Excluded: 1 fill with an unreliable price (recorded before 2026-07-26, or an outlier); 2 fills with no price",
      "Slippage-120",
      expect.stringContaining("63%"),
    ]);
  });

  test("a real bot without one trusted fill says so", async () => {
    await open({ detail: detail({ bot: bot({ trading_mode: "auto", real: real({ trades: 0 }) }) }) });
    expect(cells().slice(1, 3)).toEqual([
      "12/29 night, real—Sim 0", expect.stringMatching(/^Real P&L, cumulativeno trusted/i),
    ]);
    expect(cells()).toHaveLength(4);
  });

  test("a paper bot with a real past shows both, paper first", async () => {
    await open({
      detail: detail({ bot: bot({ pnl_total: 900, pnl_session: 50, real: real({ trades: 6, pnl_total: 700 }) }) }),
    });
    expect(cells().slice(1, 3)).toEqual(["12/29 night+50", "Sim P&L, cumulative+900Real +700"]);
  });
});

describe("P&L by day", () => {
  const trades = [
    trade({ exit_dt: "2026-12-29 18:00", entry_dt: "2026-12-29 16:00", session: "2026-12-29", pnl: 10 }),
    trade({ exit_dt: "2026-12-28 21:00", session: "2026-12-28", pnl: 20 }),
    trade({ exit_dt: "2025-12-28 21:00", entry_dt: "2025-12-28 20:00", session: "2025-12-28", pnl: 30 }),
  ];
  const points = [
    point("2026-12-28", { sim_pnl: 5, trades: 1 }), point("2026-12-29", { sim_pnl: 20, trades: 1 }),
    point("2026-12-30", { sim_pnl: 10, trades: 1, is_current: true }),
  ];
  const rows = () =>
    [...document.querySelectorAll(".trades tbody tr")].map((tr) => tr.children[tr.children.length === 1 ? 0 : 5]!.textContent);

  test("a chosen day lists only its trades, until it is let go", async () => {
    await open({ detail: detail({ trades }), points });
    expect(rows()).toEqual(["12/29 night (1)", "+10", "Earlier", "+20", "+30"]);
    tab("Log");
    const chart = screen.getByRole("slider");
    fireEvent.keyDown(chart, { key: "End" });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(rows()).toEqual([expect.stringContaining("12/28 night"), "+20"]);
    fireEvent.click(screen.getByRole("button", { name: "Show all trades" }));
    expect(rows()).toHaveLength(5);
    // The first day's trade is no longer in the list the server sends.
    fireEvent.keyDown(chart, { key: "Home" });
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(rows().at(-1)).toBe("These trades are not in the recent list");
    fireEvent.keyDown(chart, { key: "Enter" });
    expect(rows()).toHaveLength(5);
  });

  test("earlier trades get a heading once one of them is shown", async () => {
    const busy = Array.from({ length: 20 }, (_, i) =>
      trade({ exit_dt: `2026-12-29 18:${40 - i}`, session: "2026-12-29", pnl: 10 }),
    );
    await open({ detail: detail({ trades: [...busy, trades[1]!] }) });
    expect(rows()).toHaveLength(16);
    expect(rows()).not.toContain("Earlier");
    fireEvent.click(screen.getByRole("button", { name: /6/ }));
    expect(rows().slice(-2)).toEqual(["Earlier", "+20"]);
  });

  test("the market of its own product is drawn by default, and the choice is kept", async () => {
    const { calls } = await open({ detail: detail(), points });
    expect(calls).toContain("/api/pnl-market?since=2026-12-27&symbol=TMF00");
    fireEvent.click(screen.getByRole("checkbox"));
    expect(localStorage.getItem("pnlMarket")).toBe("0");
  });

  test("with real fills both totals are drawn, and what is left out is said", async () => {
    await open({
      detail: detail({ bot: bot({ trading_mode: "auto", real: real() }) }),
      points: [point("2026-12-29", { sim_cumulative: 90, real: 2, real_cumulative: 70, real_est_cumulative: 75, estimated: 1, unreliable: 3 })],
    });
    expect(texts(".pnl-chart .chart-head")[1]).toContain("+70");
    expect(texts(".pnl-chart .other")[0]).toBe("Sim +90");
    expect(texts(".by-day .notes")).toEqual([
      "Not on the real line: estimated 1, untrusted 3, no price 0Incl. estimated +75",
    ]);
  });
});

describe("the records", () => {
  test("a real bot's fills: real, estimated, not trusted, not recorded", async () => {
    await open({
      detail: detail({
        bot: bot({ trading_mode: "auto", real: real({ trades_session_real: 1, pnl_session_real: 12 }) }),
        trades: [
          trade({ exit_dt: "2026-12-29 18:00", source: "real", real_status: "real", real_net: 12, real_pnl: 60, real_entry_price: 45002 }),
          trade({ source: "real", real_status: "estimated", real_net: 34, real_reason: "no exit fill" }),
          trade({ source: "real", real_status: "unreliable", real_reason: "outlier" }),
          trade({ source: "real", real_status: "missing" }),
          trade({ source: "paper", exit_price: 0, exit_tag: "my_rule" }),
        ],
      }),
    });
    expect(texts(".trades .real")).toEqual(["+12", "+34 est.", "Unreliable", "No fill price", "—"]);
    expect(texts(".trades .section")[0]).toBe("12/29 night (1)Real +12 (1)");
    expect(texts(".trades .why").slice(3)).toEqual(["Stop", "my_rule"]);
    expect(texts(".trades tbody tr td:nth-child(3)")[0]).toBe("45,000Actual 45,002");
    expect(texts(".trades .exit-price").at(-1)).toBe("—");
    expect(texts(".trades .source").at(-1)).toBe("Paper");
  });

  test("a bot that never traded for real has no real columns; another year is written out", async () => {
    await open({ detail: detail({ trades: [trade({ entry_dt: "2025-01-02 20:00" })] }) });
    expect(texts(".trades th")).toEqual(["Side", "Entry time", "Entry price", "Exit time", "Exit price", "Sim P&L", "Exit reason"]);
    expect(texts(".trades tbody td").slice(1, 4)).toEqual(["2025-01-02 20:00", "45,000", "12-28 21:00"]);
  });

  test("long lists open short", async () => {
    await open({ detail: detail({ trades: Array.from({ length: 40 }, () => trade()) }) });
    expect(document.querySelectorAll(".trades tbody tr")).toHaveLength(15);
    fireEvent.click(screen.getByRole("button", { name: "Show 25 more" }));
    expect(document.querySelectorAll(".trades tbody tr")).toHaveLength(40);
  });

  test("decisions and the log", async () => {
    await open({
      detail: detail({
        decisions: [
          { bar_dt: "2026-12-29 21:00", action: "ENTRY_FILL", side: "LONG", price: 45000, reason: "x" },
          { bar_dt: "2026-12-29 20:00", action: "SOMETHING", side: "", price: 0, reason: "" },
        ],
        log_file: "debug.log",
        log: [{ text: "fine", sev: "" }, { text: "broken", sev: "P1" }],
      }),
    });
    expect(screen.queryByRole("radio", { name: "Regime" })).toBeNull();
    tab("Decisions");
    expect(texts(".decisions tbody td")).toEqual([
      "2026-12-29 21:00", "Entry filled", "Long", "45,000", "x",
      "2026-12-29 20:00", "SOMETHING", "—", "—", "",
    ]);
    tab("Log");
    expect(texts(".records .notes")).toEqual(["File: debug.log (last 2 lines)"]);
    expect(document.querySelector("pre .bad")!.textContent).toBe("broken\n");
  });
});

describe("regime switching", () => {
  const votes = {
    configured: true, consumes_votes: true, tonight: "2026-12-29|NIGHT", sources: [], consumed: "W3↓",
    consumed_rule: "down:1/1", last_assessed: "2026-12-28|NIGHT", news_enabled: true,
    breaker: {
      blocks_active_leg: true, signal_suppressed: true, event_suppressed: true, reason: "chips fell", event_name: "FOMC",
      direction: "bearish", severity: "high", since: "2026-12-29 20:05", suppressed_bars_24h: 3,
    },
  };
  const source = {
    source: "W2", label: "W2", vote: "trending-up", will_count: true, why_not: "", vote_expired: false,
    vote_target: "2026-12-28|NIGHT", known: true, stale: false, last_check: "", context: "",
  };

  test("what runs now, what runs next and what holds it back", async () => {
    await open({
      detail: detail({
        regime: regime({
          pause: { until_session: 12, session_count: 9 }, manual_override: "long",
          flags: [{ sev: "P2", text: "paused" }], next: { date: "", action: "sit_out", strategy: "", executed: false, executed_at: "" },
        }),
      }),
    });
    const rows = texts(".regime-now dl > div");
    expect(rows).toEqual([
      "Current regimeTrending downsince 12/08", "ActiveShortS", "Next sessionSit outNot applied yet",
      "ConfirmationTrending down3 nights in a row",
      expect.stringContaining("Locked for 3 more nights (until night 12, now night 9)"),
      "Latest read12-28 NightManual: long",
    ]);
    expect(texts(".regime-now li")).toEqual(["P2 paused"]);
  });

  test("votes that count, will not, and have expired; and the breaker", async () => {
    await open({
      detail: detail({
        regime: regime({
          vote_status: {
            ...votes,
            sources: [
              source, { ...source, source: "W3", will_count: false, why_not: "too old", stale: true },
              { ...source, source: "W4", vote: "", vote_expired: true }, { ...source, source: "W5", vote: "", known: false },
            ],
          },
        }),
      }),
    });
    tab("Regime");
    expect(texts(".votes li")).toEqual([
      "W2↑ Trending up", "W2↑ Trending up (will not count)Stale too old", "W2Expired (2026-12-28 Night)", "W2No vote",
    ]);
    expect(texts(".votes .breaker")[0]).toBe(
      "News breaker: firedBearish, High, since 2026-12-29 20:05The active direction is pausedchips fellEvent pause: FOMC3 bars suppressed by news in the last 24 hours",
    );
    expect(within(document.querySelector<HTMLElement>(".votes")!).getByText(/Votes consumed/).textContent).toBe(
      "Votes consumed by the last classify (2026-12-28 Night): W3↓ (rule down:1/1)",
    );
  });

  test.each([
    [null, "Vote status could not be read"],
    [{ ...votes, consumes_votes: false }, "was not started with --news"],
    [{ ...votes, configured: false }, "Vote paths not found"],
  ])("why there are no votes", async (vote_status, said) => {
    await open({ detail: detail({ regime: regime({ vote_status }) }) });
    tab("Regime");
    expect(document.querySelector(".records")!.textContent).toContain(said);
  });
});

describe("when the server cannot say", () => {
  test("no such bot", async () => {
    await open({ detail: null, fleet: fleet([bot()]) }, "TMF00_gone");
    expect(texts("main .empty")).toEqual(["There is no bot named TMF00_gone."]);
  });

  test("a bot that cannot be read now keeps its last figures, marked as old", async () => {
    const { replies } = await open({ detail: detail() });
    replies.detail = null;
    await tick(10_000);
    await settle();
    expect(screen.getByRole("heading", { name: "a" })).toBeTruthy();
    expect(document.querySelector(".detail > .warn")!.textContent).toContain("The latest reply failed");
  });

  test("after a control request the answer is said and both views load again", async () => {
    const { calls } = await open({
      detail: detail(), fleet: { ...fleet([bot()]), control_enabled: true },
      control: { ok: false, message: "position changed" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Stop bot" }));
    fireEvent.input(document.querySelector("dialog input")!, { target: { value: "a" } });
    calls.length = 0;
    await act(async () => document.querySelector("dialog")!.close("ok"));
    await settle();
    expect(calls).toEqual(expect.arrayContaining(["/api/control", "/api/fleet", "/api/bot?id=TMF00_a&lang=en"]));
    const toast = document.querySelector<HTMLElement>(".toast")!;
    expect([toast.textContent, toast.dataset.bad]).toEqual(["position changed", "true"]);
    await tick(6000);
    expect(toast.textContent).toBe("");
  });
});
