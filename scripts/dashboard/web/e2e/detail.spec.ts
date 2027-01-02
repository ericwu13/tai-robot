import { expect, type Page, test } from "@playwright/test";
import { choose, cutOff, problems, tooSmallToTap } from "./helpers";

const candles = (page: Page) => page.locator(".candles canvas").first();

async function open(page: Page, id: string, lang = "en", theme = "dark") {
  await choose(page, lang, theme);
  await page.goto(`/app#bot=${id}`);
  await expect(candles(page)).toBeVisible();
  await expect(page.locator(".pnl-chart svg")).toBeVisible();
  await expect(page.locator(".by-trade canvas").first()).toBeVisible();
}

for (const [id, lang, theme] of [
  ["TMF00_alpha", "zh", "dark"],
  ["TMF00_delta", "en", "light"],
  ["TMF00_delta", "zh", "dark"],
  ["TMF00_bravo", "en", "light"],
] as const)
  test(`a bot, ${id} ${lang} ${theme}`, async ({ page }, info) => {
    const outside = await cutOff(page);
    const sent: string[] = [];
    page.on("request", (r) => sent.push(`${r.method()} ${new URL(r.url()).pathname}`));
    await open(page, id, lang, theme);
    const tabs = page.locator(".records .toolbar label");
    for (let i = (await tabs.count()) - 1; i >= 0; i--) {
      await tabs.nth(i).click();
      expect(await problems(page), `tab ${i}`).toEqual([]);
      if (info.project.name === "phone") expect(await tooSmallToTap(page), `tab ${i}`).toEqual([]);
    }
    expect(outside).toEqual([]);
    // It reads; it never controls a bot.
    expect(sent.filter((r) => !r.startsWith("GET ") || r.includes("control"))).toEqual([]);
    await page.screenshot({ path: info.outputPath(`${id}-${lang}-${theme}.png`), fullPage: true });
  });

test("headings in the trade list use the whole row", async ({ page }) => {
  await open(page, "TMF00_delta");
  const [heading, list] = [".trades .section th", ".trades"].map((s) => page.locator(s).first());
  const [inner, outer] = [(await heading!.boundingBox())!, (await list!.boundingBox())!];
  expect(inner.width).toBeGreaterThan(outer.width - 40);
});

test("nothing sticks out at the widths in between", async ({ page }, info) => {
  test.skip(info.project.name === "phone");
  await open(page, "TMF00_delta");
  const tabs = page.locator(".records .toolbar label");
  for (const width of [761, 820, 900, 1000, 1087, 1101, 1121, 1180]) {
    await page.setViewportSize({ width, height: 900 });
    for (let i = 0; i < (await tabs.count()); i++) {
      await tabs.nth(i).click();
      expect(
        await page.evaluate("document.documentElement.scrollWidth - innerWidth"),
        `${width}, tab ${i}`,
      ).toBe(0);
    }
  }
});

test.describe("says what the current page says", () => {
  test.skip(({ viewport }) => viewport!.width < 500, "the text is the same at every width");

  /** Every matching element that is shown, as text without spaces, case and
      signs that only decorate. */
  const read = (page: Page, selector: string) =>
    page.locator(selector).evaluateAll((found) => {
      const clean = (node: Element) => {
        const copy = node.cloneNode(true) as Element;
        for (const extra of copy.querySelectorAll(".lbl, .m-only, .held")) extra.remove();
        return copy.textContent!.replace(/[⚠🔒·・,，、;；。.\s\ufe0f()（）]/gu, "");
      };
      return found
        .map((e) =>
          (e.matches("tr") ? [...e.children] : [e])
            .filter((part) => part.checkVisibility())
            .map(clean)
            .join("|")
            .toLowerCase()
            // The current page also says "1 lots" and "1 fills".
            .replace(/(\d(?:lot|fill))s/g, "$1"),
        )
        .filter(Boolean);
    });

  for (const id of ["TMF00_alpha", "TMF00_bravo", "TMF00_delta", "TMF00_carol"])
    for (const lang of ["zh", "en"])
      test(`${id}, ${lang}`, async ({ page, context }) => {
        await open(page, id, lang);
        const current = await context.newPage();
        await choose(current, lang, "dark");
        await current.goto(`/legacy#bot=${id}`);
        await expect(current.locator("#d-trades tbody tr").first()).toBeVisible();
        const both = async (ours: string, theirs: string, name: string) =>
          expect(await read(page, ours), name).toEqual(await read(current, theirs));

        await both(".cells > div", "#d-tiles > *", "figures");
        const more = page.locator(".records .more");
        await expect(more).toBeVisible();
        await more.click();
        await both(".trades thead th", "#d-trades thead th:visible", "trade columns");
        await both(".trades tbody tr", "#d-trades tbody tr", "trades");

        const tabs = page.locator(".records .toolbar label");
        const show = (tab: string) => current.locator(`#d-tabs [data-tab="${tab}"]`).click();
        await tabs.nth(1).click();
        await show("decisions");
        await more.click();
        await both(".decisions thead th", "#d-decisions thead th", "decision columns");
        await both(".decisions tbody tr", "#d-decisions tbody tr", "decisions");
        await tabs.last().click();
        await show("log");
        await both(".records pre span", "#d-log span", "log");
        await both(".records .notes", "#d-logfile", "log file");

        if (id === "TMF00_delta") {
          await tabs.nth(2).click();
          await more.click();
          await both(".wide-table thead th", "#d-regime table thead th", "history columns");
          await both(".wide-table tbody tr", "#d-regime table tbody tr", "history");
          await both(".votes li", "#d-regime .vote-row", "votes");
          await both(".votes .breaker > *", "#d-regime .breaker > *", "breaker");
          await both(".regime-now li", "#d-regime .flags > *", "health flags");
        }
      });
});

