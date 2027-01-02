import type { Critical, Edge, Loop, LoopNode, LoopsReply } from "./api";

export type Point = [number, number];

/** Where a line of the map runs. */
export interface Line extends Edge {
  key: string;
  points: Point[];
  /** Loops that take this step. */
  shared: number;
}

export interface Layout {
  width: number;
  height: number;
  at: Map<string, Point>;
  lines: Map<string, Line>;
}

/** What is chosen: a loop, with or without one of its steps marked; or a node
    or step that no single loop owns. */
export interface Choice {
  loop?: string;
  node?: string;
  edge?: string;
}

export const BOX = { width: 138, height: 50 };
const STEP = { x: 172, y: 98 };
const FIRST = 82;
/** Between a box and the lines that reach it. */
const AIR = 3;

export const edgeKey = (from: string, to: string) => `${from}>${to}`;

/** A loop's steps in order, by the line each one takes. */
export const stepsOf = ({ ring }: Loop) =>
  ring.map((from, i) => edgeKey(from, ring[(i + 1) % ring.length]!));

const spot = ([col, row]: Point): Point => [FIRST + col * STEP.x, FIRST + row * STEP.y];

/** A line's end, cut back from inside a box to just outside its edge. */
function leave(box: Point, inside: Point, next: Point): Point {
  const way = [next[0] - inside[0], next[1] - inside[1]] as const;
  const reach = (axis: 0 | 1, half: number) =>
    way[axis] ? (box[axis] + Math.sign(way[axis]) * (half + AIR) - inside[axis]) / way[axis] : Infinity;
  const share = Math.min(reach(0, BOX.width / 2), reach(1, BOX.height / 2));
  return [inside[0] + way[0] * share, inside[1] + way[1] * share];
}

export function layOut({ nodes, edges, loops }: LoopsReply): Layout {
  const at = new Map(nodes.map(({ id, col, row }) => [id, spot([col, row])]));
  const taken = loops.map(stepsOf);
  const lines = new Map<string, Line>();
  for (const edge of edges) {
    const [from, to] = [at.get(edge.from)!, at.get(edge.to)!];
    const way = edge.route.length ? edge.route.map(spot) : [from, to];
    const key = edgeKey(edge.from, edge.to);
    lines.set(key, {
      ...edge,
      key,
      points: [leave(from, way[0]!, way[1]!), ...way.slice(1, -1), leave(to, way.at(-1)!, way.at(-2)!)],
      shared: taken.filter((steps) => steps.includes(key)).length,
    });
  }
  return {
    width: FIRST * 2 + Math.max(...nodes.map((n) => n.col)) * STEP.x + 34,
    height: FIRST + Math.max(...nodes.map((n) => n.row)) * STEP.y + 66,
    at,
    lines,
  };
}

const far = (a: Point, b: Point) => Math.hypot(b[0] - a[0], b[1] - a[1]);

/** A line up to its middle: the corners on the way, then the middle itself. */
export function firstHalf(points: Point[]): Point[] {
  const spans = points.slice(1).map((point, i) => far(points[i]!, point));
  let left = spans.reduce((sum, span) => sum + span, 0) / 2;
  let i = 0;
  while (i < spans.length - 1 && left > spans[i]!) left -= spans[i++]!;
  const [a, b] = [points[i]!, points[i + 1]!];
  const share = spans[i] ? left / spans[i]! : 0;
  return [...points.slice(0, i + 1), [a[0] + (b[0] - a[0]) * share, a[1] + (b[1] - a[1]) * share]];
}

export const middleOf = (points: Point[]) => firstHalf(points).at(-1)!;

/**
 * What a click on a box or a line chooses. Inside the loop on show it marks
 * the step, or unmarks it. It never guesses: a step that several loops share
 * offers them instead.
 */
export function chosenBy(
  { loops, critical }: { loops: Loop[]; critical: Critical[] },
  now: Choice | null,
  hit: { node?: string; edge?: string },
): Choice {
  const has = (loop: Loop) => inLoop(loop, hit);
  if (now?.loop && loops.some((loop) => loop.id === now.loop && has(loop)))
    return now.node === hit.node && now.edge === hit.edge ? { loop: now.loop } : { loop: now.loop, ...hit };
  const output = critical.find((c) => c.node === hit.node);
  if (output) return { loop: output.loop, ...hit };
  const owners = loops.filter(has);
  return owners.length === 1 ? { loop: owners[0]!.id, ...hit } : hit;
}

/** Whether a loop passes through the marked node or step. */
export const inLoop = (loop: Loop, { node, edge }: Choice) =>
  node ? loop.ring.includes(node) : !!edge && stepsOf(loop).includes(edge);

export interface Trip {
  /** Where the dot is, when, and how visible. */
  stops: { at: Point; ms: number; opacity: number }[];
  ms: number;
  /** Where it rests without the animation. */
  end: Point;
  /** The step it cannot take, and when it gets there. */
  block: string | null;
  hitMs: number;
}

/** Map units a millisecond. */
const SPEED = 0.33;
const AT_A_PERSON = 550;
const AT_THE_BREAK = [
  [1100, 1],
  [350, 0],
  [500, 0],
] as const;

/**
 * One round of a loop in its real direction. It waits at a step done by hand or
 * only partly connected; in a broken loop it stops at the break and starts over.
 */
export function tripOf(loop: Loop, { at, lines }: Layout): Trip {
  const start = at.get(loop.ring[0]!)!;
  const stops: Trip["stops"] = [{ at: start, ms: 0, opacity: 1 }];
  let ms = 0;
  const go = (point: Point) => {
    ms += far(stops.at(-1)!.at, point) / SPEED;
    stops.push({ at: point, ms, opacity: 1 });
  };
  const wait = (time: number, opacity: number) => {
    ms += time;
    stops.push({ at: stops.at(-1)!.at, ms, opacity });
  };
  for (const [i, key] of stepsOf(loop).entries()) {
    const line = lines.get(key)!;
    if (loop.blocks.includes(i)) {
      firstHalf(line.points).forEach(go);
      const hitMs = ms;
      for (const [time, opacity] of AT_THE_BREAK) wait(time, opacity);
      return { stops, ms, end: stops.at(-1)!.at, block: key, hitMs };
    }
    line.points.forEach(go);
    if (line.state === "human" || line.state === "partial") wait(AT_A_PERSON, 1);
    go(at.get(line.to)!);
  }
  return { stops, ms, end: start, block: null, hitMs: 0 };
}

const WAYS: Record<string, Point> = {
  ArrowRight: [1, 0],
  ArrowLeft: [-1, 0],
  ArrowDown: [0, 1],
  ArrowUp: [0, -1],
};

/** The box an arrow key leads to: the nearest ahead, straight on before aside. */
export function nextBox(at: Layout["at"], from: string, key: string): string | null {
  const way = WAYS[key];
  const here = at.get(from);
  if (!way || !here) return null;
  let best: string | null = null;
  let least = Infinity;
  for (const [id, [x, y]] of at) {
    const [dx, dy] = [x - here[0], y - here[1]];
    const ahead = dx * way[0] + dy * way[1];
    const cost = ahead + (Math.abs(dx * way[1]) + Math.abs(dy * way[0])) * 2;
    if (ahead > 1 && cost < least) [best, least] = [id, cost];
  }
  return best;
}

export const namesOf = (nodes: LoopNode[]) => new Map(nodes.map((n) => [n.id, n.label]));
