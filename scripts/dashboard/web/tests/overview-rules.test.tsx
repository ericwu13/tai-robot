import { describe, expect, test } from "vitest";
import type { Bot } from "../src/api";
import { ago, dayName, int, lots, shownSession, signed } from "../src/app/format";
import { en } from "../src/i18n/en";
import { zh } from "../src/i18n/zh";
import { gapNote, holdings, sumTrips } from "../src/views/fleet/holdings";
import { staleReason } from "../src/app/bots";
import { bookIsBehind, findIssues, total, visibleBots } from "../src/views/fleet/rules";
import {
  clampView, type Day, fromPeak, hasReal, inView, rangeView, ticks, toDays, zoomView,
} from "../src/components/series";
import { book, bot, fleet, held, point, trip } from "./fixtures";

describe("figures as text", () => {
  test("whole dollars, a plus only on gains, never a minus zero", () => {
    expect([1234.5, -1234.4, 0.4, -0.4, 0].map(signed)).toEqual(["+1,235", "-1,234", "0", "0", "0"]);
    expect(int(45812)).toBe("45,812");
  });

  test("an unknown age or position is a dash, not zero", () => {
    expect(ago(en, null)).toBe("—");
    expect([null, 0, 2, -1].map((n) => lots(zh, n))).toEqual(["—", "空手", "多 2", "空 1"]);
  });

  test("a trading day names its day session only once that has opened", () => {
    expect(dayName(zh, "2026-12-29", "2026-12-30", "2026-12-30 08:44:59")).toBe("12/29 夜盤");
    expect(dayName(zh, "2026-12-29", "2026-12-30", "2026-12-30 08:45:00")).toBe("12/29 夜盤＋12/30 日盤");
    expect(dayName(en, "", "2026-12-30", "")).toBe("2026-12-30");
  });

  test("the session the figures cover", () => {
    expect(shownSession(en, fleet())).toBe("12/29 night");
    expect(shownSession(en, fleet([], { shown: null }))).toBe("Latest session");
  });
});

describe("the bots table", () => {
  const ids = (bots: Bot[], retired = false, realOnly = false) =>
    visibleBots(bots, retired, realOnly).shown.map((b) => b.id);

  test("real money first, then what needs a look, then positions", () => {
    expect(
      ids([
        bot({ id: "p-stopped", state: "STOPPED" }),
        bot({ id: "p-flat" }),
        bot({ id: "p-held", position: held() }),
        bot({ id: "p-hung", state: "HUNG" }),
        bot({ id: "r-flat", trading_mode: "auto" }),
      ]),
    ).toEqual(["r-flat", "p-hung", "p-held", "p-flat", "p-stopped"]);
  });

  test("real only hides paper, never a bot whose mode is unknown", () => {
    const bots = [bot({ id: "paper" }), bot({ id: "unread", trading_mode: "" }), bot({ id: "old", active: false })];
    expect(visibleBots(bots, false, true)).toMatchObject({ shown: [{ id: "unread" }], hidden: 1 });
    expect(ids(bots, true)).toEqual(["unread", "old", "paper"]);
  });

  test("one unknown part makes a total unknown", () => {
    expect(total([1, 2], (n) => n)).toBe(3);
    expect(total([1, null], (n) => n)).toBeNull();
  });
});

