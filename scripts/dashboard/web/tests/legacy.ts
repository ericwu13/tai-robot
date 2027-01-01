import { readFileSync } from "node:fs";

/** The current page, which the app is held against until it is removed. */
const page = readFileSync("../static/index.html", "utf8").replaceAll("\r", "");

const cut = (pattern: RegExp) => pattern.exec(page)![0];

/** One of its functions, on one line or closed by a brace of its own. */
export const legacyFunction = (name: string, needs: string[] = []) =>
  new Function(
    `${[...needs, name].map((one) => cut(new RegExp(`\\nfunction ${one}\\((?:.*|[\\s\\S]*?\\n)\\}\\n`))).join("")}; return ${name}`,
  )();

/** One of its page object's methods, on an object of the test's own. */
export const legacyMethod = (name: string) =>
  new Function(`return ({${cut(new RegExp(`\\n  ${name}\\([\\s\\S]*?\\n  \\},\\n`))}})`)()[name];

/** What it says in a language, by its own names. */
export function legacyWords(lang: "zh" | "en"): Record<string, string> {
  const from = page.indexOf(`\n  ${lang}: {`) + `\n  ${lang}: `.length;
  return new Function(`return ${page.slice(from, page.indexOf("\n  }", from) + 4)}`)();
}
