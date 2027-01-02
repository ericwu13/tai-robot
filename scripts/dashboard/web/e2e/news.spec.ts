import { expect, type Page, test } from "@playwright/test";
import { choose, cutOff, hasColour, problems, swipeUp, tooSmallToTap } from "./helpers";

async function open(page: Page, lang = "en", theme = "dark", more: Record<string, string> = {}) {
  await choose(page, lang, theme, more);
  await page.goto("/app#news");
  await expect(page.locator(".mood canvas").first()).toBeVisible();
  await expect(page.locator(".flows canvas").first()).toBeVisible();
  await expect(page.locator(".articles")).toBeVisible();
}

/** Every list and table that is folded at first. */
async function unfold(page: Page) {
  for (const folded of await page.locator("main details > summary").all()) await folded.click();
  await expect(page.locator(".articles .headline").first()).toBeVisible();
}

for (const [lang, theme] of [["zh", "dark"], ["en", "light"], ["zh", "light"], ["en", "dark"]] as const)
  test(`the news, ${lang} ${theme}`, async ({ page }, info) => {
    const outside = await cutOff(page);
    const errors: string[] = [];
    const sent: string[] = [];
    page.on("pageerror", (e) => errors.push(e.message));
    page.on("request", (r) => sent.push(`${r.method()} ${new URL(r.url()).pathname}`));
    await open(page, lang, theme);
    expect(await problems(page)).toEqual([]);
    await unfold(page);
    expect(await problems(page), "unfolded").toEqual([]);
    if (info.project.name === "phone") expect(await tooSmallToTap(page)).toEqual([]);
    expect(outside).toEqual([]);
    expect(errors).toEqual([]);
    // It reads; it never controls a bot.
    expect(sent.filter((r) => !r.startsWith("GET ") || r.includes("control"))).toEqual([]);
    await page.screenshot({ path: info.outputPath(`news-${lang}-${theme}.png`), fullPage: true });
  });

test("nothing sticks out at the widths in between", async ({ page }, info) => {
  test.skip(info.project.name === "phone");
  await open(page);
  await unfold(page);
  // Every system has its own font; the second one is as wide as they come.
  for (const font of ["system-ui", "Verdana, 'DejaVu Sans'"]) {
    await page.addStyleTag({ content: `:root { --font: ${font} }` });
    for (const width of [320, 430, 600, 761, 820, 1000, 1101, 1121, 1180]) {
      await page.setViewportSize({ width, height: 900 });
      expect(await page.evaluate("document.documentElement.scrollWidth - innerWidth"), `${width}, ${font}`).toBe(0);
    }
  }
});

for (const lang of ["zh", "en"])
  test(`says everything the current page says, ${lang}`, async ({ page, context }, info) => {
    test.skip(info.project.name === "phone", "the text is the same at every width");
    const all = { newsShowNeutral: "1" };
    await open(page, lang, "dark", all);
    const current = await context.newPage();
    await choose(current, lang, "dark", all);
    await current.goto("/legacy#news");
    await expect(current.locator("#n-votes tbody tr").first()).toBeVisible();
    await expect(current.locator("#c-body canvas").first()).toBeVisible();
    await unfold(page);
    await page.locator(".by-date .more").click();
    await current.evaluate(() => {
      for (const details of document.querySelectorAll("details")) details.open = true;
    });
    await expect(current.locator("#n-table tbody tr").nth(5)).toBeVisible();

    /** Every piece of text and of every tooltip, without spaces, case and signs
        that only decorate. */
    const pieces = (page: Page, root: string) =>
      page.locator(root).evaluate((view) => {
        const clean = (text: string) =>
          text.replace(/[▶▼▲●■→⚠・·,，、;；:：。.\s\ufe0f()（）|]/gu, "").toLowerCase();
        const found: string[] = [];
        for (const e of [view, ...view.querySelectorAll<HTMLElement>("*")] as HTMLElement[]) {
          if (!e.checkVisibility() || e.closest(".plot, .chart, .cchart")) continue;
          found.push(...e.title.split(/\n|・| · /));
          found.push([...e.childNodes].map((n) => (n.nodeType === 3 ? n.textContent : "")).join(""));
        }
        return { found: [...new Set(found.map(clean))].filter(Boolean), whole: clean(view.textContent!) };
      }, undefined);
    const [ours, theirs] = [await pieces(page, "main"), await pieces(current, "#news-view")];
    expect(theirs.found.length).toBeGreaterThan(300);
    const said = [ours.whole, ...ours.found].join("|");
    // What is worded differently, or stands in two places here.
    const known = [
      /^(僅供參考回測中|advisoryonlyinbacktests)/, /^(外資期貨口|foreignfutureslots)$/,
      /^soxx(價|price)/, /fetch_failed$/, /lastbar1700/, /^12\/29$/,
      // "1 news feeds", "1 symbols".
      /^1newsfeedscould/, /for1symbols$/,
    ];
    expect(theirs.found.filter((t) => !said.includes(t) && !known.some((k) => k.test(t)))).toEqual([]);

    /** Each row's cells, in any order: the columns here stand in another one. */
    const rows = (page: Page, selector: string) =>
      page.locator(selector).evaluateAll((all) =>
        all.map((row) =>
          [...row.children].map((c) => c.textContent!.replace(/\s/g, "")).filter(Boolean).sort().join("|"),
        ),
      );
    const days = await rows(current, "#c-table tbody tr");
    expect(days.length).toBeGreaterThan(50);
    expect(await rows(page, ".by-date tbody tr")).toEqual(days);
    const votes = async (page: Page, table: string) =>
      (await page.locator(`${table} tbody tr`).evaluateAll((all) =>
        all.map((row) => [0, 2, 3].map((i) => row.children[i]!.textContent!.trim())),
      ));
    expect(await votes(page, ".tonight")).toEqual(await votes(current, "#n-votes"));
    const titles = (page: Page, selector: string) => page.locator(selector).allTextContents();
    expect(await titles(page, ".articles .headline > a")).toEqual(await titles(current, "#n-table tbody a"));
  });

