import { act, fireEvent, render, screen } from "@testing-library/preact";
import { beforeEach, describe, expect, test, vi } from "vitest";
import { App } from "../src/app/App";
import type { Bias, NewsBots, Positions, Quote } from "../src/views/news/api";
import {
  article, articles, bot, fleet, flowDay, flows, pulse, type Replies, serve, trend, vote,
} from "./fixtures";

const tick = (ms: number) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
/** Long enough for replies, and for what they make the page load next. */
const settle = async () => {
  for (let i = 0; i < 6; i++) await tick(40);
};

type Range = { from: number; to: number };
interface Cross {
  point?: object;
  time?: number;
  sourceEvent?: object;
}

/** Stands in for lightweight-charts: what each chart holds and shows. */
function fakeCharts() {
  const charts: ReturnType<typeof chart>[] = [];
  function chart() {
    const made = {
      series: [] as { kind: string; data: { time: number; value?: number }[]; marks: { time: number }[] }[],
      view: null as Range | null,
      cursor: null as number | null,
      removed: false,
      onRange: (_: Range) => {},
      onCross: (_: Cross) => {},
    };
    const add = (kind: string) => () => {
      const own = { kind, data: [] as { time: number }[], marks: [] as { time: number }[] };
      made.series.push(own);
      return {
        setData: (data: typeof own.data) => (own.data = data),
        setMarkers: (marks: typeof own.marks) => (own.marks = marks),
        attachPrimitive: () => {},
        createPriceLine: () => {},
        removePriceLine: () => {},
      };
    };
    const scale = {
      getVisibleLogicalRange: () => made.view,
      // The library tells `onRange` a frame later.
      setVisibleLogicalRange: (view: Range) => (made.view = view),
      subscribeVisibleLogicalRangeChange: (f: typeof made.onRange) => {
        const first = made.onRange;
        made.onRange = (view) => {
          first(view);
          f(view);
        };
      },
    };
    const api = {
      addCandlestickSeries: add("candles"),
      addHistogramSeries: add("bars"),
      addLineSeries: add("line"),
      addBaselineSeries: add("area"),
      applyOptions: () => {},
      timeScale: () => scale,
      subscribeCrosshairMove: (f: typeof made.onCross) => (made.onCross = f),
      setCrosshairPosition: (_: number, time: number) => (made.cursor = time),
      clearCrosshairPosition: () => (made.cursor = null),
      remove: () => (made.removed = true),
    };
    return { ...made, made, api };
  }
  window.LightweightCharts = {
    createChart: () => {
      const one = chart();
      charts.push(one);
      return one.api;
    },
  } as never;
  /** The charts on screen now. */
  return () => charts.map((c) => c.made).filter((c) => !c.removed);
}

let charts: ReturnType<typeof fakeCharts>;
beforeEach(() => {
  vi.useFakeTimers({ now: new Date("2026-12-29T22:00:00+08:00") });
  charts = fakeCharts();
});

async function open(replies: Partial<Replies> = {}) {
  location.hash = "#news";
  const server = serve(replies);
  const view = render(<App />);
  await vi.dynamicImportSettled();
  await settle();
  return { ...server, ...view };
}
const texts = (selector: string) =>
  [...document.querySelectorAll(selector)].map((e) => e.textContent);
const text = (selector: string) => document.querySelector(selector)?.textContent;
const show = async (selector: string) => {
  const details = document.querySelector<HTMLDetailsElement>(selector)!;
  details.open = true;
  fireEvent(details, new Event("toggle"));
  await settle();
};
const pick = async (label: string, value: string) => {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
  await settle();
};

const bias = (over: Partial<Bias> = {}): Bias => ({
  available: true, symbol: "TMF00", first_day: "2026-09-16", last_day: "2026-12-29", in_progress: true,
  trend: { state: "up", basis: "ma60", days: 70, close: 45000, ma20: 44900, ma60: 44000, dist_pct: 2.27 },
  risk: { level: "normal", reasons: [], atr_ratio: 1.02 }, context: { votes: [] },
  fused: { label: "mixed", qualifier: "divergent", tally: { up: 1, down: 1, active: 2 }, price_state: "up", event: null },
  ...over,
});