describe("what needs a look", () => {
  const whats = (...args: Parameters<typeof findIssues>) =>
    findIssues(...args).map((i) => `${i.bot?.id ?? "account"}: ${i.what}`);

  test("the account first, then each active bot, in full", () => {
    const sleeve = {
      stale: ["position", "trades"], session_position: 1, book_position: 0, session_trades: 3,
      book_trades: 4, book_updated_at: "", added_trades: 0, added_session: true,
    };
    const bots = [
      bot({ id: "ok" }),
      bot({ id: "quiet", state: "STOPPED" }),
      bot({ id: "retired", active: false, state: "CRASHED" }),
      bot({ id: "bad", state: "NO_HEARTBEAT", error: "torn file", session_stale: true, sleeve }),
      bot({ id: "lost", loss: { paused: true, badge: "PAUSED", title: "", text: "-9,100" } }),
      bot({ id: "sim", last_decision: { action: "REAL_ORDER_BLOCKED", reason: "" } }),
      bot({ id: "cut", trading_mode: "auto", last_decision: { action: "REAL_ORDER_TIMEOUT", reason: "" } }),
    ];
    const halted = book({ guard: { halted: true, paused: true, reason: "x", fill_pending: false } });
    expect(whats(en, fleet(bots), halted, true)).toEqual([
      "account: Automatic orders halted",
      "account: Account book could not be read; position and P&L are from 12-29 21:59",
      "bad: Could not read bot data",
      "bad: No heartbeat · unconfirmed",
      "bad: session stale",
      "lost: PAUSED",
      "cut: Real-order confirm timed out",
    ]);
    expect(staleReason(zh, bots[3]!)).toBe("session 持倉 多 1、帳本 空手; session 交易 3 筆、帳本 4 筆");
  });

  test("no book is not an issue; two books are", () => {
    expect(whats(en, fleet(), { available: false }, true)).toEqual([]);
    expect(whats(en, fleet(), { available: false, status: "ambiguous" }, false)).toHaveLength(1);
  });

  test("the book is behind after an hour, and only while the market is open", () => {
    const at = (updated_at: string) => bookIsBehind(book({ updated_at }), fleet());
    expect([at("2026-12-29T21:00:00"), at("2026-12-29T20:59:00"), at("")]).toEqual([false, true, true]);
    expect(bookIsBehind(book({ updated_at: "" }), fleet([], { session: null }))).toBe(false);
  });
});

describe("the days on the chart", () => {
  const points = [
    point("2026-12-28", { real_pnl: 5, real_cumulative: 5, sim_pnl: 50, sim_cumulative: 50, real: 1 }),
    point("2026-12-30", { real_pnl: -2, real_cumulative: 3, sim_pnl: 10, sim_cumulative: 60, is_current: true }),
  ];

  test("paper, the bots' fills, or the account's own net", () => {
    const pnl = (...args: Parameters<typeof toDays>) => toDays(...args).map((d) => [d.pnl, d.total]);
    expect(pnl({ points, market: null }, "sim")).toEqual([[50, 50], [10, 60]]);
    expect(pnl({ points, market: null }, "real")).toEqual([[5, 5], [-2, 3]]);
    const account = points.map((p) => ({ ...p, acct_pnl: 7, acct_cumulative: 9 }));
    expect(pnl({ points: account, market: null }, "real")).toEqual([[7, 9], [7, 9]]);
    expect(hasReal(points)).toBe(true);
    expect(hasReal([point("2026-12-28")])).toBe(false);
  });

  test("a day whose only trip has no price is unknown, not zero", () => {
    const day = (acct_trips: number) =>
      toDays({ points: [point("2026-12-28", { acct_pnl: 0, acct_missing: 1, acct_trips })], market: null }, "real")[0];
    expect(day(0)).toMatchObject({ known: false, missing: 1 });
    expect(day(1)).toMatchObject({ known: true });
  });

  test("a market day without a trade keeps the total level", () => {
    const candle = (trading_day: string) => ({
      session: "", trading_day, is_current: false, open: 1, high: 2, low: 0, close: 1, change: null,
      change_pct: null,
    });
    const market = { symbol: "TMF00", days: ["2026-12-25", "2026-12-28", "2026-12-29"].map(candle) };
    const days = toDays({ points, market }, "real");
    expect(days.map((d) => [d.day, d.pnl, d.total, !!d.market])).toEqual([
      ["2026-12-28", 5, 5, true],
      ["2026-12-29", 0, 5, true],
      ["2026-12-30", -2, 3, false],
    ]);
  });

  test("how far below the peak, which is never under zero", () => {
    const at = (...totals: number[]) => fromPeak(totals.map((total) => ({ total }) as Day));
    expect([at(10, 30, 20), at(-5, -20), at(10, 30), at()]).toEqual([-10, -20, 0, 0]);
  });
});