test("the charts of a group move together", async ({ page }, info) => {
  test.skip(info.project.name === "phone");
  await open(page);
  for (const [group, line] of [[".mood", 0], [".flows", 3]] as const) {
    const plots = page.locator(`${group} .plot`);
    const read = page.locator(`${group} .read`).nth(line);
    await plots.first().evaluate((e) => e.scrollIntoView({ block: "center" }));
    const at = async (chart: number, x: number) => {
      const box = (await plots.nth(chart).boundingBox())!;
      await page.mouse.move(box.x + x, box.y + 60);
      await page.waitForTimeout(80);
      return read.textContent();
    };
    const count = await plots.count();
    const same = async () => {
      const seen = new Set<string | null>();
      for (let i = 0; i < count; i++) seen.add(await at(i, 300));
      expect([...seen], group).toHaveLength(1);
      return [...seen][0];
    };
    const before = await same();
    const box = (await plots.nth(1).boundingBox())!;
    await page.mouse.move(box.x + 200, box.y + 60);
    await page.mouse.down();
    await page.mouse.move(box.x + 600, box.y + 60, { steps: 6 });
    await page.mouse.up();
    await page.waitForTimeout(300);
    expect(await same(), `${group} after a drag`).not.toBe(before);
  }
});

test("the charts follow the theme", async ({ page }, info) => {
  test.skip(info.project.name === "phone");
  await open(page);
  const [dark, light] = ["#f7808a", "#b3262f"];
  for (const group of [".mood canvas", ".flows canvas"])
    await expect.poll(() => hasColour(page, group, dark)).toBe(true);
  await page.getByText("Light", { exact: true }).locator("..").click();
  for (const group of [".mood canvas", ".flows canvas"]) {
    await expect.poll(() => hasColour(page, group, light)).toBe(true);
    expect(await hasColour(page, group, dark)).toBe(false);
  }
});

test("a finger moving over a chart scrolls the page", async ({ page }, info) => {
  test.skip(info.project.name !== "phone");
  await open(page);
  await swipeUp(page, ".mood .plot");
  await swipeUp(page, ".flows .plot");
});

test("the article list filters on the server and remembers what was seen", async ({ page }) => {
  await open(page, "en", "dark", { newsSeenScoredAt: "2026-12-29T21:30:00+08:00" });
  await page.locator(".articles > summary").click();
  await expect(page.locator(".articles .fresh").first()).toBeVisible();
  const marked = await page.locator(".articles .fresh").count();
  expect(marked).toBeLessThan(await page.locator(".headline").count());
  await page.getByLabel("Score").selectOption({ label: "Strongly bearish (≤ −0.7)" });
  await expect(page.locator(".articles h2")).toContainText("/");
  const scores = await page.locator(".articles td.score").allTextContents();
  expect(scores.length).toBeGreaterThan(0);
  for (const score of scores) expect(Number.parseFloat(score)).toBeLessThanOrEqual(-0.7);
});
