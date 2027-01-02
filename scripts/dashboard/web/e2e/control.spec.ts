import { expect, type Page, test } from "@playwright/test";
import { choose, problems, tooSmallToTap } from "./helpers";

// No server that takes controls is ever started: the page is told it may, and
// its request is caught on the way out.

interface Case {
  id: string;
  /** Changes to the bot as the server describes it. */
  bot?: Record<string, unknown>;
  action: "paper" | "auto" | "stop";
  typed?: string[];
}

interface Sent {
  headers: (string | undefined)[];
  body: Record<string, unknown>;
}

async function openAs(page: Page, path: string, { id, bot }: Pick<Case, "id" | "bot">, lang: string) {
  const sent: Sent[] = [];
  await choose(page, lang, "dark");
  await page.addInitScript((bot) => {
    const load = window.fetch;
    window.fetch = async (...args) => {
      const reply = await load(...args);
      const path = String(args[0]);
      const change = path.startsWith("/api/fleet")
        ? (json: object) => ({ ...json, control_enabled: true })
        : path.startsWith("/api/bot?") &&
          ((json: { bot: object }) => ({ ...json, bot: { ...json.bot, ...bot } }));
      return change ? new Response(JSON.stringify(change(await reply.json()))) : reply;
    };
  }, bot);
  await page.route("**/api/control", (route) => {
    const request = route.request();
    const headers = request.headers();
    sent.push({
      headers: [request.method(), headers["content-type"], headers["x-dashboard-control"]],
      body: request.postDataJSON(),
    });
    return route.fulfill({ json: { ok: false, message: "caught by the test" } });
  });
  await page.goto(`${path}#bot=${id}`);
  return sent;
}

const LABELS = {
  zh: { paper: "改為模擬", auto: "改為實單", stop: "停止機器人" },
  en: { paper: "Switch to paper", auto: "Switch to real", stop: "Stop bot" },
};

/** The buttons shown, and the hint; a button that cannot be pressed is in brackets. */
const controls = (page: Page) =>
  page.locator(".controls").evaluate((box) =>
    [...box.children]
      .filter((e) => (e as HTMLElement).offsetParent)
      .map((e) => ((e as HTMLButtonElement).disabled ? `(${e.textContent})` : e.textContent!))
      // Worded without a dash on the new page.
      .map((text) => text.replace(" — ", ", ")),
  );

/** What the dialog says, asks for and offers, in order. */
const dialog = (page: Page) =>
  page.locator("dialog[open]").evaluate((box) => {
    const out: string[] = [];
    const walk = (node: Node) => {
      if (node instanceof HTMLInputElement) {
        const { type, placeholder, min, step, inputMode, autocomplete } = node;
        out.push(`[${[type, placeholder, min, step, inputMode].join("|")}]`);
        if (type === "text") out.push(`autocomplete ${autocomplete}`);
      } else if (node instanceof HTMLButtonElement)
        out.push(`<${node.value} ${node.formNoValidate} ${node.disabled}> ${node.textContent!.trim()}`);
      else if (node.nodeType === Node.TEXT_NODE) {
        if (node.textContent!.trim()) out.push(node.textContent!.trim());
      } else node.childNodes.forEach(walk);
    };
    const copy = box.cloneNode(true);
    // One sentence after another may be one piece of text or two.
    copy.normalize();
    walk(copy);
    return out;
  });

const AUTO = { position: null, trading_mode: "paper", supports_mode_request: true };
const CASES: Record<string, Case> = {
  "stop a real bot that holds": { id: "TMF00_alpha", action: "stop", typed: ["alpha"] },
  "stop a paper bot that holds": { id: "TMF00_delta", action: "stop", typed: [" delta "] },
  "stop one whose saved session is old": { id: "TMF00_delta", bot: { session_stale: true }, action: "stop", typed: ["delta"] },
  "stop one in an unknown mode": { id: "TMF00_alpha", bot: { trading_mode: "" }, action: "stop", typed: ["alpha"] },
  "to paper, live channel": { id: "TMF00_alpha", action: "paper" },
  "to paper on the next bar": { id: "TMF00_alpha", bot: { supports_mode_request: false }, action: "paper" },
  "to paper, no interval": { id: "TMF00_alpha", bot: { supports_mode_request: false, interval_s: 0 }, action: "paper" },
  "to real": { id: "TMF00_delta", bot: AUTO, action: "auto", typed: ["15000", "delta", "實單"] },
};