describe("the view on the days", () => {
  const days = Array.from({ length: 100 }, (_, i) => ({
    day: new Date(Date.UTC(2026, 0, 1 + i)).toISOString().slice(0, 10),
  })) as Day[];
  const seen = (range: Parameters<typeof rangeView>[1], of = days) => inView(of, rangeView(of, range)).length;

  test("ranges count calendar days back from the newest", () => {
    expect([seen("7d"), seen("30d"), seen("90d"), seen("all")]).toEqual([7, 30, 90, 100]);
    expect(seen("30d", days.filter((_, i) => i % 7 < 5))).toBe(22);
    expect([seen("7d", days.slice(0, 1)), seen("7d", [])]).toEqual([1, 0]);
    // A day before the range stays out, even when that leaves only one.
    expect(seen("7d", [days[0]!, days[99]!])).toBe(1);
  });

  test("never leaves the data and never closes in on less than two days", () => {
    expect(clampView({ from: -9, to: 1 }, 100)).toEqual({ from: -0.5, to: 9.5 });
    expect(clampView({ from: 95, to: 105 }, 100)).toEqual({ from: 89.5, to: 99.5 });
    expect(clampView({ from: 50, to: 50.1 }, 100)).toEqual({ from: 50, to: 52 });
    expect(clampView({ from: 0, to: 500 }, 100)).toEqual({ from: -0.5, to: 99.5 });
  });

  test("zooming keeps the day under the cursor in place", () => {
    const view = zoomView({ from: 40, to: 60 }, 45, 0.5, 100);
    expect(view).toEqual({ from: 42.5, to: 52.5 });
    expect((45 - view.from) / (view.to - view.from)).toBe((45 - 40) / 20);
  });

  test("axis values are round and inside the range", () => {
    expect(ticks(-4700, 4800, 4)).toEqual([-2500, 0, 2500]);
    expect(ticks(0, 1000, 4)).toEqual([0, 250, 500, 750, 1000]);
    expect(ticks(0, 9, 4)).toEqual([0, 5]);
    expect(ticks(0, 1.5, 4)).toEqual([0, 1]);
  });
});

describe("the book", () => {
  const sleeve = (over = {}) => ({
    sleeve: "s1", strategy: "Pullback", side: "LONG" as const, lots: 1, entry_price: 44621,
    entry_dt: "2026-12-29T17:01:00", stale: false, ...over,
  });
  const order = (net_from: number, net_to: number) => ({ net_from, net_to, time: "2026-12-29T18:01:00" }) as never;

  test("holdings, in the wording the owner approved", () => {
    expect(holdings(book())).toEqual(["無 none · 帳戶 Account: 空手 flat"]);
    expect(holdings(book({ open_sleeves: [sleeve()], net_qty: 1, avg_entry: 44709 }))).toEqual([
      "Pullback  多 long 1  自己進場 own entry 17:01 @44,621",
      "帳戶 Account: 多 long 1 · 券商成本 broker cost @44,709",
    ]);
    expect(holdings(book({ open_sleeves: [sleeve({ side: "SHORT", stale: true })] }))).toEqual([
      "Pullback  空 short 1",
      "帳戶 Account: 空手 flat",
    ]);
    expect(holdings(book({ net_qty: -2 }))).toEqual([
      "無 none",
      "帳戶 Account: 空 short 2 · 券商成本 broker cost @—",
    ]);
  });

  test("the gap is explained only by the order that made the present net", () => {
    const bridge = { session: { bridge_net: 880, account_net: 302, strategy_net: -578 } };
    const note = (over = {}) =>
      gapNote(en, book({ bridge, open_sleeves: [sleeve()], net_qty: 1, avg_entry: 44709, orders: [order(0, 1)], ...over }));
    expect(note()).toMatch(/reopened at 18:01 at 44,709 while Pullback's own entry is 44,621/);
    expect(note({ orders: [order(2, 1)] })).toMatch(/reduced to its current position at 18:01/);
    expect(note({ net_qty: 0 })).toMatch(/the account is flat while Pullback/);
    for (const silent of [
      { bridge: {} }, { open_sleeves: [] }, { orders: [] }, { orders: [order(1, 0), order(0, 1)] },
      { avg_entry: null }, { open_sleeves: [sleeve({ entry_price: null })] },
    ])
      expect(note(silent)).toBe("");
  });

  test("trips without a price are counted apart", () => {
    const trips = [
      trip(),
      trip({ gross_pnl: -50, net_pnl: -98, result: "loss", estimated: true }),
      trip({ gross_pnl: null, net_pnl: null, missing: true, result: "" }),
    ];
    expect(sumTrips(trips)).toEqual({
      gross_pnl: 50, net_pnl: -46, trades: 2, wins: 1, losses: 1, missing: 1, estimated: 1,
    });
  });
});
