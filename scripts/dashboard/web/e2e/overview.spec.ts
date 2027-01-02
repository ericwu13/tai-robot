import { expect, type Page, test } from "@playwright/test";
import { choose, cutOff, problems, tooSmallToTap } from "./helpers";

const chart = (page: Page) => page.locator(".pnl-chart");
const summary = (page: Page) => page.locator(".window h3");

async function open(page: Page, lang = "en", more: Record<string, string> = {}) {
  await choose(page, lang, "dark", { bookOpen: "1", ...more });
  await page.goto("/app");
  await expect(chart(page).locator("svg")).toBeVisible();
}

for (const lang of ["en", "zh"])
  for (const theme of ["dark", "light"])
    test(`the overview, ${lang} ${theme}`, async ({ page }, info) => {
      const outside = await cutOff(page);
      const sent: string[] = [];
      page.on("request", (r) => sent.push(`${r.method()} ${new URL(r.url()).pathname}`));
      await choose(page, lang, theme, { bookOpen: "1", fleetPnlMarket: "1", showRetired: "1" });
      await page.goto("/app");
      await expect(page.locator(".market-read")).toBeVisible();
      await page.locator(".orders > summary").click();
      await page.locator(".orders > button").click();
      expect(await problems(page)).toEqual([]);
      if (info.project.name === "phone") expect(await tooSmallToTap(page)).toEqual([]);
      expect(outside).toEqual([]);
      // It reads; it never controls a bot.
      expect(sent.filter((r) => !r.startsWith("GET ") || r.includes("control"))).toEqual([]);
      await page.screenshot({ path: info.outputPath(`overview-${lang}-${theme}.png`), fullPage: true });
    });

test("nothing sticks out at the widths in between", async ({ page }, info) => {
  test.skip(info.project.name === "phone");
  await open(page, "en");
  await page.locator(".orders > summary").click();
  for (const width of [761, 820, 900, 1000, 1087, 1101, 1121, 1180]) {
    await page.setViewportSize({ width, height: 900 });
    expect(await page.evaluate("document.documentElement.scrollWidth - innerWidth"), `${width}`).toBe(0);
  }
});

/** Every cell as text, without the spaces and signs that only decorate. */
const read = (page: Page, parts: Record<string, string>) =>
  page.evaluate((parts) => {
    const clean = (node: Element) => {
      const copy = node.cloneNode(true) as Element;
      // The current page carries labels it only shows on a phone or hides.
      for (const extra of copy.querySelectorAll(".mode, .m-only, .lbl")) extra.remove();
      return copy.textContent!.replace(/[⚠🔒·\s\ufe0f]/gu, "").replace(/\.00/g, "");
    };
    return Object.fromEntries(
      Object.entries(parts).map(([name, selector]) => [
        name,
        [...document.querySelectorAll(selector)]
          .map((e) => (e.matches("tr") ? [...e.children] : [e]).map(clean).join("|"))
          .filter(Boolean),
      ]),
    );
  }, parts);

