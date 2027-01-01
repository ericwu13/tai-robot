import { act, fireEvent, render, screen } from "@testing-library/preact";
import { beforeEach, describe, expect, test, vi } from "vitest";
import type { Bot, RequestResult } from "../src/api";
import { Controls } from "../src/control/Controls";
import { buttons, canControl, isConfirmed, requestFor } from "../src/control/rules";
import { type Answer, sendControl } from "../src/control/send";
import { Text, texts } from "../src/i18n";
import { detailTexts } from "../src/i18n/detail";
import { Head } from "../src/views/detail/Head";
import { bot, fleet, held, type Replies, serve } from "./fixtures";

beforeEach(() => {
  vi.useFakeTimers({ now: new Date("2026-12-29T22:00:00+08:00"), toFake: ["Date"] });
});

const pending = (over: Partial<NonNullable<Bot["pending"]>> = {}): Bot["pending"] => ({
  stop: false, mode: null, request: null, result: null, ...over,
});
const answer = (over: Partial<RequestResult> = {}): RequestResult => ({
  mode: "auto", status: "checking", reason: "", at: "2026-12-29 21:59:30", ...over,
});
const typed = (over = {}) => ({ name: "a", ack: "實單", limit: "20000", ...over });

describe("the buttons", () => {
  const shown = (over: Partial<Bot>) =>
    buttons(bot(over)).map(({ action, disabled }) => (disabled ? `(${action})` : action));

  test.each<[string, Partial<Bot>, string[]]>([
    ["a paper bot", {}, ["auto", "stop"]],
    ["a real one", { trading_mode: "auto" }, ["paper", "stop"]],
    ["a mode that is not known", { trading_mode: "" }, ["paper", "auto", "stop"]],
    ["semi-auto", { trading_mode: "semi_auto" }, ["paper", "auto", "stop"]],
    ["no live channel: real money is not offered", { supports_mode_request: false }, ["stop"]],
    ["a position: no switch to real", { position: held() }, ["(auto)", "stop"]],
    ["a position: paper may be asked for", { trading_mode: "auto", position: held() }, ["paper", "stop"]],
    ["a GUI bot", { headless: false }, ["(auto)", "(stop)"]],
    ["a stop under way", { pending: pending({ stop: true }) }, ["(auto)", "(stop)"]],
    ["a queued mode file", { pending: pending({ mode: "paper" }) }, ["(auto)", "stop"]],
    ["a request under way", { pending: pending({ request: "auto" }) }, ["(auto)", "stop"]],
    ["a check under way", { pending: pending({ result: answer() }) }, ["(auto)", "stop"]],
    ["a check nobody answered for two minutes", { pending: pending({ result: answer({ at: "2026-12-29 21:57:59" }) }) }, ["auto", "stop"]],
    ["an answered check", { pending: pending({ result: answer({ status: "refused" }) }) }, ["auto", "stop"]],
  ])("%s", (_, over, expected) => {
    expect(shown(over)).toEqual(expected);
  });

  test("only for a live bot, and only where the server takes controls", () => {
    const on = { ...fleet(), control_enabled: true };
    const live = (state: string) => canControl(on, bot({ state }));
    expect(["RUNNING", "LAGGING", "HUNG", "NO_HEARTBEAT"].every(live)).toBe(true);
    expect(["STOPPED", "CRASHED", "UNKNOWN"].some(live)).toBe(false);
    expect(canControl(fleet(), bot())).toBe(false);
  });
});