describe("the direction", () => {
  test("leads with the risk, and says why it is high", async () => {
    await open({
      pulse: pulse({
        bias: bias({
          risk: {
            level: "high", atr_ratio: null,
            reasons: [
              { code: "atr", value: 1.6 }, { code: "wide_day", value: 2.1, day: "2026-12-28" },
              { code: "event", name: "CPI", when: "next" }, { code: "w2_fire", age_min: 34, labels: ["NQ", "SOX"] },
            ],
          },
        }),
      }),
    });
    expect(text(".word")).toBe("High");
    expect(document.querySelector(".word")!.className).toContain("warn");
    expect(texts(".lead-figure > .because li")).toEqual([
      "ATR is 1.6x its 20-day average", "12-28 range was 2.1x ATR", "Event next session: CPI",
      "W2 cross-market alert 34 min ago: NQ, SOX", "Under 35 days of data", "Size down on either side",
    ]);
  });

  test("the trend comes from prices alone, or with the votes counted in", async () => {
    await open({ pulse: pulse({ bias: bias() }) });
    expect(text(".backdrop .sum")).toBe("Bullish");
    expect(document.querySelector(".backdrop .sum")!.className).toContain("up");
    expect(texts(".backdrop li")).toEqual(["vs MA60 +2.27%", "Advisory, places no orders"]);
    fireEvent.click(screen.getByRole("radio", { name: "Fused" }));
    expect(text(".backdrop .sum")).toBe("Mixed");
    expect(texts(".backdrop li").slice(0, 3)).toEqual(["Signals divergent", "Votes: 1 up, 1 down", "Pure price: Bullish"]);
    // The current page keeps the choice under this name too.
    expect(localStorage.getItem("mbView")).toBe("fused");
  });

  test("says what is missing", async () => {
    const short = { ...bias().trend, state: "unknown", basis: "", days: 12, dist_pct: null } as Bias["trend"];
    const { replies } = await open({ pulse: pulse({ bias: bias({ trend: short }) }) });
    expect(text(".backdrop .sum")).toBe("Not enough data");
    expect(texts(".backdrop li")[0]).toBe("Under 20 days of data (12)");
    replies.pulse = pulse({ bias: { available: false, error: "boom" } });
    await tick(60_100);
    expect(text(".lead-figure")).toBe("Market direction could not be computed: boom");
    replies.pulse = pulse();
    await tick(60_100);
    expect(text(".lead-figure")).toBe("Market direction: no index-futures bot has 1-min bars");
  });
});

describe("tonight's votes", () => {
  const total = {
    known: true, current: true, session_net: -1.2, session_peak: -2.4, to_threshold: 0.3, direction: "",
    eroding: true, recent_runs: [-0.2, 0.4], momentum: 0.2, failing: false, error_streak: 0,
    last_error: "", last_success_at: "", partial: [1, 2],
  } as const;
  const w3 = { ...total, recent_runs: [-0.2, 0.4], partial: [1, 2] };
  const row = (n: number) => document.querySelectorAll(".tonight tbody tr")[n]!;

  test("each with what it goes by", async () => {
    await open({
      pulse: pulse({
        votes: [
          vote("W2", { vote: "trending-down" }),
          vote("W3", { degraded: true, feeds_failed: 2, last_check: "2026-12-28 21:50" }),
          vote("W4", { vote_expired: true }),
        ],
        w2: { configured: true, known: true, idle: true, quorum: { up: [], down: ["NQ", "SOX"], min_symbols: 2 }, last_fired: { at: "2026-12-29T22:06:00+08:00", labels: ["NQ"] } },
        w3,
        w4: { configured: true, known: true, days: [{ delta_oi: -927, reason_zh: "too small", final: false }] },
        bias: bias({ context: { votes: [{ source: "W2", agrees: false }] } }),
      }),
    });
    expect([...row(0).children].map((c) => c.textContent)).toEqual([
      "W2 cross-market",
      "0 up, 2 down, needs 2Idle (05:00–08:00)Last trigger 12-29 22:06 NQVersus backdrop: Disagrees",
      "Bearish", "21:50",
    ]);
    expect(row(0).querySelector(".vote")!.className).toContain("down");
    expect(row(1).children[1]!.textContent).toBe(
      "-1.20 Threshold ±1.5 0.30 short of a voteFading: peak -2.40Last 2 rounds +0.20Partial weight · 2 articles2 news feeds could not be fetched",
    );
    expect(row(1).children[2]!.textContent).toBe("No vote");
    // Not checked today: the day shows too.
    expect(row(1).children[3]!.textContent).toBe("12-28 21:50");
    expect([...row(2).children].slice(1, 3).map((c) => c.textContent)).toEqual([
      "Foreign futures -927 lotstoo smallRetry pending", "Expired",
    ]);
  });

  test("a vote that will not count is not shown as a live one", async () => {
    await open({
      pulse: pulse({
        votes: [
          vote("W2", { vote: "trending-up", will_count: false, why_not: "over 4 hours old by then" }),
          vote("W4", { vote: "trending-up", will_count: false, known: false }),
        ],
      }),
    });
    expect(row(0).querySelector(".vote")!.className).toContain("soft");
    expect(row(0).querySelector(".warn")!.textContent).toBe("over 4 hours old by then");
    expect(row(1).children[1]!.textContent).toBe(
      "W4 state file not found (.chips_state.json)(will not count)No state file, so it cannot be confirmed as running",
    );
  });

  test("with nothing scored, no scorer, a shut market, and no settings", async () => {
    const { replies } = await open({
      pulse: pulse({ votes: [vote("W3")], w3: { ...w3, current: false, eroding: false, partial: [], recent_runs: [] }, vote_hold: true }),
    });
    expect(text(".but")).toBe("Not scored yet tonightMarket closed: still scoring, votes on hold");
    replies.pulse = pulse({ votes: [vote("W3")] });
    await tick(60_100);
    expect(row(0).children[1]!.textContent).toBe("W3 state file is missing");
    replies.pulse = pulse();
    await tick(60_100);
    expect(text(".tonight tbody")).toBe("Vote settings not found");
  });

  test("the calendar under them", async () => {
    const { replies } = await open({
      pulse: pulse({ events: { configured: true, error: "", items: [{ date: "2026-12-30", name: "CPI", severity: "high", sessions: ["DAY", "NIGHT"] }] } }),
    });
    expect(text(".events li")).toBe("12-30 Day/Night CPI High impact");
    replies.pulse = pulse();
    await tick(60_100);
    expect(text(".events p")).toBe("No events soon");
    replies.pulse = pulse({ events: { configured: false, error: "", items: [] } });
    await tick(60_100);
    expect(text(".events p")).toBe("news.events_path is not set");
  });
});

