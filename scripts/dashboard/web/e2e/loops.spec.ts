import { expect, type Page, test } from "@playwright/test";
import { choose, cutOff, pieces, problems, tooSmallToTap } from "./helpers";

async function open(page: Page, hash = "#loops", lang = "en", theme = "dark", more: Record<string, string> = {}) {
  await choose(page, lang, theme, more);
  await page.goto(`/app${hash}`);
  await expect(page.locator(".map .box")).toHaveCount(28);
}
const box = (page: Page, id: string) => page.locator(`.box[data-node="${id}"]`);
const title = (page: Page) => page.locator(".bar h2");

for (const [lang, theme] of [["zh", "dark"], ["en", "light"], ["zh", "light"], ["en", "dark"]] as const)
  test(`the loops, ${lang} ${theme}`, async ({ page }, info) => {
    const outside = await cutOff(page);
    const errors: string[] = [];
    page.on("pageerror", (e) => errors.push(e.message));
    await open(page, "#loops", lang, theme);
    expect(await problems(page)).toEqual([]);
    await page.locator(".critical button").nth(1).click();
    await expect(page.locator(".steps tbody tr")).toHaveCount(8);
    // Its boxes fade for a moment; what is measured is where they end.
    await expect.poll(() => box(page, "articles").evaluate((e) => getComputedStyle(e).opacity)).toBe("0.55");
    expect(await problems(page), "with a loop").toEqual([]);
    if (info.project.name === "phone") expect(await tooSmallToTap(page)).toEqual([]);
    expect(outside).toEqual([]);
    expect(errors).toEqual([]);
    await page.screenshot({ path: info.outputPath(`loops-${lang}-${theme}.png`), fullPage: true });
  });

test("only the map scrolls sideways, at every width", async ({ page }, info) => {
  test.skip(info.project.name === "phone");
  await open(page, "#loops=evolution");
  for (const width of [320, 430, 600, 761, 1000, 1121, 1359, 1360]) {
    await page.setViewportSize({ width, height: 900 });
    expect(await page.evaluate("document.documentElement.scrollWidth - innerWidth"), `${width}`).toBe(0);
  }
});

for (const lang of ["zh", "en"])
  test(`the loops are those of the current page, ${lang}`, async ({ page, context }, info) => {
    test.skip(info.project.name === "phone", "the map is the same at every width");
    await open(page, "#loops", lang);
    const current = await context.newPage();
    await choose(current, lang, "dark");
    await current.goto("/legacy#loops");
    await expect(current.locator("#lp-map .lp-n")).toHaveCount(28);

    // The ages run on between the two replies.
    const still = (text: string) => text.replace(/\d+(?=(s|m|秒|分鐘)(ago|前))/g, "#");
    const [ours, theirs] = [await pieces(page, "main"), await pieces(current, "#lp-view")];
    expect(theirs.found.length).toBeGreaterThan(80);
    const said = still([ours.whole, ...ours.found].join("|"));
    expect(theirs.found.map(still).filter((t) => !said.includes(t))).toEqual([]);

    /** Where every line runs and what it says, and every box. */
    const map = (on: Page, hits: string, boxes: string) =>
      on.evaluate(
        ([hits, boxes]) => ({
          lines: [...document.querySelectorAll(hits!)].map((e) => [e.getAttribute("d"), e.textContent]),
          boxes: [...document.querySelectorAll(boxes!)].map((e) => {
            const rect = e.querySelector("rect")!;
            const [, x = 0, y = 0] = /translate\((\S+) (\S+)\)/.exec(e.getAttribute("transform") ?? "") ?? [];
            const at = ([side, by]: [string, unknown]) => Number(rect.getAttribute(side)) + Number(by);
            return [e.querySelector(".name, .label")!.textContent, at(["x", x]), at(["y", y])];
          }),
        }),
        [hits, boxes],
      );
    const drawn = await map(page, ".map .hit", ".box");
    expect(drawn.lines).toHaveLength(41);
    expect(drawn).toEqual(await map(current, ".lp-hit", ".lp-n"));

    /** Each loop in turn: what is said of it, its steps, and the whole round of its dot. */
    const rounds = (on: Page, at: Record<"list" | "said" | "steps" | "dot" | "mark", string>) =>
      on.evaluate(async (at) => {
        const words = (e: Element) => e.textContent!.replace(/\s/g, "");
        const run = (selector: string) =>
          [...document.querySelectorAll(selector)].flatMap((e) => e.getAnimations()).filter((a) => a.constructor === Animation).map(({ effect }) => [
            Math.round(Number(effect!.getTiming().duration)),
            (effect as KeyframeEffect).getKeyframes().map((k) => [
              String(k.transform).replace(/-?\d+\.\d+/g, (n) => Number(n).toFixed(1)), k.opacity ?? "", k.offset!.toFixed(5),
            ]),
          ]);
        const all = [];
        for (const one of document.querySelectorAll<HTMLElement>(at.list)) {
          one.click();
          for (let i = 0; i < 2; i++) await new Promise(requestAnimationFrame);
          all.push({
            said: words(document.querySelector(at.said)!),
            steps: [...document.querySelectorAll(at.steps)].map((row) => [...row.children].map(words)),
            dot: run(at.dot),
            mark: run(at.mark),
          });
        }
        return all;
      }, at);
    const flat = (all: unknown) => JSON.parse(still(JSON.stringify(all)));
    const mine = await rounds(page, {
      list: ".every button", said: ".bar [role=status]", steps: ".steps tbody tr", dot: ".dot", mark: ".lit .break",
    });
    expect(mine).toHaveLength(14);
    expect(mine.every((one) => one.dot.length === 1)).toBe(true);
    expect(mine.filter((one) => one.mark.length)).toHaveLength(6);
    expect(flat(mine)).toEqual(
      flat(
        await rounds(current, {
          list: "#lp-list button", said: "#lp-sel .say", steps: ".lp-steps tbody tr", dot: ".lp-dot", mark: ".lp-mark > g",
        }),
      ),
    );
  });