test("a day chosen in the chart lists its trades; the choice can be dropped", async ({ page }, info) => {
  await open(page, "TMF00_alpha");
  const all = await page.locator(".trades tbody tr").count();
  const box = (await page.locator(".pnl-chart").boundingBox())!;
  // Across the chart until a day with a trade is hit.
  const only = page.getByRole("button", { name: "Show all trades" });
  let hit = false;
  for (let x = 0.3; x < 0.85 && !hit; x += 0.03) {
    const at = { x: box.width * x, y: 60 };
    await (info.project.name === "phone"
      ? page.locator(".pnl-chart").tap({ position: at })
      : page.locator(".pnl-chart").click({ position: at }));
    hit = (await page.locator(".trades tbody tr").count()) === 2 && (await page.locator(".trades .empty").count()) === 0;
  }
  expect(hit).toBe(true);
  await expect(page.locator(".pnl-chart .picked")).toBeVisible();
  await only.click();
  await expect(page.locator(".trades tbody tr")).toHaveCount(all);
});

test("dragging brings older days, and the view stays where it was", async ({ page }, info) => {
  test.skip(info.project.name === "phone");
  const asked: string[] = [];
  let hold = Promise.resolve();
  await page.route("**/api/bars*before=*", async (route) => {
    asked.push(route.request().url());
    await hold;
    await route.continue();
  });
  await open(page, "TMF00_alpha");
  await expect(page.getByText("Loading earlier candles…")).toHaveCount(0);
  const first = asked.length;
  let release = () => {};
  hold = new Promise((go) => {
    release = go;
  });
  const box = (await page.locator(".candles .plot").boundingBox())!;
  for (let i = 0; i < 4 && asked.length === first; i++) {
    await page.mouse.move(box.x + 100, box.y + 200);
    await page.mouse.down();
    await page.mouse.move(box.x + 900, box.y + 200, { steps: 8 });
    await page.mouse.up();
  }
  await expect(page.getByText("Loading earlier candles…")).toBeVisible();
  // The candle under the pointer is the same once the older ones are in front.
  const under = () => page.locator(".candles .read").textContent();
  await page.mouse.move(box.x + 500, box.y + 200);
  await page.waitForTimeout(600);
  await page.mouse.move(box.x + 501, box.y + 200);
  const before = await under();
  release();
  await expect(page.getByText("Loading earlier candles…")).toHaveCount(0);
  await page.waitForTimeout(200);
  await page.mouse.move(box.x + 500, box.y + 200);
  expect(await under()).toBe(before);
});

test("a finger moving over the candles scrolls the page", async ({ page }, info) => {
  test.skip(info.project.name !== "phone");
  await open(page, "TMF00_alpha");
  const plot = page.locator(".candles .plot");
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
});

test("the charts follow the theme", async ({ page }, info) => {
  test.skip(info.project.name === "phone");
  await open(page, "TMF00_alpha");
  /** Whether a candle is drawn in this theme's up colour. */
  const drawnIn = (up: string) =>
    page.locator(".candles canvas").evaluateAll((all, up) => {
      const rgb = [1, 3, 5].map((i) => Number.parseInt(up.slice(i, i + 2), 16));
      return (all as HTMLCanvasElement[]).some((canvas) => {
        const { data } = canvas
          .getContext("2d")!
          .getImageData(0, 0, canvas.width || 1, canvas.height || 1);
        for (let i = 0; i < data.length; i += 4)
          if (rgb.every((value, c) => data[i + c] === value)) return true;
        return false;
      });
    }, up);
  const [dark, light] = ["#f7808a", "#b3262f"];
  await expect.poll(() => drawnIn(dark)).toBe(true);
  await page.getByText("Light", { exact: true }).locator("..").click();
  await expect.poll(() => drawnIn(light)).toBe(true);
  expect(await drawnIn(dark)).toBe(false);
});
