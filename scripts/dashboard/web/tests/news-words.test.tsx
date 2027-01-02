import { readFileSync } from "node:fs";
import { expect, test } from "vitest";
import { newsTexts } from "../src/i18n/news";

/** Both languages of the current page, as it ships them. */
function current(): Record<"zh" | "en", Set<string>> {
  const page = readFileSync("../static/index.html", "utf8").replaceAll("\r", "");
  const block = (lang: string) => {
    const from = page.indexOf(`\n  ${lang}: {`) + `\n  ${lang}: `.length;
    const code = page.slice(from, page.indexOf("\n  }", from) + 4);
    return new Set(Object.values<string>(new Function(`return ${code}`)()));
  };
  return { zh: block("zh"), en: block("en") };
}

/** Every fixed wording, by where it is. */
function fixed(node: unknown, path = ""): [string, string][] {
  if (typeof node === "string") return [[path, node]];
  if (!node || typeof node !== "object") return [];
  return Object.entries(node).flatMap(([key, value]) => fixed(value, path ? `${path}.${key}` : key));
}

/** What this page says and the current one does not: loading and failures, which
    the current page leaves blank, and names for what had only a picture. */
const OURS = [
  "stale", "failed", "bias.view", "bias.advisoryTip", "mood.symbol", "mood.loading", "mood.failed",
  "mood.label", "list.failed", "flows.symbol", "flows.loading", "flows.failed", "bot.high",
  // Tones, not words.
  "flows.verdicts.agree_in.2", "flows.verdicts.agree_out.2", "flows.verdicts.diverge.2",
];

test.each(["zh", "en"] as const)("the news is worded as on the current page, %s", (lang) => {
  const theirs = [...current()[lang]].join("\n");
  const ours = fixed(newsTexts[lang]);
  expect(ours.length).toBeGreaterThan(150);
  expect(ours.filter(([path, word]) => !OURS.includes(path) && !theirs.includes(word))).toEqual([]);
});
