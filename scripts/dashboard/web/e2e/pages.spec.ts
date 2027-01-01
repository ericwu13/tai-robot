import { expect, type Page, test } from "@playwright/test";
import { choose, cutOff, problems, tooSmallToTap } from "./helpers";

const market = (page: Page) => page.locator(".market:not(:text-is('Loading…'), :text-is('讀取中…'))");

test("the current page draws its charts without the internet", async ({ page }, info) => {
  const outside = await cutOff(page);
  await page.goto("/legacy#bot=TMF00_alpha");
  await expect(page.locator("#d-chart canvas").first()).toBeVisible();
  expect(await page.evaluate("LightweightCharts.version()")).toBe("4.1.3");
  expect(outside).toEqual([]);
  await page.screenshot({ path: info.outputPath("current-page.png") });
});

for (const lang of ["en", "zh"])
  for (const theme of ["dark", "light"])
    test(`every view, ${lang} ${theme}`, async ({ page }, info) => {
      const outside = await cutOff(page);
      await choose(page, lang, theme);
      await page.goto("/app");
      await expect(market(page)).toBeVisible();
      await expect(page.locator(".differ")).toBeVisible();

      for (const [i, hash] of ["#news", "#workflows", "#loops"].entries()) {
        const link = page.locator("nav a").nth(i + 1);
        await link.click();
        await expect(link).toHaveAttribute("aria-current", "page");
        await expect(page.locator("h2")).toHaveText((await link.textContent())!);
        await expect(page.locator(".action")).toHaveAttribute("href", `/legacy${hash}`);
      }
      expect(await problems(page)).toEqual([]);
      expect(outside).toEqual([]);
      await page.screenshot({ path: info.outputPath(`app-${lang}-${theme}.png`) });
    });

for (const lang of ["en", "zh"])
  test(`the shell says what the current page says, ${lang}`, async ({ page, context }) => {
    await choose(page, lang, "dark");
    const current = await context.newPage();
    await choose(current, lang, "dark");
    await Promise.all([page.goto("/app"), current.goto("/legacy")]);
    await expect(current.locator("#runtime")).not.toBeEmpty();
    await expect(page.locator(".differ")).toBeVisible();
    for (const [ours, theirs] of [
      ["h1", "h1"],
      ["nav a", "#nav button"],
      [".market", "#market"],
      [".differ", "#drift"],
      ["footer span:first-child", "#host"],
      ["footer span:last-child", "#runtime"],
    ] as const)
      expect(await page.locator(ours).allTextContents(), ours).toEqual(
        await current.locator(theirs).allTextContents(),
      );
  });

test("choices work from the keyboard and survive a reload", async ({ page }) => {
  await page.goto("/app");
  await page.getByRole("radio", { name: "Dark" }).focus();
  await page.keyboard.press("ArrowRight");
  await page.getByRole("radio", { name: "EN" }).focus();
  await page.keyboard.press("ArrowRight");
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await expect(page.getByRole("radio", { name: "中文" })).toBeChecked();
  await expect(page.locator("h1")).toHaveText("機器人監控");
});

test("an outage is announced, then cleared", async ({ page }, info) => {
  await page.goto("/app");
  await expect(market(page)).toBeVisible();
  await page.route("**/api/fleet", (route) => route.abort());
  await expect(page.getByRole("alert")).toBeVisible({ timeout: 8000 });
  await page.screenshot({ path: info.outputPath("offline.png") });
  await page.unroute("**/api/fleet");
  await expect(page.locator(".toast")).toHaveText("Connected again", { timeout: 8000 });
  await expect(page.getByRole("alert")).toHaveCount(0);
  await page.screenshot({ path: info.outputPath("back.png") });
});

test("everything to tap on a phone is at least 44 px high", async ({ page }, info) => {
  test.skip(info.project.name !== "phone");
  await page.goto("/app#news");
  await expect(page.locator(".action")).toBeVisible();
  expect(await tooSmallToTap(page)).toEqual([]);
});

test("the chosen mark slides over, unless motion is reduced", async ({ page }) => {
  await page.addInitScript(() => {
    const animate = Element.prototype.animate;
    Element.prototype.animate = function (...args) {
      document.body.dataset.slides = String(Number(document.body.dataset.slides ?? 0) + 1);
      return animate.apply(this, args);
    };
  });
  for (const [reducedMotion, slides] of [
    ["no-preference", "1"],
    ["reduce", null],
  ] as const) {
    await page.emulateMedia({ reducedMotion });
    await page.goto("/app");
    await page.reload();
    const link = page.locator("nav a").nth(2);
    await link.click();
    await expect(link).toHaveAttribute("aria-current", "page");
    expect(await page.locator("body").getAttribute("data-slides")).toBe(slides);
    await page.locator("nav a").first().click();
  }
});
