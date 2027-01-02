import { act, fireEvent, render, screen, within } from "@testing-library/preact";
import { beforeEach, describe, expect, test, vi } from "vitest";
import { App } from "../src/app/App";
import { loops, type Replies, serve } from "./fixtures";

const run = { play: vi.fn(), pause: vi.fn(), cancel: vi.fn() };
const animate = vi.fn((_frames: Keyframe[], _timing: KeyframeAnimationOptions) => run as unknown as Animation);
beforeEach(() => {
  vi.clearAllMocks();
  Element.prototype.animate = animate as unknown as Element["animate"];
});

async function open(hash = "#loops", over: Partial<Replies> = {}) {
  const server = serve(over);
  location.hash = hash;
  render(<App />);
  await screen.findByRole("group", { name: "Map of all loops" });
  return server;
}
const map = () => within(screen.getByRole("group", { name: "Map of all loops" }));
/** Its visible words, as a reader would put them. */
const words = (e: Element) => [...e.querySelectorAll("text")].map((t) => t.textContent).join(" ");
const box = (name: RegExp) => map().getByRole("button", { name });
const click = (target: Element) =>
  act(() => {
    fireEvent.click(target);
  });
const press = (target: Element, key: string) =>
  act(() => {
    fireEvent.keyDown(target, { key });
  });
const bar = () => document.querySelector(".bar");
const said = () => bar() && within(bar() as HTMLElement).getByRole("status").textContent;
const button = (name: string, within = document.body) =>
  [...within.querySelectorAll("button")].find((b) => b.textContent!.includes(name))!;
const group = (title: string) => screen.getByText(title, { selector: "h3" }).parentElement!;
const list = () => screen.getByText("All loops").parentElement!;
/** The next poll, now. */
async function refresh() {
  document.dispatchEvent(new Event("visibilitychange"));
  await act(() => new Promise((done) => setTimeout(done)));
}

describe("the critical outputs", () => {
  test("come worst first, with what is lost and where their loop stops", async () => {
    await open();
    expect(screen.getByRole("heading", { level: 2, name: /critical outputs/ }).textContent).toBe(
      "3 critical outputs, 1 without a working loop",
    );
    expect([...document.querySelectorAll(".critical h3")].map((h) => h.textContent)).toEqual([
      "Broken", "Partly closed", "Closed",
    ]);
    expect(group("Broken").querySelector("button")!.textContent).toBe(
      "ScoreNever checked.Stops at Guard → Check, Check → Score",
    );
    // The current page keeps this one in a tooltip, which a phone never shows.
    expect(group("Partly closed").querySelector("button")!.textContent).toBe("HaltOne alert only.");
    expect(group("Closed").querySelector("button")!.textContent).toBe("Guard");
  });

  test("say so when every loop works", async () => {
    const { critical } = loops();
    await open("#loops", { loops: loops({ critical: critical.slice(1) }) });
    expect(screen.getByText("all with a working loop")).toBeTruthy();
  });

  test("open their loop, and close it again", async () => {
    await open();
    const score = group("Broken").querySelector("button")!;
    await click(score);
    expect(score.getAttribute("aria-pressed")).toBe("true");
    expect(location.hash).toBe("#loops=score");
    expect(said()).toBe("News score Stops at step 3 and never returns to the start");
    await click(score);
    expect(bar()).toBeNull();
    expect(location.hash).toBe("#loops");
  });
});

