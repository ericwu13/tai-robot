import { expect, test } from "@playwright/test";
import { choose, cutOff, pieces, problems, tooSmallToTap } from "./helpers";

const rows = ".workflows tbody tr";

for (const [lang, theme] of [["zh", "dark"], ["en", "light"]] as const)
  test(`the workflows, ${lang} ${theme}`, async ({ page }, info) => {
    const outside = await cutOff(page);
    await choose(page, lang, theme);
    await page.goto("/app#workflows");
    await expect(page.locator(rows)).toHaveCount(5);
    expect(await problems(page)).toEqual([]);
    if (info.project.name === "phone") expect(await tooSmallToTap(page)).toEqual([]);
    expect(outside).toEqual([]);
    await page.screenshot({ path: info.outputPath(`workflows-${lang}-${theme}.png`), fullPage: true });
  });

test("no width makes the workflows scroll sideways", async ({ page }, info) => {
  test.skip(info.project.name === "phone");
  await choose(page, "en", "dark");
  await page.goto("/app#workflows");
  await expect(page.locator(rows)).toHaveCount(5);
  for (const width of [320, 430, 600, 761, 820, 1000, 1121, 1180]) {
    await page.setViewportSize({ width, height: 900 });
    expect(await page.evaluate("document.documentElement.scrollWidth - innerWidth"), `${width}`).toBe(0);
  }
});

for (const lang of ["zh", "en"])
  test(`the workflows say what the current page says, ${lang}`, async ({ page, context }, info) => {
    test.skip(info.project.name === "phone", "the text is the same at every width");
    await choose(page, lang, "dark");
    const current = await context.newPage();
    await choose(current, lang, "dark");
    // The current page counts to the next run on the browser's clock, this one on the server's.
    await expect(async () => {
      const reply = page.waitForResponse(/api\/workflows/);
      await page.goto("/app#workflows");
      await page.reload();
      await current.clock.setFixedTime((await (await reply).json()).now);
      await current.goto("/legacy#workflows");
      await current.reload();
      await expect(page.locator(rows)).toHaveCount(5);
      await expect(current.locator("#wf tbody tr")).toHaveCount(5);
      const [ours, theirs] = [await pieces(page, "main"), await pieces(current, "#wf-view")];
      expect(theirs.found.length).toBeGreaterThan(40);
      const said = [ours.whole, ...ours.found].join("|");
      expect(theirs.found.filter((t) => !said.includes(t))).toEqual([]);
      const cells = (on: typeof page, selector: string) =>
        on.locator(selector).evaluateAll((all) =>
          all.map((row) => [...row.children].map((c) => c.textContent!.replace(/[\s⚠]/g, ""))),
        );
      expect(await cells(page, rows)).toEqual(await cells(current, "#wf tbody tr"));
    }).toPass({ timeout: 20_000 });
  });
