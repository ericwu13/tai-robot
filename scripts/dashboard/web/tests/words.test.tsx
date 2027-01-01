import { expect, test } from "vitest";
import { loopsTexts } from "../src/i18n/loops";
import { newsTexts } from "../src/i18n/news";
import { workflowsTexts } from "../src/i18n/workflows";
import { legacyWords } from "./legacy";

/** Every fixed wording, by where it is. */
function fixed(node: unknown, path = ""): [string, string][] {
  if (typeof node === "string") return [[path, node.replace(/[:：]$/, "")]];
  if (!node || typeof node !== "object") return [];
  return Object.entries(node).flatMap(([key, value]) => fixed(value, path ? `${path}.${key}` : key));
}

/** What a view says and the current page does not: loading and failures, which
    the current page leaves blank, and names for what had only a picture. */
const views = {
  news: {
    texts: newsTexts,
    atLeast: 150,
    ours: [
      "stale", "failed", "bias.view", "bias.advisoryTip", "mood.symbol", "mood.loading", "mood.failed",
      "mood.label", "list.failed", "flows.symbol", "flows.loading", "flows.failed", "bot.high",
      // Tones, not words.
      "flows.verdicts.agree_in.2", "flows.verdicts.agree_out.2", "flows.verdicts.diverge.2",
    ],
  },
  workflows: { texts: workflowsTexts, atLeast: 15, ours: ["stale", "failed"] },
  loops: { texts: loopsTexts, atLeast: 20, ours: ["stale", "failed"] },
};

test.each(
  (["zh", "en"] as const).flatMap((lang) =>
    (["news", "workflows", "loops"] as const).map((view) => [view, lang] as const),
  ),
)("%s is worded as on the current page, %s", (view, lang) => {
  const { texts, atLeast, ours } = views[view];
  const theirs = Object.values(legacyWords(lang)).join("\n");
  const words = fixed(texts[lang]);
  expect(words.length).toBeGreaterThan(atLeast);
  expect(words.filter(([path, word]) => !ours.includes(path) && !theirs.includes(word))).toEqual([]);
});
