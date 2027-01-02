import { describe, expect, test } from "vitest";
import {
  type Choice, chosenBy, edgeKey, firstHalf, layOut, middleOf, nextBox, type Point, stepsOf, tripOf,
} from "../src/views/loops/rules";
import { loops } from "./fixtures";
import { legacyFunction, legacyMethod } from "./legacy";

const data = loops();
const layout = layOut(data);
const loop = (id: string) => data.loops.find((one) => one.id === id)!;
const defined = (choice: Choice | null) => JSON.parse(JSON.stringify(choice));

describe("the map", () => {
  test("cuts every line back to just outside the boxes it joins", () => {
    for (const { from, to, points } of layout.lines.values())
      for (const [id, [x, y]] of [[from, points[0]!], [to, points.at(-1)!]] as const) {
        const [cx, cy] = layout.at.get(id)!;
        const [dx, dy] = [Math.abs(x - cx), Math.abs(y - cy)];
        expect(dx === 72 || dy === 28, `${from} ${to}`).toBe(true);
        expect(dx <= 72 && dy <= 28).toBe(true);
      }
  });

  test("counts the loops that share a step", () => {
    expect(layout.lines.get("votes>guard")!.shared).toBe(3);
    expect(layout.lines.get("articles>score")!.shared).toBe(0);
  });

  test("puts a break in the middle of its line, as the current page does", () => {
    const theirs = legacyFunction("lpAlong", ["lpSpans"]);
    const ways: Point[][] = [
      [[0, 0], [10, 0]],
      [[0, 0], [10, 0], [10, 10]],
      [[0, 0], [3, 0], [3, 40], [50, 40]],
      [[5, 5], [5, 5]],
      [[0, 0], [0, 0], [8, 0]],
    ];
    for (const way of ways) expect(middleOf(way)).toEqual(theirs(way, 0.5));
    expect(firstHalf(ways[2]!)).toEqual([[0, 0], [3, 0], [3, 40], middleOf(ways[2]!)]);
  });
});

describe("a click", () => {
  const hits = [
    ...data.nodes.map(({ id }) => ({ node: id })),
    ...data.edges.map(({ from, to }) => ({ edge: edgeKey(from, to) })),
  ];

  test("chooses what it chooses on the current page, whatever is chosen", () => {
    const lpClick = legacyMethod("lpClick");
    const choices = [null, ...data.loops.flatMap(({ id }) => [{ loop: id }, ...hits.map((hit) => ({ loop: id, ...hit }))]), ...hits];
    for (const now of choices)
      for (const hit of hits as Choice[]) {
        let theirs: Choice | null = null;
        const page = { lp: data, lpSel: now, lpSelect: (choice: Choice) => (theirs = choice) };
        lpClick.call(page, hit.node, hit.edge);
        expect(defined(chosenBy(data, now, hit)), JSON.stringify([now, hit])).toEqual(defined(theirs));
      }
  });

  test("opens a critical output's own loop, and offers the loops of a shared step", () => {
    expect(chosenBy(data, null, { node: "guard" })).toEqual({ loop: "position", node: "guard" });
    expect(chosenBy(data, null, { node: "votes" })).toEqual({ node: "votes" });
    expect(chosenBy(data, null, { edge: "guard>check" })).toEqual({ loop: "score", edge: "guard>check" });
    // Inside the loop on show it marks the step, then takes the mark back.
    const marked = chosenBy(data, { loop: "halt" }, { node: "votes" });
    expect(marked).toEqual({ loop: "halt", node: "votes" });
    expect(chosenBy(data, marked, { node: "votes" })).toEqual({ loop: "halt" });
  });
});

test("the arrow keys lead where they lead on the current page", () => {
  const lpKey = legacyMethod("lpKey");
  const keys = ["ArrowRight", "ArrowLeft", "ArrowDown", "ArrowUp"];
  let moved = 0;
  for (const { id } of data.nodes)
    for (const key of keys) {
      let theirs: string | null = null;
      const g = (name: string) => ({ setAttribute() {}, focus: () => (theirs = name) });
      const nodes = Object.fromEntries(data.nodes.map((n) => [n.id, { g: g(n.id) }]));
      const page = { lpOpen: true, lpMap: { at: Object.fromEntries(layout.at), nodes } };
      lpKey.call(page, { key, target: { dataset: { node: id } }, preventDefault() {} });
      expect(nextBox(layout.at, id, key), `${id} ${key}`).toBe(theirs);
      if (theirs) moved++;
    }
  expect(moved).toBeGreaterThan(10);
  expect(nextBox(layout.at, "score", "Enter")).toBeNull();
});

describe("the dot", () => {
  test("gets round a closed loop, and waits where a person has to act", () => {
    const round = tripOf(loop("position"), layout);
    expect(round).toMatchObject({ block: null, end: layout.at.get("votes") });
    expect(round.stops.at(-1)).toEqual({ at: layout.at.get("votes"), ms: round.ms, opacity: 1 });
    const still = (id: string) => {
      const { stops } = tripOf(loop(id), layout);
      // The times are sums of fractions, so not exactly 550 apart.
      const waited = (i: number) => Math.abs(stops[i]!.ms - stops[i - 1]!.ms - 550) < 0.001;
      return stops.filter(({ at }, i) => i && waited(i) && at === stops[i - 1]!.at).length;
    };
    expect([still("position"), still("halt")]).toEqual([0, 2]);
  });

  test("stops in the middle of the first step that is not there", () => {
    const trip = tripOf(loop("score"), layout);
    expect(trip.block).toBe("guard>check");
    expect(trip.end).toEqual(middleOf(layout.lines.get("guard>check")!.points));
    expect(trip.ms - trip.hitMs).toBe(1950);
    expect(trip.stops.map((s) => s.opacity).slice(-3)).toEqual([1, 0, 0]);
  });

  test("moves at one speed", () => {
    const { stops } = tripOf(loop("position"), layout);
    for (const [i, { at, ms }] of stops.entries()) {
      if (!i) continue;
      const last = stops[i - 1]!;
      const way = Math.hypot(at[0] - last.at[0], at[1] - last.at[1]);
      expect((ms - last.ms) * 0.33).toBeCloseTo(way);
    }
  });
});

test("a loop's steps lead back to its start", () => {
  expect(stepsOf(loop("position"))).toEqual(["votes>guard", "guard>votes"]);
});