describe("the sentiment", () => {
  const T = Date.parse("2026-12-29T15:00:00Z") / 1000;
  const bar = (i: number, close = 45000 + i) => ({ time: T + i * 1800, open: 45000, high: 45100, low: 44900, close });
  const run = (i: number, session_net: number) => ({ t: T + i * 1800 + 600, session_net, ghost: 0.1 * i });
  const w3 = {
    known: true, current: true, session_net: 2.5, session_peak: 2.5, to_threshold: -1, direction: "trending-up",
    eroding: false, recent_runs: [], momentum: 0, failing: false, error_streak: 0, last_error: "", last_success_at: "", partial: [],
  } as const;
  const on = pulse({ w3: { ...w3, recent_runs: [], partial: [] } });
  const reads = () => texts(".mood .read").map((t) => t!.replace(/\s+/g, " "));
  const four = trend({ candles: [0, 1, 2, 3].map((i) => bar(i)), runs: [run(0, 1), run(2, -2)] });

  test("two charts on one time axis, read at the end or under the pointer", async () => {
    await open({ pulse: on, trend: four });
    const [price, mood] = charts();
    expect(charts()).toHaveLength(2);
    expect(mood!.series.map((s) => [s.kind, s.data.length])).toEqual([["line", 4], ["area", 4]]);
    // The last slot is the live total, not the last round in the log.
    expect(mood!.series[1]!.data.map((d) => d.value)).toEqual([1, 1, -2, 2.5]);
    expect(reads()).toEqual(["TMF00 45,00312-29 16:30", "Sentiment +2.50no vote in the grey band"]);

    act(() => price!.onCross({ point: {}, time: T + 3600, sourceEvent: {} }));
    expect(mood!.cursor).toBe(T + 3600);
    expect(reads()).toEqual(["TMF00 45,00212-29 16:00", "Sentiment -2.00no vote in the grey band"]);
    // The other chart reports the move it was given: no news.
    act(() => mood!.onCross({ point: {}, time: T }));
    expect(price!.cursor).toBeNull();
    act(() => price!.onCross({}));
    expect(mood!.cursor).toBeNull();
    expect(reads()[1]).toContain("+2.50");

  });

  test("a drag moves both, and the echo does not push back", async () => {
    await open({ pulse: on, trend: four });
    const [price, mood] = charts();
    const drag = (chart: typeof price, from: number) => act(() => chart!.onRange({ from, to: from + 2 }));
    drag(price, 1);
    expect(mood!.view).toEqual({ from: 1, to: 3 });
    // By the time the other chart reports that, the pointer is further on.
    price!.view = { from: 1.5, to: 3.5 };
    drag(mood, 1);
    expect(price!.view).toEqual({ from: 1.5, to: 3.5 });
    // Dragged itself, it leads; also back to where it was put before.
    drag(mood, 2);
    expect(price!.view).toEqual({ from: 2, to: 4 });
    drag(mood, 1);
    expect(price!.view).toEqual({ from: 1, to: 3 });
  });

  test("the price's own momentum is drawn on request", async () => {
    await open({ pulse: on, trend: four });
    const ghost = () => charts()[1]!.series[0]!.data.map((d) => d.value);
    expect(ghost()).toEqual([undefined, undefined, undefined, undefined]);
    fireEvent.click(screen.getByLabelText("Compare with price momentum"));
    await settle();
    expect(ghost()).toEqual([0, 0, 0.2, 0.2]);
  });

  test("asks only for what is new, and for everything after a switch", async () => {
    const asked: string[] = [];
    let answer = () => {};
    const switched = new Promise<void>((go) => (answer = go));
    await open({
      pulse: on,
      trend: async (query) => {
        asked.push(query.toString());
        if (query.get("after")) return trend({ symbol: "TMF00", candles: [bar(3, 45050), bar(4)], runs: [run(4, 3)] });
        const symbol = query.get("symbol") || "TMF00";
        if (symbol === "MXF00") await switched;
        return trend({ ...four, symbol, candles: symbol === "MXF00" ? [bar(0)] : four.candles });
      },
    });
    await tick(60_100);
    expect(asked).toEqual(["", `symbol=TMF00&after=${T + 4200}`]);
    expect(charts()[0]!.series[0]!.data.map((d) => d.time)).toEqual([0, 1, 2, 3, 4].map((i) => T + i * 1800));
    const select = screen.getByLabelText<HTMLSelectElement>("Product");
    fireEvent.change(select, { target: { value: "MXF00" } });
    await settle();
    // Chosen at once, before the reply is in.
    expect([select.value, reads()[0]]).toEqual(["MXF00", "TMF00 45,00412-29 17:00"]);
    answer();
    await settle();
    expect(asked.at(-1)).toBe("symbol=MXF00");
    expect(charts()[0]!.series[0]!.data).toHaveLength(1);
    expect(reads()[0]).toContain("MXF00 45,000");
  });

  test("stays where it was through a new theme, and leaves nothing behind", async () => {
    const { unmount } = await open({ pulse: on, trend: four });
    act(() => charts()[0]!.onRange({ from: 0, to: 2 }));
    charts()[0]!.view = { from: 0, to: 2 };
    fireEvent.click(screen.getByRole("radio", { name: "Light" }));
    await settle();
    expect(charts()).toHaveLength(2);
    expect(charts().map((c) => c.view)).toEqual([{ from: 0, to: 2 }, { from: 0, to: 2 }]);
    unmount();
    await settle();
    expect(charts()).toHaveLength(0);
  });

  test("without a history, and when it cannot be read", async () => {
    const { replies } = await open({ pulse: on, trend: trend({ symbol: "", symbols: [] }) });
    expect(reads()).toEqual(["no price data —", "No scoring history yet"]);
    document.body.innerHTML = "";
    replies.down = ["/api/news/trend"];
    render(<App />);
    await settle();
    expect(text(".mood .empty")).toBe("The sentiment history could not be read. Trying again every minute.");
  });

  test("the articles behind it, and only web addresses become links", async () => {
    const driver = { title: "Up", link: "https://example.com", source: "Wire", scored_at: "2026-12-29T21:10:00+08:00", score: 0.9, reason: "why", weight: 0.5, contribution: 0.45 };
    await open({
      pulse: pulse({ drivers: { up: [driver, { ...driver, title: "Odd", link: "javascript:alert(1)" }], down: [] } }),
    });
    expect(texts(".drivers li")).toEqual(["+0.45UpWire 21:10", "+0.45OddWire 21:10"]);
    expect(texts(".drivers a")).toEqual(["Up"]);
    expect(document.querySelector(".drivers .level")!.getAttribute("aria-label")).toBe("Weight remaining 50%");
    expect(document.querySelector<HTMLElement>(".drivers li")!.title).toBe("why\nRaw score +0.90");
  });
});