test.describe("says what the current page says", () => {
  test.skip(({ viewport }) => viewport!.width < 500, "the text is the same at every width");

  for (const [lang, choices, range, paper] of [
    ["zh", {}, "7d", false],
    ["zh", { fleetPnlRange: "all", showRetired: "1" }, "all", false],
    ["zh", { fleetPnlRange: "7d" }, "today", true],
    ["en", { fleetPnlRange: "90d", fleetRealOnly: "1" }, "30d", false],
  ] as const)
    test(`${lang}, ${JSON.stringify(choices)}, book ${range}${paper ? ", paper" : ""}`, async ({ page, context }) => {
      await open(page, lang, choices);
      const current = await context.newPage();
      await choose(current, lang, "dark", { bookOpen: "1", ...choices });
      await current.goto("/legacy");
      await expect(current.locator("#f-pnl-legend")).not.toBeEmpty();
      await current.locator("#rb-range").selectOption(range);
      await page.locator(".range select").selectOption(range);
      if (paper) {
        await current.locator('#f-pnl-book [data-book="sim"]').click();
        await page.locator(".lead-figure .seg label").nth(1).click();
      }
      await current.locator("#rb-orders-detail > summary").click();
      await page.locator(".orders > summary").click();
      // The range "today" leaves no earlier orders to show.
      if (range !== "today") {
        await current.locator("#rb-more").click();
        await page.locator(".orders > button").click();
      }

      // Left: here. Right: there.
      const parts: [name: string, ours: string, theirs: string][] = [
        ["issues", ".issues li", "#alerts li"],
        ["figure's label", ".lead h2", "#h-today .k"],
        ["figure", ".figure", "#h-today .v"],
        ["figure's notes", ".lead-figure > .notes", "#h-today .s"],
        ["days", ".chart-head:nth-of-type(1)", "#f-pnl-day-h"],
        ["total", ".chart-head:nth-of-type(2)", "#f-pnl-cum-h"],
        ["equity", ".strip > :nth-child(1)", "#acct-box"],
        ["bots running", ".strip > :nth-child(3)", "#h-bots"],
        ["holdings", ".holdings > *", "#rb-hold > div"],
        ["book", ".ledger > summary h2, .ledger > summary .money", "#rb-box > summary > span:first-child, #rb-head .up, #rb-head .down"],
        ["book days", ".days tr:not(.section)", "#rb-days tr"],
        ["orders", ".orders tr", "#rb-orders tr"],
        ["fine print", ".prose p", "#rb-note, #rb-legend"],
      ];
      // The English notes on unpriced trips are shorter here; same in Chinese.
      if (lang === "zh")
        parts.push(
          ["window", ".window", "#f-pnl-legend"],
          ["trips", ".trips tr:not(.section)", "#rb-trips tr"],
        );
      await expect(async () => {
        const ours = await read(page, Object.fromEntries(parts.map(([name, sel]) => [name, sel])));
        const theirs = await read(current, Object.fromEntries(parts.map(([name, , sel]) => [name, sel])));
        expect(ours).toEqual(theirs);
      }).toPass({ timeout: 15_000 });

      // The table's figures; its first column carries hidden mode labels there.
      const figures = (on: Page, rows: string) =>
        on.locator(rows).evaluateAll((trs) =>
          trs.map((tr) => [
            tr.querySelector("a")!.textContent,
            ...[...tr.children].slice(2).map((td) => td.textContent!.trim()),
          ]),
        );
      expect(await figures(page, ".bots tr:has(a)")).toEqual(await figures(current, "#fleet tr:has(a)"));
    });
});

test("the mouse reads a day, zooms about it and drags; Reset goes back", async ({ page }, info) => {
  test.skip(info.project.name === "phone");
  await open(page);
  const box = (await chart(page).boundingBox())!;
  const at = { x: box.x + box.width / 2, y: box.y + 80 };
  await page.mouse.move(at.x, at.y);
  const day = await page.locator(".chart-head b").textContent();
  const line = () => page.locator(".cross").evaluate((g) => (g as SVGElement).style.transform);
  const columns = () => page.locator(".pnl-chart path").count();
  const [before, all] = [await line(), await columns()];

  await page.mouse.wheel(0, -500);
  await expect(summary(page)).toHaveText("Current view");
  await page.mouse.move(at.x + 1, at.y);
  expect(await page.locator(".chart-head b").textContent()).toBe(day);
  expect(await columns()).toBeLessThan(all);
  expect(Math.abs(Number.parseFloat((await line()).slice(11)) - Number.parseFloat(before.slice(11)))).toBeLessThan(40);

  await page.mouse.down();
  // The day under the mouse comes along, until the first day stops it.
  await page.mouse.move(at.x + 60, at.y, { steps: 5 });
  expect(await page.locator(".chart-head b").textContent()).toBe(day);
  expect(Number.parseFloat((await line()).slice(11)) - Number.parseFloat(before.slice(11))).toBeGreaterThan(20);
  await page.mouse.move(box.x + box.width - 90, at.y, { steps: 5 });
  await page.mouse.up();
  await page.getByRole("button", { name: "Reset" }).click();
  await expect(summary(page)).toHaveText("Last 30 days");
  await expect(page.locator(".chart-head b")).toHaveCount(0);
});

