import { readFileSync } from "node:fs";
import { describe, expect, test } from "vitest";
import { texts } from "../src/i18n";
import { newsTexts } from "../src/i18n/news";
import type { Bar, Quote, Run } from "../src/views/news/api";
import {
  byDate, findIssues, isShut, joinTrend, score, sentimentCap, sentimentSteps, tailOf, yi, type KnownFlows,
} from "../src/views/news/rules";
import { bot, fleet, flowDay, flows, pulse, trend, vote } from "./fixtures";

/** A function of the current page. */
function current(name: string) {
  const page = readFileSync("../static/index.html", "utf8").replaceAll("\r", "");
  const code = new RegExp(`\\nfunction ${name}\\([\\s\\S]*?\\n\\}\\n`).exec(page)![0];
  return new Function(`${code}; return ${name}`)();
}

const bar = (time: number, close = 1): Bar => ({ time, open: 1, high: 1, low: 1, close });
const run = (t: number, session_net: number, ghost: number | null = null): Run => ({ t, session_net, ghost });

describe("the sentiment line", () => {
  // Two sessions of half hours with a gap between them; rounds before, in the
  // gap, twice in a slot and on a slot's edge.
  const bars = [0, 1, 2, 3, 10, 11, 12].map((slot) => bar(slot * 1800));
  const runs = [
    run(1800, 1, 0.5), run(1900, 2), run(3599, -3, -1), run(3600, 4), run(9000, 5, 2), run(19799, 6), run(19800, -7, 3),
  ];

  test("is the current page's", () => {
    const theirs = current("sentimentSteps");
    for (const key of ["session_net", "ghost"] as const)
      for (const now of [null, 0, 2.5])
        for (const [b, r] of [[bars, runs], [[], runs], [bars, []], [[], []]] as const)
          expect(sentimentSteps([...b], [...r], key, now)).toEqual(theirs(b, r, key, now));
  });

  test("has no value before the first round, and ends at the live total", () => {
    const steps = sentimentSteps(bars, runs, "session_net", 9);
    expect(steps.map((s) => s.value)).toEqual([undefined, -3, 4, 4, 6, -7, 9]);
  });

  test("its scale is the current page's: twice the threshold, or most of what shows", () => {
    const theirs = current("sentimentCap");
    const spike = [...Array(40).fill(1), 30];
    for (const values of [[], [0.2], [-4, 3, 2], spike, [...spike, 8, -9, 12]])
      expect(sentimentCap(values.map((value, time) => ({ time, value })), 1.5)).toBe(theirs(values, 1.5));
    expect(sentimentCap([{ time: 1 }], 1.5)).toBe(3);
  });

  test("takes in what came since, in place of its own end", () => {
    const was = trend({ runs: [run(10, 1), run(20, 2)], candles: [bar(0, 1), bar(18, 2)] });
    expect(tailOf(was)).toBe(18);
    expect(tailOf(trend())).toBeNull();
    const got = joinTrend(was, 18, trend({ symbols: ["X"], runs: [run(20, 3), run(40, 4)], candles: [bar(18, 9), bar(36, 5)] }));
    expect(got.runs.map((r) => r.session_net)).toEqual([1, 3, 4]);
    expect(got.candles.map((b) => b.close)).toEqual([1, 9, 5]);
    expect(got.symbols).toEqual(["X"]);
    // Nothing new: nothing lost.
    expect(joinTrend(was, 30, trend())).toMatchObject({ runs: was.runs, candles: was.candles });
  });
});

test("amounts are the current page's", () => {
  const theirs = current("yiText");
  for (const ntd of [0, 1.234e8, -5.55e8, 9.994e9, 1e10, -1.2345e12]) expect(yi(ntd)).toBe(theirs(ntd));
  expect([score(1.5), score(0), score(-0.256), score(2, 1)]).toEqual(["+1.50", "0.00", "-0.26", "+2.0"]);
});

test("a shut market is not trouble; a failed or doubtful quote is", () => {
  const quote = (stale_reason: string, fresh = false) => isShut({ stale_reason, fresh } as Quote);
  expect(quote("last bar 17:00 is outside the current period")).toBe(true);
  expect(quote("older than the allowance")).toBe(true);
  expect(quote("fetch_failed")).toBe(false);
  expect(quote("last bar: suspect previous close")).toBe(false);
  expect(quote("last bar", true)).toBe(false);
});

test("days with only a flow or only a price both count", () => {
  const known = flows({
    days: [flowDay("2026-12-28"), flowDay("2026-12-29")],
    price: [bar(Date.parse("2026-12-25") / 1000), bar(Date.parse("2026-12-28") / 1000)],
  }) as KnownFlows;
  const { times, flow, price } = byDate(known);
  expect(times.map((t) => [new Date(t * 1000).getUTCDate(), flow.has(t), price.has(t)])).toEqual([
    [25, false, true], [28, true, true], [29, true, false],
  ]);
});

describe("trouble", () => {
  const issues = (over: Parameters<typeof pulse>[0], bots = [bot()]) =>
    findIssues(texts.en, newsTexts.en, pulse(over), fleet(bots)).map(({ what, why }) => [what, why]);
  const total = {
    known: true, current: true, session_net: 0, session_peak: 0, to_threshold: 1.5, direction: "",
    eroding: false, recent_runs: [], momentum: 0, failing: false, error_streak: 0, last_error: "",
    last_success_at: "", partial: [],
  } as const;

  test("none when every source runs", () => {
    expect(issues({ votes: [vote("W2"), vote("W3"), vote("W4")], w3: { ...total, recent_runs: [], partial: [] } })).toEqual([]);
  });

  test("bots held back come first, by name; a stopped bot does not count", () => {
    const held = { ...bot({ bot_name: "b" }), regime: { news_suppressed: true } } as never;
    const gone = { ...bot({ bot_name: "c", active: false }), regime: { news_suppressed: true } } as never;
    expect(issues({ votes: [vote("W2", { stale: true })] }, [bot(), held, gone])).toEqual([
      ["News is holding back entries: b", undefined],
      ["W2 cross-market has stopped, last check 2026-12-29 21:50", undefined],
    ]);
  });

  test("a scorer that fails says why, rather than that it stopped", () => {
    const w3 = { ...total, recent_runs: [], partial: [], failing: true, error_streak: 3, last_error: "quota", last_success_at: "2026-12-29T19:10:00+08:00" };
    expect(issues({ votes: [vote("W3", { stale: true, failing: true })], w3 })).toEqual([
      ["W3 news scoring is failing (3 rounds in a row): quota. Last success 12-29 19:10; the vote has stopped updating.", undefined],
    ]);
    expect(issues({ votes: [vote("W3", { stale: true })] })[0]![0]).toContain("has stalled (last check 2026-12-29 21:50)");
  });

  test("quotes can stop while the last vote still looks fresh", () => {
    expect(issues({ votes: [vote("W2")], w2: { configured: true, known: true, stale: true, age_s: 1200 } })).toEqual([
      ["W2 quotes have stopped, last update 20m ago", undefined],
    ]);
  });

  test("a source that cannot fetch, and a calendar that cannot be read", () => {
    expect(issues({
      votes: [vote("W4", { fetch_failing: true, fetch_error_streak: 2, error: "HTTP 503" })],
      events: { configured: true, error: "bad json", items: [] },
    })).toEqual([
      ["W4 positioning cannot fetch its data, 2 times in a row", "HTTP 503"],
      ["The event calendar cannot be read; bots may not pause before a major event", "bad json"],
    ]);
  });
});