describe("the article list", () => {
  const two = [
    article({ title: "New", scored_at: "2026-12-29T21:55:00+08:00", score: 0.8 }),
    article({ title: "Flat", scored_at: "2026-12-29T21:55:00+08:00", direction: "neutral", score: 0 }),
    article({ title: "Old", scored_at: "2026-12-29T20:10:00+08:00", direction: "bearish", score: -0.2, run_net: -0.2, session_net: 0.75, link: "", reason: "(truncated)", summary: "Sum" }),
  ];
  const titles = () => texts(".headline > a, .headline > span:not(.chip)");

  test("closed, it shows and asks for the counts only", async () => {
    const { calls } = await open({ articles: articles(two, { total: 1332, matched: 1332 }) });
    expect(text(".articles summary")).toBe("All news (1,332)1 bullish, 1 bearish, 1 neutrallast scored 5m ago");
    expect(calls.filter((url) => url.startsWith("/api/news?"))).toEqual(["/api/news?limit=1"]);
    expect(document.querySelector(".articles table")).toBeNull();
    expect(localStorage.getItem("newsSeenScoredAt")).toBeNull();
  });

  test("by scoring round, neutral ones left out until asked for", async () => {
    await open({ articles: articles(two) });
    await show(".articles");
    expect(texts(".articles .section")).toEqual([
      "Scored 12-29 21:55, 2026-12-29 Night, this round +0.50, running +1.25, 1 more neutral",
      "Scored 12-29 20:10, 2026-12-29 Night, this round -0.20, running +0.75",
    ]);
    expect(titles()).toEqual(["New", "Old"]);
    expect(texts(".articles .score")).toEqual(["+0.80 Bullish", "-0.20 Bearish"]);
    expect([...document.querySelectorAll<HTMLElement>(".articles tr:not(.section)")].map((r) => r.dataset.size)).toEqual([undefined, "strong", "faint"]);
    expect(texts(".headline small")).toEqual(["Sum"]);
    fireEvent.click(screen.getByLabelText("Show neutral"));
    expect(titles()).toEqual(["New", "Flat", "Old"]);
    expect(texts(".articles .section")[0]).not.toContain("more neutral");
    expect(localStorage.getItem("newsShowNeutral")).toBe("1");
  });

  test("never shows one question's answer as another's", async () => {
    let hold: Promise<unknown> = Promise.resolve();
    const { replies } = await open({ articles: articles(two) });
    const reply = globalThis.fetch;
    vi.stubGlobal("fetch", async (url: string) => {
      await hold;
      return reply(url);
    });
    const held = () => {
      let release = () => {};
      hold = new Promise<void>((go) => (release = go));
      return async () => {
        release();
        await settle();
      };
    };
    // Opening: the closed list's one article is not the list.
    let release = held();
    await show(".articles");
    expect(text(".articles .empty")).toBe("Loading…");
    await release();
    expect(titles()).toEqual(["New", "Old"]);
    // Another filter: the last list stays, dimmed, until the reply is in.
    release = held();
    await pick("Source", "Wire");
    expect(titles()).toEqual(["New", "Old"]);
    expect(document.querySelector(".articles [aria-busy=true]")).toBeTruthy();
    replies.down = ["/api/news?"];
    await release();
    expect(text(".articles .empty")).toBe("The news list could not be read. Trying again every minute.");
    expect(titles()).toEqual([]);
    replies.down = [];
    await tick(60_100);
    expect(titles()).toEqual(["New", "Old"]);
    expect(document.querySelector(".articles [aria-busy=true]")).toBeNull();
  });

  test("filters go to the server; choosing neutral shows them", async () => {
    const { calls } = await open({ articles: articles([two[1]!]) });
    await show(".articles");
    expect(text(".articles .empty")).toBe('Only neutral articles. Tick "Show neutral" to see them');
    await pick("Session", "2026-12-29|DAY");
    await pick("Source", "Wire");
    await pick("Score", ":-0.7");
    expect(calls.at(-1)).toBe("/api/news?session=2026-12-29%7CDAY&source=Wire&max=-0.7");
    await pick("Score", "0:0");
    expect(calls.at(-1)).toBe("/api/news?session=2026-12-29%7CDAY&source=Wire&min=0&max=0");
    expect(titles()).toEqual(["Flat"]);
  });

  test("a choice that left the list stays chosen", async () => {
    const { replies } = await open({ articles: articles(two) });
    await show(".articles");
    await pick("Session", "2026-12-29|DAY");
    replies.articles = articles([], { sessions: [], total: 3, matched: 0 });
    await tick(60_100);
    expect((screen.getByLabelText("Session") as HTMLSelectElement).value).toBe("2026-12-29|DAY");
    expect(text(".articles .empty")).toBe("No articles match the filters");
    expect(text(".articles h2")).toBe("All news (0 / 3)");
  });

  test("marks what was scored since the last look", async () => {
    localStorage.setItem("newsSeenScoredAt", "2026-12-29T20:10:00+08:00");
    const { replies } = await open({ articles: articles(two) });
    await show(".articles");
    expect(texts(".fresh")).toEqual(["New"]);
    expect(localStorage.getItem("newsSeenScoredAt")).toBe("2026-12-29T21:55:00+08:00");
    // Seen, but still marked while the page stays open.
    await tick(60_100);
    expect(texts(".fresh")).toHaveLength(1);
    // Leaving the tab is where the next look starts.
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    act(() => void document.dispatchEvent(new Event("visibilitychange")));
    hidden.mockReturnValue(false);
    replies.articles = articles([article({ title: "Newest", scored_at: "2026-12-29T22:25:00+08:00" }), ...two]);
    act(() => void document.dispatchEvent(new Event("visibilitychange")));
    await settle();
    expect([...document.querySelectorAll(".fresh")].map((chip) => chip.nextElementSibling!.textContent)).toEqual(["Newest"]);
  });

  test("twenty at first, fifty more at a time", async () => {
    await open({ articles: articles(Array.from({ length: 90 }, (_, i) => article({ title: `A${i}` }))) });
    await show(".articles");
    expect(titles()).toHaveLength(20);
    fireEvent.click(screen.getByText("Show more"));
    expect(titles()).toHaveLength(70);
    fireEvent.click(screen.getByText("Show more"));
    expect(titles()).toHaveLength(90);
    expect(screen.queryByText("Show more")).toBeNull();
  });

  test("says why it is empty", async () => {
    const { replies } = await open({ articles: articles([], { available: false }) });
    await show(".articles");
    expect(text(".articles .empty")).toContain("News log path not found");
    replies.articles = articles();
    await tick(60_100);
    expect(text(".articles .empty")).toContain("No news records yet");
  });
});