describe("what has to be typed", () => {
  test("nothing for paper; the bot's exact name to stop it", () => {
    const nothing = { name: "", ack: "", limit: "" };
    expect(isConfirmed("paper", bot(), nothing)).toBe(true);
    expect(isConfirmed("stop", bot(), nothing)).toBe(false);
    expect(isConfirmed("stop", bot(), { ...nothing, name: "A" })).toBe(false);
    expect(isConfirmed("stop", bot(), { ...nothing, name: "a" })).toBe(true);
  });

  test.each([
    [{}, true],
    [{ name: "b" }, false],
    [{ ack: "real" }, false],
    [{ ack: "" }, false],
    [{ limit: "" }, false],
    [{ limit: "0" }, false],
    [{ limit: "-5" }, false],
    [{ limit: "1e4" }, false],
    [{ limit: "100.5" }, false],
    [{ limit: "1" }, true],
  ])("for real money: %j", (over, ok) => {
    expect(isConfirmed("auto", bot(), typed(over))).toBe(ok);
  });
});

describe("the request", () => {
  test("names the bot, what was confirmed and the position that was shown", () => {
    const short = bot({ id: "TMF00_x", bot_name: "x", position: held({ side: "SHORT", size: 2 }) });
    expect(requestFor("stop", short, typed({ name: "x" }))).toEqual({
      id: "TMF00_x", action: "stop", confirm: "x", position_ack: "SHORT:2",
    });
    expect(requestFor("paper", bot(), typed({ name: "" }))).toEqual({
      id: "TMF00_a", action: "paper", confirm: "paper", position_ack: "flat",
    });
    expect(requestFor("auto", bot(), typed())).toEqual({
      id: "TMF00_a", action: "auto", confirm: "a", position_ack: "flat", loss_limit: 20000, real_ack: "實單",
    });
  });

  const send = (over: Partial<Replies>) => {
    const server = serve(over);
    return sendControl(requestFor("paper", bot(), typed()), "en", detailTexts.en.toast).then(
      (said) => ({ said, sent: server.sent }),
    );
  };

  test("is one POST with the header the server asks for", async () => {
    const { sent, said } = await send({});
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json", "X-Dashboard-Control": "1" },
    });
    expect(JSON.parse(sent[0]!.body as string)).toEqual({
      id: "TMF00_a", action: "paper", confirm: "paper", position_ack: "flat", lang: "en",
    });
    expect(said).toEqual({ ok: true, message: "done" });
  });

  test.each<[Partial<Replies>, Answer]>([
    [{ control: { ok: false, message: "position changed" } }, { ok: false, message: "position changed" }],
    [{ control: { ok: true } }, { ok: true, message: "Sent" }],
    [{ control: {} }, { ok: false, message: "The action failed" }],
    [{ control: "<html>" }, { ok: false, message: "The server reply could not be parsed" }],
    [{ down: ["/api/control"] }, { ok: false, message: "Can't reach the monitor" }],
  ])("%j is answered with %j", async (over, expected) => {
    expect((await send(over)).said).toEqual(expected);
  });
});

