import { expect, type Page, test } from "@playwright/test";
import { choose, problems, tooSmallToTap } from "./helpers";

// What the other files do not cover at 390 px: smaller and turned phones, text
// enlarged in the browser, and what a mouse finds by hovering.

test.skip(({ viewport }) => viewport!.width > 500, "phones only");
test.use({ isMobile: true });

/** Every page, and what shows that it is there. */
const PAGES = {
  "#": ".bots tbody tr",
  "#bot=TMF00_alpha": ".trades tbody tr",
  "#news": ".tonight tbody tr",
  "#bot=TMF00_delta": ".trades tbody tr",
  "#workflows": ".workflows tbody tr",
  "#loops=broker_check": ".steps tbody tr",
};
const NOTCH = 59;
const PHONES = {
  "the smallest phone": { width: 320, height: 568 },
  "enlarged text": { width: 390, height: 844, text: 24 },
  "a phone on its side": { width: 844, height: 390, notch: NOTCH },
};

/** English words broken in two, and text beyond the screen or under the camera.
    A name such as BbandSmaShort is no word: where it is too long, it may break. */
const badText = (page: Page, notch: number) =>
  page.locator("#app").evaluate((app, notch) => {
    const found: string[] = [];
    const walk = document.createTreeWalker(app, NodeFilter.SHOW_TEXT);
    while (walk.nextNode()) {
      const node = walk.currentNode as Text;
      const parent = node.parentElement!;
      // The map scrolls on its own; code and paths may break anywhere.
      if (!parent.checkVisibility() || parent.closest(".sr, .scroller, .plot, pre, code, svg")) continue;
      const mono = getComputedStyle(parent).fontFamily.includes("monospace");
      for (const word of node.data.matchAll(/\S+/g)) {
        const range = document.createRange();
        range.setStart(node, word.index);
        range.setEnd(node, word.index + word[0].length);
        const boxes = [...range.getClientRects()].filter((box) => box.width);
        if (boxes.some((box) => box.left < notch - 1 || box.right > innerWidth - notch + 1))
          found.push(`outside: ${word[0]}`);
        if (!mono && /^[A-Z]?[a-z]+$/.test(word[0]) && boxes.length > 1) found.push(`broken: ${word[0]}`);
      }
    }
    return found;
  }, notch);

for (const [name, { width, height, ...more }] of Object.entries(PHONES))
  test(`every page fits ${name}`, async ({ page }, info) => {
    const { text, notch = 0 } = { text: undefined, ...more } as { text?: number; notch?: number };
    await page.setViewportSize({ width, height });
    const browser = await page.context().newCDPSession(page);
    if (text) await browser.send("Page.setFontSizes", { fontSizes: { standard: text } });
    if (notch)
      await browser.send("Emulation.setSafeAreaInsetsOverride", { insets: { left: notch, right: notch } });
    await choose(page, "en", "dark", { bookOpen: "1" });
    for (const [hash, ready] of Object.entries(PAGES)) {
      await page.goto(`/app${hash}`);
      await expect(page.locator(ready).first()).toBeVisible();
      expect({
        hash,
        problems: await problems(page),
        small: await tooSmallToTap(page),
        text: await badText(page, notch),
        // Safari zooms the page into a field with smaller text.
        fields: await page
          .locator("select")
          .evaluateAll((all) => all.filter((e) => Number.parseFloat(getComputedStyle(e).fontSize) < 16).length),
      }).toEqual({ hash, problems: [], small: [], text: [], fields: 0 });
      await page.screenshot({ path: info.outputPath(`${hash.replace(/\W/g, "") || "bots"}.png`), fullPage: true });
    }
  });

test("the header leaves a phone on its side to the figures", async ({ page }) => {
  const top = () => page.locator("header").evaluate((e) => e.getBoundingClientRect().top);
  await page.goto("/app");
  await expect(page.locator(".bots tbody tr").first()).toBeVisible();
  await page.evaluate("scrollTo(0, 300)");
  expect(await top()).toBe(0);
  await page.setViewportSize({ width: 844, height: 390 });
  await page.evaluate("scrollTo(0, 300)");
  await expect.poll(top).toBe(-300);
});

test("a tap shows what a mouse finds by hovering, until the next tap", async ({ page }) => {
  await choose(page, "en", "dark");
  await page.goto("/app#bot=TMF00_alpha");
  const tip = page.locator(".tip");
  const figure = page.locator(".cells [title]").first();
  await expect(tip).toBeHidden();
  await figure.tap();
  await expect(tip).toBeVisible();
  expect(await tip.textContent()).toBe(await figure.getAttribute("title"));
  // Above the views at the bottom, so the next tap can still reach them.
  const [box, nav] = [(await tip.boundingBox())!, (await page.locator("nav").boundingBox())!];
  expect(box.x).toBeGreaterThanOrEqual(0);
  expect(box.x + box.width).toBeLessThanOrEqual(390);
  expect(box.y + box.height).toBeLessThanOrEqual(nav.y);
  await page.locator("h1").tap();
  await expect(tip).toBeHidden();
  await figure.tap();
  await page.locator("nav a").nth(1).tap();
  await expect(tip).toBeHidden();
  expect(page.url()).toContain("#news");
});