describe("the quotes", () => {
  const quote = (symbol: string, over: Partial<Quote> = {}): Quote => ({
    symbol, name: symbol, pct: 1.234, price: 1234.5, prev_close: 1219.452, age_s: 42, fresh: true,
    stale_reason: "", stale_label: "", down: -2, up: 2, vote_down: -1, vote_up: 1, breach: "", ...over,
  });

  test("against their thresholds; shut markets folded, trouble kept out", async () => {
    await open({
      pulse: pulse({
        w2: {
          configured: true, known: true, age_s: 60, fetch_failed: 1,
          groups: [
            { rows: [quote("NQ"), quote("SOX", { pct: -2.5, breach: "down" })] },
            { rows: [
              quote("N225", { fresh: false, stale_reason: "last bar 14:00", stale_label: "Outside market hours" }),
              quote("ASML", { fresh: false, pct: null, price: null, prev_close: null, age_s: null, stale_reason: "fetch_failed", stale_label: "Fetch failed" }),
            ] },
          ],
        },
      }),
    });
    expect(texts(".quotes")).toEqual([
      "NQ NQprice 1,234.5 / prev 1,219.45, quote 42s ago+1.23%SOX SOX Belowprice 1,234.5 / prev 1,219.45, quote 42s ago-2.50%ASML ASMLNo quote—Fetch failed",
      "N225 N225price 1,234.5 / prev 1,219.45, quote 42s ago+1.23%Outside market hours",
    ]);
    expect(text(".shut summary")).toBe("1 more without a new quote");
    expect(texts(".news .toolbar .warn")).toEqual(["Fetch failed for 1 symbol"]);
    // Zero is in the middle: +1.234 of a span of 3 fills to the right of it.
    const gauge = document.querySelector<HTMLElement>(".quotes .gauge")!;
    expect(gauge.title).toBe("Alert -2% / +2%, vote -1% / +1%");
    const fill = gauge.querySelector("i")!;
    expect([fill.className, fill.style.left]).toEqual(["up", "50%"]);
    expect(Number.parseFloat(fill.style.right)).toBeCloseTo(50 - (1.234 / 3) * 50);
    // A quote that is not fresh is not painted.
    expect(document.querySelector(".shut .pct")!.className).toBe("pct soft");
  });

  test("without a quote file", async () => {
    const { replies } = await open({
      pulse: pulse({ w2: { configured: true, known: false, last_check: "2026-12-29T21:50:00+08:00", last_result: "NQ -1.4%" } }),
    });
    const said = () => screen.getByText("W2 cross-market quotes").closest("section")!.querySelector(".notes")!.textContent;
    expect(said()).toContain("W2 has not written a quote file yet");
    expect(said()).toContain("Last round 10m ago NQ -1.4%");
    replies.pulse = pulse({ w2: { configured: false, known: false } });
    await tick(60_100);
    expect(said()).toBe("news.signal_path is not set");
  });
});