describe("the map", () => {
  test("names every box: what it is, whether it is critical, and how it is", async () => {
    await open();
    expect(words(box(/^Score Broken, critical output$/))).toBe("Score Broken");
    expect(words(box(/^Guard 1h ago, critical output$/))).toBe("Guard 1h ago");
    expect(words(box(/^Votes$/))).toBe("Votes");
  });

  test("numbers the chosen loop's steps and dims the rest", async () => {
    await open("#loops=score");
    const step = (name: RegExp) => box(name).querySelector(".step")?.textContent;
    expect([/^Score/, /^Votes/, /^Guard/, /^Check/, /^Halt/].map(step)).toEqual(["1", "2", "3", "4", undefined]);
    expect(box(/^Halt/).dataset.dim).toBe("true");
    // Past the break nothing arrives.
    expect(box(/^Check/).querySelector<SVGElement>(".step")!.dataset.late).toBe("true");
    expect(document.querySelectorAll(".lit .stroke")).toHaveLength(4);
  });

  test("asks which loop a shared step is for", async () => {
    await open();
    await click(box(/^Votes/));
    expect(said()).toBe("Votes 3 loops share this step. Pick one to see its full path");
    expect(location.hash).toBe("#loops");
    await click(button("Position", bar() as HTMLElement));
    expect(said()).toBe("Position 2 steps, and it returns to the start");
  });

  test("says when a box only feeds the rest", async () => {
    await open();
    await click(box(/^Articles/));
    expect(said()).toBe("Articles An input only. It is not part of any loop");
  });

  test("marks a step of the loop on show and names the others it is in", async () => {
    await open("#loops=halt");
    await click(box(/^Guard/));
    expect(said()).toBe("Trading halt 4 steps, 2 of them by hand or only partly connected");
    expect(bar()!.querySelector(".also")!.textContent).toBe("Guard: Also inNews scoreThrottlePosition");
    expect(document.querySelector(".steps tr[data-on]")!.textContent).toMatch(/^3\. Guard → Halt/);
  });

  test("is walked with the arrow keys, in one tab stop", async () => {
    await open();
    const stops = () => document.querySelectorAll('.map [tabindex="0"]');
    const first = stops()[0] as SVGElement;
    first.focus();
    await press(first, "ArrowRight");
    expect(document.activeElement).toBe(box(/^Score/));
    expect([...stops()]).toEqual([box(/^Score/)]);
    await press(box(/^Score/), "Enter");
    expect(said()).toMatch(/^News score/);
    await press(box(/^Score/), "Escape");
    expect(bar()).toBeNull();
  });

  test("lets go when its empty part is clicked", async () => {
    await open("#loops=halt");
    await click(document.querySelector(".scroller > svg")!);
    expect(bar()).toBeNull();
  });

  test("marks a switch it cannot read with a question", async () => {
    await open("#loops=throttle");
    expect(document.querySelector(".lit .break")!.textContent).toBe("?");
    expect(screen.getByText(/portfolio.yaml cannot be read/)).toBeTruthy();
    expect(screen.getByText("Setting risk.throttle: off")).toBeTruthy();
  });
});

describe("a chosen loop", () => {
  test("shows each step with its state, the code behind it and the data's age", async () => {
    await open("#loops=halt");
    const rows = [...document.querySelectorAll(".steps tbody tr")].map((tr) => [...tr.children].map((c) => c.textContent));
    expect(rows).toEqual([
      ["1. Score → Votes", "ok", "src/news/vote.py::write", "12s ago"],
      ["2. Votes → Guard", "ok", "", "—"],
      ["3. Guard → Halt", "human", "A person clears it.", "1h ago"],
      ["4. Halt → Score", "partial", "", "—"],
    ]);
    expect(document.querySelector(".steps .prose")!.textContent).toBe(
      "Orders stop until cleared.Note: Cleared by hand.",
    );
  });

  test("is pressed in the list, which takes it back", async () => {
    await open("#loops=halt");
    const halt = button("Trading halt", list());
    expect(halt.getAttribute("aria-pressed")).toBe("true");
    await click(halt);
    expect(bar()).toBeNull();
    await click(button("Position", list()));
    expect(location.hash).toBe("#loops=position");
  });

  test("gives the focus back to the map when it is closed", async () => {
    await open("#loops=halt");
    await click(screen.getByRole("button", { name: "Clear selection" }));
    expect(bar()).toBeNull();
    expect(document.activeElement!.getAttribute("class")).toBe("box");
  });

  test("is dropped when the link names one that is gone", async () => {
    await open("#loops=retired");
    expect(bar()).toBeNull();
    expect(document.querySelector("[data-dim]")).toBeNull();
  });

  test("follows the address, and the menu leads back to the whole map", async () => {
    await open("#loops=halt");
    await act(() => {
      location.hash = "#loops=position";
      dispatchEvent(new HashChangeEvent("hashchange"));
    });
    expect(said()).toMatch(/^Position/);
    await act(() => {
      location.hash = "#loops";
      dispatchEvent(new HashChangeEvent("hashchange"));
    });
    expect(bar()).toBeNull();
  });
});