describe("the dialog", () => {
  const on = (bots: Bot[]) => ({ ...fleet(bots), control_enabled: true });
  const open = (shown: Bot, name: string) => {
    const server = serve();
    const onAnswer = vi.fn();
    const view = (b: Bot, f = on([b])) => (
      <Text.Provider value={texts.en}>
        <Controls bot={b} fleet={f} onAnswer={onAnswer} />
      </Text.Provider>
    );
    const { rerender } = render(view(shown));
    fireEvent.click(screen.getByRole("button", { name }));
    return { server, onAnswer, poll: (b: Bot, f?: ReturnType<typeof on>) => rerender(view(b, f)) };
  };
  const dialog = () => document.querySelector("dialog");
  const close = (value: string) =>
    act(async () => {
      dialog()!.close(value);
    });
  const type = (name: string, value: string) =>
    fireEvent.input(document.querySelector(`input[name="${name}"]`)!, { target: { value } });
  const go = () => dialog()!.querySelector<HTMLButtonElement>('button[value="ok"]')!;

  test("keeps to the bot and the position it opened with, whatever a poll brings", async () => {
    const shown = bot({ trading_mode: "auto", position: held({ size: 1 }) });
    const { server, poll, onAnswer } = open(shown, "Stop bot");
    expect(dialog()!.textContent).toContain("holding Long 1 lot(s): stopping sends a real market close");
    type("name", " a ");
    expect(go().disabled).toBe(false);
    poll(bot({ id: "TMF00_b", bot_name: "b", position: null }));
    expect(dialog()!.textContent).toContain("Stop a?");
    await close("ok");
    expect(JSON.parse(server.sent[0]!.body as string)).toEqual({
      id: "TMF00_a", action: "stop", confirm: "a", position_ack: "LONG:1", lang: "en",
    });
    await vi.waitFor(() => expect(onAnswer).toHaveBeenCalledWith({ ok: true, message: "done" }));
    expect(dialog()).toBeNull();
  });

  test("stays open when the buttons go", () => {
    const { poll } = open(bot(), "Stop bot");
    poll(bot({ state: "CRASHED" }));
    expect(screen.queryByRole("button", { name: "Stop bot" })).toBeNull();
    expect(dialog()).not.toBeNull();
  });

  test("sends nothing when called off, or closed by other means before it is confirmed", async () => {
    for (const value of ["cancel", "", "ok"]) {
      const { server } = open(bot(), "Stop bot");
      expect(go().disabled).toBe(true);
      await close(value);
      expect(server.sent, value).toEqual([]);
      document.body.replaceChildren();
    }
  });

  test("real money needs all three fields", async () => {
    const { server } = open(bot(), "Switch to real");
    type("limit", "20000");
    type("name", "a");
    expect(go().disabled).toBe(true);
    type("ack", "實單");
    expect(go().disabled).toBe(false);
    type("name", "ab");
    expect(go().disabled).toBe(true);
    type("name", "a");
    await close("ok");
    expect(JSON.parse(server.sent[0]!.body as string)).toMatchObject({
      action: "auto", loss_limit: 20000, real_ack: "實單", confirm: "a",
    });
  });

  test.each<[string, Partial<Bot>, boolean]>([
    ["paper, holding", { position: held() }, false],
    ["real, flat", { trading_mode: "auto" }, false],
    ["a mode that is not known, holding", { trading_mode: "", position: held() }, true],
  ])("the market close is announced: %s", (_, over, said) => {
    open(bot(over), "Stop bot");
    expect(dialog()!.textContent!.includes("real market close")).toBe(said);
  });
});

test.each<[string, Partial<Bot>, string]>([
  ["stop", { pending: pending({ stop: true }) }, "Stopping…"],
  ["mode file", { pending: pending({ mode: "paper" }) }, "Paper"],
  ["sent", { pending: pending({ request: "auto" }) }, "sent, waiting for the bot"],
  ["checking", { pending: pending({ result: answer() }) }, "checking account positions…"],
  ["no reply", { pending: pending({ result: answer({ at: "2026-12-29 21:57:00" }) }) }, "the bot did not answer the check"],
  ["refused", { pending: pending({ result: answer({ status: "refused", reason: "holding" }) }) }, "refused: holding"],
  ["accepted", { trading_mode: "auto", pending: pending({ result: answer({ status: "accepted" }) }) }, "Switched to"],
  ["accepted, then back in paper", { pending: pending({ result: answer({ status: "accepted" }) }) }, ""],
  ["a quarter of an hour ago", { pending: pending({ result: answer({ status: "refused", at: "2026-12-29 21:44:00" }) }) }, ""],
])("what was asked stays in sight: %s", (_, over, said) => {
  const text = (b: Bot) => {
    const { container, unmount } = render(
      <Text.Provider value={texts.en}>
        <Head bot={b} fleet={null} onAnswer={() => {}} />
      </Text.Provider>,
    );
    const found = container.textContent!;
    unmount();
    return found;
  };
  const without = text(bot({ ...over, pending: null }));
  const now = text(bot(over));
  if (said) expect(now.length).toBeGreaterThan(without.length);
  else expect(now).toBe(without);
  expect(now).toContain(said);
});