describe("foreign positioning", () => {
  const w4: Positions = { configured: true, known: true, latest: { net_oi: -45272 } };
  const bar = (date: string, close: number) => ({ time: Date.parse(date) / 1000, open: 1, high: 1, low: 1, close });
  const days = [
    flowDay("2026-12-23", { kind: "vote", decision: "trending-up", decision_label: "Bullish vote", delta_oi: 5000 }),
    flowDay("2026-12-24", { kind: "vote", decision: "trending-down", decision_label: "Bearish vote", delta_oi: -6000 }),
    flowDay("2026-12-28", { kind: "hedge", equity_net: -1.5e9 }),
    flowDay("2026-12-29", { kind: "pending", final: false, equity_net: null, settlement: true }),
  ];
  const price = [bar("2026-12-22", 44000), bar("2026-12-28", 44606), bar("2026-12-29", 44755)];
  const summary = { date: "2026-12-29", flow: 11514, equity_flow: 1e9, flow_days: 5, flow_avg: 2303, equity_avg: 2e8, verdict: "fut_in" };
  const known = flows({ days, price, summary, sources: { live: 3, backfill: 1 } });
  const reads = () => texts(".flows .read").map((t) => t!.replace(/\s+/g, " "));

  test("one line for the week: noise is called flat", async () => {
    const { replies } = await open({ pulse: pulse({ w4 }), flows: known });
    expect(text(".flows .toolbar small")).toBe("Net OI -45,272 lots");
    expect(text(".verdict")).toBe("Futures inflow onlyLast 5 daysForeign futures Inflow +11,514 lotsCash Flat (+10 ×100m)");
    replies.flows = flows({ days, summary: { ...summary, equity_flow: -4e10, equity_avg: -8e9, verdict: "diverge" } });
    await tick(60_100);
    expect(text(".verdict")).toBe("Futures and cash diverge (Usually a hedge)Last 5 daysForeign futures Inflow +11,514 lotsCash Net sell -400 ×100m");
    expect(document.querySelector(".verdict b")!.className).toBe("warn");
  });

  test("three charts over the same days, with the days that count marked", async () => {
    await open({ pulse: pulse({ w4 }), flows: known });
    const first = charts().findIndex((c) => c.series[0]!.kind === "bars") - 1;
    const [index, futures, cash] = charts().slice(first, first + 3);
    for (const chart of [index, futures, cash])
      for (const { data } of chart!.series) expect(data).toHaveLength(5);
    expect(futures!.series[0]!.marks.map((m) => (m as unknown as { shape: string }).shape)).toEqual(["arrowUp", "arrowDown", "circle", "circle"]);
    expect(cash!.series[0]!.data.map((d) => d.value)).toEqual([undefined, 10, 10, -15, undefined]);
    expect(texts(".key")[0]).toBe("▲▼Vote●Hedge, no vote●Retry pendingNo vote within ±1,000±5,000 strong5-day avg");
    expect(reads()).toEqual([
      "TX Day sessionClose 44,755 +149", "Foreign futures Daily ΔOI, lotsΔOI +500 lots5-day avg +300 lots",
      "Foreign cash Daily net, NT$100mDay —5-day avg +20 ×100m",
      "2026-12-29 (Tue)W4 Retry pendingtoo smallSettlement day: expiring contracts drop out, so ΔOI jumps mechanically",
    ]);
    act(() => cash!.onCross({ point: {}, time: Date.parse("2026-12-22") / 1000, sourceEvent: {} }));
    expect([index!.cursor, futures!.cursor]).toEqual(Array(2).fill(Date.parse("2026-12-22") / 1000));
    expect(reads().at(-1)).toBe("2026-12-22 (Tue)No W4 record for this day");
  });

  test("the same figures as a table, the newest first", async () => {
    await open({ pulse: pulse({ w4 }), flows: known });
    expect(text(".by-date summary")).toBe("Day by day 4 trading days (live 3, official backfill 1) · 3 daily candles (TMF00) · since 2026-12-23");
    expect(document.querySelector(".by-date table")).toBeNull();
    await show(".by-date");
    const rows = [...document.querySelectorAll(".by-date tbody tr")].map((r) => [...r.children].map((c) => c.textContent));
    expect(rows).toHaveLength(5);
    expect(rows[0]).toEqual(["2026-12-29", "44,755", "-45,000", "+500", "+300", "—", "+20", "Retry pending (settlement day)", "too small"]);
    expect(rows[1]![7]).toBe("Hedge · no vote");
    expect(rows[4]).toEqual(["2026-12-22", "44,000", "—", "—", "—", "—", "—", "—", ""]);
  });

  test("says why there is nothing", async () => {
    const { replies } = await open({ pulse: pulse({ w4 }) });
    expect(text(".flows .notes")).toBe("news.regime_vote_path is not set");
    replies.flows = flows();
    await tick(60_100);
    expect(text(".flows .notes")).toBe("No W4 day-by-day history yet");
    // The first day brings the charts.
    replies.flows = known;
    await tick(60_100);
    await settle();
    expect(charts().filter((c) => c.series[0]!.kind === "bars")).toHaveLength(2);
  });
});

