import AxeBuilder from "@axe-core/playwright";
import type { Page } from "@playwright/test";

/** Cuts every request that leaves the dashboard, and lists the attempts. */
export async function cutOff(page: Page): Promise<string[]> {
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

/** Opens the page with these choices already made. */
export const choose = (page: Page, lang: string, theme: string, more: Record<string, string> = {}) =>
  page.addInitScript(
    (choices) => {
      for (const [key, value] of Object.entries(choices)) localStorage.setItem(key, value);
    },
    { dashboardLang: lang, dashboardTheme: theme, ...more },
  );

/** What axe finds, and whether the page scrolls sideways. */
export async function problems(page: Page): Promise<string[]> {
  const { violations } = await new AxeBuilder({ page }).analyze();
  const found = violations.map((v) => `${v.id}: ${v.nodes[0]?.html}`);
  const wide = await page.evaluate<number>("document.documentElement.scrollWidth - innerWidth");
  return wide > 0 ? [...found, `${wide} px too wide`] : found;
}

/** Everything to tap that is less than 44 px high. */
export const tooSmallToTap = (page: Page) =>
  page.locator("a, button, select, summary, .seg label, .check").evaluateAll((targets) =>
    targets
      .filter((t) => t.getBoundingClientRect().height < 44)
      .map((t) => `${t.textContent} ${t.getBoundingClientRect().height}`),
  );
