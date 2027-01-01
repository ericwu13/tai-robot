import AxeBuilder from "@axe-core/playwright";
import { expect, type Page } from "@playwright/test";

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

/** Whether anything in these canvases is drawn in exactly this `#rrggbb`. */
export const hasColour = (page: Page, canvases: string, colour: string) =>
  page.locator(canvases).evaluateAll((all, colour) => {
    const rgb = [1, 3, 5].map((i) => Number.parseInt(colour.slice(i, i + 2), 16));
    return (all as HTMLCanvasElement[]).some((canvas) => {
      const { data } = canvas
        .getContext("2d")!
        .getImageData(0, 0, canvas.width || 1, canvas.height || 1);
      for (let i = 0; i < data.length; i += 4)
        if (rgb.every((value, c) => data[i + c] === value)) return true;
      return false;
    });
  }, colour);

/** A finger that starts on a chart and moves up still scrolls the page. */
export async function swipeUp(page: Page, chart: string) {
  const plot = page.locator(chart).first();
  await plot.evaluate((e) => e.scrollIntoView({ block: "center" }));
  const from = await page.evaluate<number>("scrollY");
  const box = (await plot.boundingBox())!;
  const touch = await page.context().newCDPSession(page);
  const finger = (type: "touchStart" | "touchMove" | "touchEnd", y?: number) =>
    touch.send("Input.dispatchTouchEvent", {
      type,
      touchPoints: y === undefined ? [] : [{ x: box.x + 100, y }],
    });
  const y = box.y + box.height / 2;
  await finger("touchStart", y);
  for (let moved = 12; moved <= 144; moved += 12) await finger("touchMove", y - moved);
  await finger("touchEnd");
  await expect.poll(() => page.evaluate<number>("scrollY")).toBeGreaterThan(from + 50);
}