describe("the news bot", () => {
  const trader = (over: Partial<NewsBots["bots"][number]> = {}): NewsBots["bots"][number] => ({
    id: "TMF00_n", bot_name: "n", state: "RUNNING", trading_mode: "paper", trades: 25, win_rate: 0.6,
    pnl_total: 6860, points: 686, last_bar_dt: "2026-12-29 21:59", position: null, checks: [], ...over,
  });
  const cells = () => texts(".news-bot .cells > div");

  test("whether it runs, when it looks next, and what it made of each release", async () => {
    await open({
      pulse: pulse({
        bot: {
          next_check: "2026-12-29 23:03", forecasts: [{ at: "2026-12-30 21:30", title: "Claims", high: true, forecast: "218K", previous: "" }],
          bots: [trader({
            trading_mode: "auto", position: { side: "SHORT", entry_price: 45010 },
            checks: [
              { at: "2026-12-29 21:33", slot: "8:30", move: -22, need: 69.4, result: "move_too_small" },
              { at: "2026-12-28 23:03", slot: "10:00", move: 75, need: 69, result: "something_new" },
            ],
          })],
        },
      }),
    });
    expect(cells()).toEqual([
      "Staten Running Full-auto · realLast price 12-29 21:59", "Next check12-29 23:03",
      "Sim P&L, cumulative+6,86025 trades, 60% won, +686 points", "PositionShort45,010",
    ]);
    expect(document.querySelector(".news-bot [data-tone=real]")).toBeTruthy();
    expect(texts(".checks tbody tr")).toEqual(["12-29 21:33-22 / 69Move too small, no entry", "12-28 23:03+75 / 69something_new", "12-30 21:30Claims218K / —"]);
  });

  test("one that stopped will not look again", async () => {
    await open({ pulse: pulse({ bot: { next_check: "2026-12-29 23:03", bots: [trader({ state: "STOPPED", trades: 0, win_rate: null })] } }) });
    expect(cells()[1]).toBe("Next check—Not running, so it will not check");
    expect(cells()[2]).toBe("Sim P&L, cumulative—No trades yet");
  });

  test("none yet, and a failure", async () => {
    const { replies } = await open({ pulse: pulse({ bot: { next_check: "2026-12-29 23:03", bots: [] } }) });
    expect(text(".news-bot .notes")).toBe("Not deployed yetNext check 12-29 23:03");
    replies.pulse = pulse({ bot: { bots: [], error: "boom" } });
    await tick(60_100);
    expect(text(".news-bot .warn")).toBe("Could not be read: boom");
  });
});