test("fully zoomed out, the wheel scrolls the page", async ({ page }, info) => {
  test.skip(info.project.name === "phone");
  await open(page, "en", { fleetPnlRange: "all" });
  await chart(page).hover();
  await page.mouse.wheel(0, 300);
  await expect.poll(() => page.evaluate("scrollY")).toBeGreaterThan(0);
  await expect(summary(page)).toHaveText("All");
});

test("on a phone a day is read on one line, notes included", async ({ page }, info) => {
  test.skip(info.project.name !== "phone");
  await open(page, "en", { fleetPnlRange: "all" });
  const head = page.locator(".chart-head").first();
  const noted = new Set<string>();
  await chart(page).focus();
  for (let i = 0; i < 12; i++) {
    await page.keyboard.press("ArrowLeft");
    expect((await head.boundingBox())!.height, await head.innerText()).toBe(28);
    for (const note of await head.locator(".warn").allTextContents()) noted.add(note);
  }
  expect([...noted]).toEqual(["1 trip estimated", "1 trip unpriced, left out"]);
});

test("a tap on the chart reads a day and keeps it", async ({ page }, info) => {
  test.skip(info.project.name !== "phone");
  await open(page);
  await chart(page).tap({ position: { x: 120, y: 60 } });
  const day = page.locator(".chart-head b");
  await expect(day).toBeVisible();
  const first = await day.textContent();
  await page.waitForTimeout(300);
  await expect(day).toHaveText(first!);
  await chart(page).tap({ position: { x: 260, y: 60 } });
  await expect(day).not.toHaveText(first!);
});

test("two fingers zoom the chart; one finger up or down scrolls the page", async ({ page, context }, info) => {
  test.skip(info.project.name !== "phone");
  await open(page);
  await chart(page).evaluate((e) => e.scrollIntoView({ block: "center" }));
  const box = (await chart(page).boundingBox())!;
  const cdp = await context.newCDPSession(page);
  const touch = (type: string, ...points: [x: number, y: number][]) =>
    cdp.send("Input.dispatchTouchEvent", {
      type: type as "touchStart",
      touchPoints: points.map(([x, y], id) => ({ x: box.x + x, y: box.y + y, id })),
    });
  const columns = () => page.locator(".pnl-chart path").count();
  const all = await columns();
  await touch("touchStart", [130, 60], [170, 60]);
  for (let i = 1; i <= 5; i++) await touch("touchMove", [130 - 16 * i, 60], [170 + 16 * i, 60]);
  await touch("touchEnd");
  await expect(summary(page)).toHaveText("Current view");
  expect(await columns()).toBeLessThan(all / 2);
  expect(await page.evaluate("visualViewport.scale")).toBe(1);

  const before = await page.evaluate<number>("scrollY");
  await touch("touchStart", [150, 200]);
  for (let i = 1; i <= 8; i++) await touch("touchMove", [150, 200 - 20 * i]);
  await touch("touchEnd");
  await expect.poll(() => page.evaluate<number>("scrollY")).toBeGreaterThan(before + 50);
});

test("a bot opens from its row and from the list of issues", async ({ page }) => {
  await open(page);
  await page.locator(".bots tr", { hasText: "bravo" }).locator("td").last().click();
  await expect(page).toHaveURL(/#bot=TMF00_bravo$/);
  await page.goBack();
  await page.locator(".issues a", { hasText: "golf" }).click();
  await expect(page).toHaveURL(/#bot=TMF00_golf$/);
});
