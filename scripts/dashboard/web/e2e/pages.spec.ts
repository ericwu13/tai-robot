import AxeBuilder from "@axe-core/playwright";
import { expect, type Page, test } from "@playwright/test";

/** Cuts every request that leaves the dashboard, and lists the attempts. */
async function cutOff(page: Page): Promise<string[]> {
  const outside: string[] = [];
  await page.route(
    (url) => url.host !== "127.0.0.1:8799",
    (route) => {
      outside.push(route.request().url());
      return route.abort();
    },
  );
  return outside;
}

test("the current page draws its charts without the internet", async ({ page }, info) => {
  const outside = await cutOff(page);
  await page.goto("/legacy#bot=TMF00_alpha");
  await expect(page.locator("#d-chart canvas").first()).toBeVisible();
  expect(await page.evaluate("LightweightCharts.version()")).toBe("4.1.3");
  expect(outside).toEqual([]);
  await page.screenshot({ path: info.outputPath("current-page.png") });
});

for (const [lang, link] of [
  ["en", "Open the current dashboard"],
  ["zh", "開啟現有的 dashboard"],
] as const) {
  test(`the new page works in ${lang}`, async ({ page }, info) => {
    const outside = await cutOff(page);
    await page.addInitScript((value) => localStorage.setItem("dashboardLang", value), lang);
    await page.goto("/app");
    await expect(page.locator(".server .num")).toHaveText(/^\d+\.\d+\.\d+/);

    const wide = await page.evaluate("document.documentElement.scrollWidth - innerWidth");
    expect(wide).toBeLessThanOrEqual(0);
    const { violations } = await new AxeBuilder({ page }).analyze();
    expect(violations.map((v) => `${v.id}: ${v.help}`)).toEqual([]);
    await page.screenshot({ path: info.outputPath(`app-${lang}.png`) });

    await page.getByRole("link", { name: link }).click();
    await expect(page.locator("#fleet tbody tr").first()).toBeVisible();
    expect(outside).toEqual([]);
  });
}