describe("the view", () => {
  test("loads again every minute, in the language on screen, and only reads", async () => {
    const { calls, sent } = await open({ fleet: fleet([bot()]) });
    const asked = () => calls.filter((url) => /news|chips/.test(url));
    expect(asked().sort()).toEqual(["/api/chips/trend?lang=en", "/api/news/pulse?lang=en", "/api/news/trend", "/api/news?limit=1"]);
    await tick(60_100);
    expect(asked()).toHaveLength(8);
    fireEvent.click(screen.getByRole("radio", { name: "中文" }));
    await settle();
    expect(asked().slice(8).sort()).toEqual(["/api/chips/trend?lang=zh", "/api/news/pulse?lang=zh"]);
    expect(text(".tonight thead")).toBe("來源依據投票檢查");
    expect(sent).toEqual([]);
  });

  test("keeps the last figures when a reply fails, and says so", async () => {
    const { replies } = await open({ pulse: pulse({ bias: bias() }) });
    replies.down = ["/api/news/pulse"];
    await tick(60_100);
    expect(text(".news > [role=status]")).toBe("The latest reply failed. The figures here are from the one before.");
    expect(text(".word")).toBe("Normal");
  });

  test("without settings the list still shows; without a first reply it says so", async () => {
    await open({ pulse: { available: false } as never, articles: articles([article()]) });
    expect(text(".news > .panel")).toBe("news settings not found (the news section of settings.yaml)");
    expect(text(".articles h2")).toBe("All news (1)");
    document.body.innerHTML = "";
    serve({ down: ["/api/news"] });
    render(<App />);
    await settle();
    expect(texts(".empty")).toEqual(["The news signals could not be read. Trying again every minute.", "The news list could not be read. Trying again every minute."]);
  });
});