test("a box, a line and the empty map answer a click", async ({ page }, info) => {
  test.skip(info.project.name === "phone");
  await open(page);
  await box(page, "halt").click();
  await expect(title(page)).toHaveText("Trading halt");
  await expect(page).toHaveURL(/#loops=halt$/);
  // Through the middle of a line that only one loop takes.
  await page.locator('.line[data-edge="forward>memory"] .hit').evaluate((e) => {
    const path = e as SVGPathElement;
    const at = path.getPointAtLength(path.getTotalLength() / 2).matrixTransform(path.getScreenCTM()!);
    document.body.dataset.at = `${at.x} ${at.y}`;
  });
  const [x, y] = (await page.locator("body").getAttribute("data-at"))!.split(" ").map(Number);
  await page.mouse.click(x!, y! + 6);
  await expect(title(page)).toHaveText("Evolution memory");
  await expect(page.locator(".steps tr[data-on]")).toContainText("Forward check → Evolution memory");
  const map = (await page.locator(".scroller").boundingBox())!;
  await page.mouse.click(map.x + 12, map.y + map.height - 20);
  await expect(page.locator(".bar")).toHaveCount(0);
  await expect(page).toHaveURL(/#loops$/);
});

test("the map works from the keyboard", async ({ page }, info) => {
  test.skip(info.project.name === "phone");
  await open(page);
  await page.locator(".critical button").last().focus();
  await page.keyboard.press("Tab");
  await expect(box(page, "articles")).toBeFocused();
  await page.keyboard.press("ArrowRight");
  await page.keyboard.press("ArrowDown");
  await expect(box(page, "risk_off")).toBeFocused();
  // The ring that shows where the focus is.
  await expect(box(page, "risk_off").locator("rect")).toHaveCSS("stroke-width", "3.5px");
  await page.keyboard.press("Enter");
  await expect(title(page)).toHaveText("News stop signal");
  await expect(box(page, "risk_off")).toBeFocused();
  // Out of the map in one step, back into it at the same box.
  await page.keyboard.press("Tab");
  await expect(page.locator(".bar button").first()).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  await expect(box(page, "risk_off")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(page.locator(".bar")).toHaveCount(0);
});

test("a refresh does not start the dot over, and a pause lasts", async ({ page }) => {
  await open(page, "#loops=evolution");
  const time = () => page.locator(".dot").evaluate((e) => Number(e.getAnimations()[0]!.currentTime));
  await page.locator(".dot").evaluate((e) => Object.assign(window, { first: e.getAnimations()[0] }));
  await expect.poll(time).toBeGreaterThan(300);
  const reply = page.waitForResponse(/api\/loops/);
  await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))");
  await (await reply).finished();
  await page.waitForTimeout(100);
  expect(await page.locator(".dot").evaluate((e) => e.getAnimations()[0] === (window as never)["first"])).toBe(true);
  expect(await time()).toBeGreaterThan(300);

  const state = () => page.locator(".dot").evaluate((e) => e.getAnimations()[0]!.playState);
  await page.getByRole("button", { name: "Pause animation" }).click();
  expect(await state()).toBe("paused");
  await page.reload();
  await expect(page.getByRole("button", { name: "Play animation" })).toBeVisible();
  await expect.poll(state).toBe("paused");
  await page.getByRole("button", { name: "Play animation" }).click();
  await expect.poll(state).toBe("running");
});

test("nothing moves for people who asked for less motion", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await open(page, "#loops=news_score");
  await expect(page.locator(".dot")).toBeVisible();
  expect(await page.locator(".dot").evaluate((e) => e.getAnimations().length)).toBe(0);
  await expect(page.getByRole("button", { name: /animation/ })).toHaveCount(0);
});

test("on a phone the answer stays beside the map", async ({ page }, info) => {
  test.skip(info.project.name !== "phone");
  await open(page);
  const scroller = page.locator(".scroller");
  expect(await scroller.evaluate((e) => e.scrollWidth - e.clientWidth)).toBeGreaterThan(300);
  // From the list on top: the map comes up, at the step where the loop stops.
  await page.locator(".critical button").nth(1).tap();
  await expect(title(page)).toHaveText("News score");
  await expect(box(page, "fills")).toBeInViewport();
  await expect.poll(() => scroller.evaluate((e) => e.scrollLeft)).toBeGreaterThan(300);
  await expect(async () => {
    const [bar, nav, head] = await Promise.all(
      [".bar", "nav", "header"].map(async (part) => (await page.locator(part).boundingBox())!),
    );
    expect(bar!.y + bar!.height).toBeLessThanOrEqual(nav!.y);
    expect((await scroller.boundingBox())!.y).toBeGreaterThanOrEqual(head!.y + head!.height - 1);
  }).toPass({ timeout: 5000 });
  await page.screenshot({ path: info.outputPath("loops-phone.png") });
  // A shared step offers its loops, each big enough to tap.
  await page.getByRole("button", { name: "Clear selection" }).tap();
  await box(page, "fills").tap();
  await expect(page.locator(".also button").nth(3)).toBeVisible();
  expect(await tooSmallToTap(page)).toEqual([]);
});
