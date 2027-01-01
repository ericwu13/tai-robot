import { readFileSync } from "node:fs";
import { describe, expect, test } from "vitest";
import type { Fleet, Market } from "../src/api";
import { parseRoute } from "../src/app/route";
import { marketStatus, sessionProgress } from "../src/app/market";
import { runtimeText, versionsDiffer } from "../src/app/runtime";
import { en } from "../src/i18n/en";
import { zh } from "../src/i18n/zh";
import { book as realBook } from "./fixtures";

describe("parseRoute reads the hashes the current page uses", () => {
  test.each([
    ["", "bots"],
    ["#", "bots"],
    ["#news", "news"],
    ["#workflows", "workflows"],
    ["#loops", "loops"],
    ["#nonsense", "bots"],
    ["#bot=", "bots"],
  ])("%s is %s", (hash, view) => expect(parseRoute(hash)).toEqual({ view }));

  test("a link to a loop names it", () => {
    expect(parseRoute("#loops=news_score")).toEqual({ view: "loops", loop: "news_score" });
    expect(parseRoute("#loops=<b>")).toEqual({ view: "bots" });
  });

  test("a bot id is decoded, and a broken escape does not throw", () => {
    expect(parseRoute("#bot=TMF00_%E6%B8%AC%E8%A9%A6")).toEqual({ view: "bot", id: "TMF00_測試" });
    expect(parseRoute("#bot=100%")).toEqual({ view: "bot", id: "100%" });
  });
});

const market = (over: Partial<Market>): Market => ({
  session: null, closes_at: "", next_open: "", degraded: false, shown: null, ...over,
});

describe("the session clock", () => {
  test.each<[Partial<Market>, string, string]>([
    [{ session: "DAY", closes_at: "13:45" }, "ok", "Day session · closes 13:45"],
    [{ session: "NIGHT", closes_at: "05:00" }, "ok", "Night session · closes 05:00"],
    [{ next_open: "2027-01-04 08:45" }, "off", "Closed · opens 01/04 08:45"],
    [{}, "off", "Market closed"],
    [{ degraded: true, session: "DAY" }, "warn", "Session clock unavailable (holiday calendar error)"],
  ])("%o", (over, tone, label) => {
    expect(marketStatus(en, market(over))).toEqual({ tone, label });
  });

  test.each<[Partial<Market>, string, number | null]>([
    [{ session: "DAY", closes_at: "13:45" }, "2026-12-29 08:45:00", 0],
    [{ session: "DAY", closes_at: "13:45" }, "2026-12-29 11:15:00", 0.5],
    [{ session: "NIGHT", closes_at: "05:00" }, "2026-12-29 22:00:00", 0.5],
    [{ session: "NIGHT", closes_at: "05:00" }, "2026-12-30 04:18:00", 0.95],
    [{}, "2026-12-29 14:00:00", null],
    [{ session: "DAY", closes_at: "" }, "2026-12-29 11:15:00", null],
  ])("progress of %o at %s", (over, now, want) => {
    const got = sessionProgress(market(over), now);
    if (want === null) expect(got).toBeNull();
    else expect(got).toBeCloseTo(want, 3);
  });
});

describe("running versions", () => {
  const fleet = {
    dashboard: { version: "2.19.59", commit: "e7103ed", started_at: "2026-12-31T15:26:00+08:00" },
  } as Fleet;
  const book = realBook({
    app_version: "v2.19.58", git_commit: "abc1234", capital_api_version: "2.13.57_x64",
  });

  test("the footer line matches the current page's wording", () => {
    expect(runtimeText(en, fleet, book)).toBe(
      "Dashboard v2.19.59 · e7103ed · started 12-31 15:26 · Portfolio v2.19.58 · abc1234 ｜ Capital API 2.13.57 x64",
    );
    expect(runtimeText(zh, fleet, null)).toBe("儀表板 v2.19.59 · e7103ed · 12-31 15:26 啟動");
  });

  test("they differ by version, or by commit when both are known", () => {
    expect(versionsDiffer(fleet, book)).toBe(true);
    expect(versionsDiffer(fleet, { ...book, app_version: "2.19.59" })).toBe(true);
    expect(versionsDiffer(fleet, { ...book, app_version: "2.19.59", git_commit: "" })).toBe(false);
    expect(versionsDiffer(fleet, { available: false })).toBe(false);
    expect(versionsDiffer(fleet, null)).toBe(false);
  });
});

describe("colours", () => {
  const css = readFileSync("src/styles/tokens.css", "utf8");
  const palette = (selector: string) => {
    const body = css.slice(css.indexOf(`${selector} {`)).split("}")[0]!;
    return Object.fromEntries(
      [...body.matchAll(/--([\w-]+): (#[0-9a-f]{6})/g)].map((m) => [m[1]!, m[2]!]),
    );
  };
  const light = (hex: string) =>
    [1, 3, 5]
      .map((i) => Number.parseInt(hex.slice(i, i + 2), 16) / 255)
      .map((c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4))
      .reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i]!, 0);
  const contrast = (a: string, b: string) => {
    const [hi, lo] = [light(a), light(b)].sort((x, y) => y - x) as [number, number];
    return (hi + 0.05) / (lo + 0.05);
  };

  test.each([":root", ':root[data-theme="light"]'])("%s text reads on every layer", (selector) => {
    const colour = palette(selector);
    for (const layer of ["ground", "layer", "raised"])
      for (const ink of ["ink", "ink-soft", "action", "up", "down", "warn", "bad"])
        expect(contrast(colour[ink]!, colour[layer]!), `${ink} on ${layer}`).toBeGreaterThanOrEqual(4.5);
    expect(contrast(colour["on-action"]!, colour.action!)).toBeGreaterThanOrEqual(4.5);
  });
});