test.describe("controls are the current page's", () => {
  test.skip(({ viewport }) => viewport!.width < 500, "the same at every width");

  for (const lang of ["zh", "en"] as const)
    for (const [name, one] of Object.entries(CASES))
      test(`${name}, ${lang}`, async ({ page, context }) => {
        const current = await context.newPage();
        const run = async (on: Page, path: string) => {
          const sent = await openAs(on, path, one, lang);
          const button = on.locator(".controls button:visible", { hasText: LABELS[lang][one.action] });
          await button.click();
          const asked = await dialog(on);
          // The button opens only with the last of the fields, and closes again.
          const ok = on.locator('dialog button[value="ok"]');
          const steps: boolean[] = [];
          for (const [i, text] of (one.typed ?? []).entries()) {
            await on.locator("dialog input").nth(i).fill(text);
            steps.push(await ok.isEnabled());
          }
          if (one.typed) {
            const last = on.locator("dialog input").last();
            await last.fill("x");
            steps.push(await ok.isEnabled());
            await last.fill(one.typed.at(-1)!);
          }
          await ok.click();
          await expect(on.locator(".toast")).toHaveText("caught by the test");
          return { asked, steps, sent };
        };
        const ours = await run(page, "/app");
        const theirs = await run(current, "/legacy");
        expect(ours).toEqual(theirs);
        expect(ours.sent).toHaveLength(1);
        expect(ours.sent[0]!.headers).toEqual(["POST", "application/json", "1"]);
      });

  for (const [name, one] of Object.entries({
    "a real bot that holds": { id: "TMF00_alpha" },
    "a paper bot that holds": { id: "TMF00_delta" },
    "a paper bot without a position": { id: "TMF00_delta", bot: AUTO },
    "semi-auto": { id: "TMF00_delta", bot: { ...AUTO, trading_mode: "semi_auto" } },
    "a GUI bot": { id: "TMF00_carol" },
    "one that is stopping": { id: "TMF00_alpha", bot: { pending: { stop: true, mode: null, request: null, result: null } } },
    "one with a request under way": { id: "TMF00_alpha", bot: { pending: { stop: false, mode: null, request: "paper", result: null } } },
  } as Record<string, Pick<Case, "id" | "bot">>))
    test(`the buttons of ${name}`, async ({ page, context }) => {
      const current = await context.newPage();
      await openAs(page, "/app", one, "en");
      await openAs(current, "/legacy", one, "en");
      await expect(page.locator(".controls")).toBeVisible();
      await expect(current.locator(".controls")).toBeVisible();
      expect(await controls(page)).toEqual(await controls(current));
    });
});

test("nothing leaves the page unless the last button is pressed", async ({ page }) => {
  const sent = await openAs(page, "/app", { id: "TMF00_alpha" }, "en");
  const stop = page.getByRole("button", { name: "Stop bot" });
  const name = page.locator("dialog input");
  for (const leave of [
    () => page.keyboard.press("Escape"),
    () => page.getByRole("button", { name: "Cancel" }).click(),
    // As on the current page: Enter is not a confirmation.
    () => name.press("Enter"),
    () => page.evaluate("location.hash = '#bot=TMF00_bravo'"),
  ]) {
    await stop.click();
    await name.fill("alpha");
    await expect(page.locator('dialog button[value="ok"]')).toBeEnabled();
    await leave();
    await expect(page.locator("dialog")).toHaveCount(0);
  }
  await expect(page.locator(".who h2")).toHaveText("bravo");
  expect(sent).toEqual([]);
});

for (const theme of ["dark", "light"])
  test(`the dialogs can be read and used, ${theme}`, async ({ page }, info) => {
    await openAs(page, "/app", { id: "TMF00_delta", bot: AUTO }, theme === "dark" ? "zh" : "en");
    await page.evaluate((to) => (document.documentElement.dataset.theme = to), theme);
    await page.locator(".controls button").first().click();
    expect(await problems(page)).toEqual([]);
    if (info.project.name === "phone") expect(await tooSmallToTap(page)).toEqual([]);
    await page.screenshot({ path: info.outputPath(`real-${theme}.png`) });
  });