test("a refresh moves the ages and nothing else", async () => {
  const { replies } = await open("#loops=halt");
  const score = box(/^Score/);
  const status = bar()!.querySelector("[role=status]")!;
  const writes = vi.fn();
  new MutationObserver(writes).observe(status, { childList: true, characterData: true, subtree: true });
  const { nodes } = loops();
  replies.loops = loops({ nodes: nodes.map((n) => ({ ...n, age_s: n.age_s && n.age_s + 7200 })) });
  await refresh();
  expect(words(box(/^Guard 3h ago 3, critical output$/))).toBe("Guard 3h ago 3");
  expect(box(/^Score/)).toBe(score);
  expect(writes).not.toHaveBeenCalled();
  expect(run.cancel).not.toHaveBeenCalled();
  // A step that changed makes another way.
  const { edges } = loops();
  replies.loops = loops({ edges: edges.map((e) => (e.to === "halt" ? { ...e, state: "ok" } : e)) });
  animate.mockClear();
  await refresh();
  expect(run.cancel).toHaveBeenCalledTimes(1);
  expect(animate).toHaveBeenCalledTimes(1);
});

describe("the animation", () => {
  test("runs the dot, and the break where it stops", async () => {
    await open("#loops=halt");
    expect(animate).toHaveBeenCalledTimes(1);
    await click(button("News score", list()));
    expect(run.cancel).toHaveBeenCalledTimes(1);
    expect(animate).toHaveBeenCalledTimes(3);
    const [[, dot], [, mark]] = animate.mock.calls.slice(1) as [[unknown, KeyframeAnimationOptions], [unknown, KeyframeAnimationOptions]];
    expect(dot).toEqual(mark);
    for (const [frames] of animate.mock.calls) {
      const offsets = frames.map((f) => f.offset as number);
      expect(offsets).toEqual([...offsets].sort((a, b) => a - b));
      expect([offsets[0], offsets.at(-1)]).toEqual([0, 1]);
    }
  });

  test("pauses, also for the next loop and the next visit", async () => {
    await open("#loops=halt");
    run.pause.mockClear();
    await click(screen.getByRole("button", { name: "Pause animation" }));
    expect(run.pause).toHaveBeenCalledTimes(1);
    await click(button("Position", list()));
    expect(run.pause).toHaveBeenCalledTimes(2);
    expect(localStorage.getItem("loopsStill")).toBe("1");
    run.play.mockClear();
    await click(screen.getByRole("button", { name: "Play animation" }));
    expect(run.play).toHaveBeenCalledTimes(1);
  });

  test("stays away for people who asked for less motion", async () => {
    vi.stubGlobal("matchMedia", () => ({ matches: true }));
    await open("#loops=score");
    expect(animate).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /animation/ })).toBeNull();
    // Still, the dot rests where the loop stops.
    expect(document.querySelector<SVGElement>(".dot")!.style.transform).toMatch(/^translate\(/);
  });
});

test("says when the loops cannot be read, and keeps the last reply", async () => {
  const { replies } = serve({ down: ["/api/loops"] });
  location.hash = "#loops";
  render(<App />);
  expect(await screen.findByText(/could not be read/)).toBeTruthy();
  replies.down = [];
  await refresh();
  expect(screen.getByRole("group", { name: "Map of all loops" })).toBeTruthy();
  replies.down = ["/api/loops"];
  await refresh();
  expect(screen.getByText(/latest reply failed/)).toBeTruthy();
  expect(screen.getByText("AI usage")).toBeTruthy();
});
