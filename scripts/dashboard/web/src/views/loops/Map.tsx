import type { RefObject } from "preact";
import { useLayoutEffect, useRef, useState } from "preact/hooks";
import { ago } from "../../app/format";
import { reducedMotion } from "../../components/motion";
import { useText } from "../../i18n";
import { useLoopsText } from "../../i18n/loops";
import type { Critical, Loop, LoopNode, LoopsReply, StepState } from "./api";
import { MarkShape } from "./Mark";
import {
  BOX, type Choice, type Layout, type Line, middleOf, namesOf, nextBox, type Point, stepsOf, type Trip, tripOf,
} from "./rules";

const STATES: StepState[] = ["ok", "partial", "human", "off", "missing"];
const pathOf = (points: Point[]) => `M${points.map((p) => p.map(Math.round).join(" ")).join("L")}`;
const move = ([x, y]: Point) => `translate(${x}px, ${y}px)`;

interface Props {
  data: LoopsReply;
  layout: Layout;
  loop: Loop | null;
  choice: Choice | null;
  still: boolean;
  /** The part that scrolls sideways where the map does not fit. */
  box: RefObject<HTMLDivElement | null>;
  onHit: (hit: { node?: string; edge?: string }) => void;
  onMiss: () => void;
}

/** Every loop on one map; the chosen one lit, with a dot that travels it. */
export function LoopMap({ data, layout, loop, choice, still, box, onHit, onMiss }: Props) {
  const say = useLoopsText();
  const names = namesOf(data.nodes);
  const critical = new Map(data.critical.map((c) => [c.node, c]));
  const steps = loop ? stepsOf(loop) : [];
  const stop = loop?.blocks[0] ?? Infinity;
  const lit = steps.map((key, i) => ({ line: layout.lines.get(key)!, late: i > stop }));
  const trip = loop && tripOf(loop, layout);
  const { dot, mark } = useTrip(trip, still);
  // Tab enters and leaves the map in one stop; the arrow keys walk it.
  const [entry, setEntry] = useState(data.nodes[0]?.id);
  const states = new Map(data.edges.map((e) => [e.state, e.state_label]));

  const hit = (target: EventTarget | null) => {
    const on = (target as Element).closest<SVGElement>("[data-node], [data-edge]");
    if (on) onHit({ node: on.dataset.node, edge: on.dataset.edge });
    else if (choice) onMiss();
  };
  const press = (event: KeyboardEvent) => {
    const { node } = (event.target as SVGElement).dataset;
    if (!node) return;
    const next = nextBox(layout.at, node, event.key);
    if (next) box.current!.querySelector<SVGElement>(`[data-node="${next}"]`)!.focus();
    else if (event.key === "Enter" || event.key === " ") onHit({ node });
    else if (!event.key.startsWith("Arrow")) return;
    event.preventDefault();
  };

  return (
    <section class="panel map">
      <div class="scroller" ref={box} onClick={(e) => hit(e.target)} onKeyDown={press}>
        <svg viewBox={`0 0 ${layout.width} ${layout.height}`} role="group" aria-label={say.map}>
          <defs>
            {[...STATES, "lit"].map((state) => (
              <marker
                key={state}
                id={`to-${state}`}
                viewBox="0 0 8 8"
                refX="7"
                refY="4"
                markerWidth="9"
                markerHeight="9"
                markerUnits="userSpaceOnUse"
                orient="auto"
              >
                <path class="arrow" data-state={state} d="M0 0L8 4L0 8z" />
              </marker>
            ))}
          </defs>
          <g class="lines" data-dim={!!loop || undefined}>
            {[...layout.lines.values()].map((line) => (
              <g
                key={line.key}
                class="line"
                data-edge={line.key}
                data-picked={choice?.edge === line.key || undefined}
              >
                <Stroke line={line} />
                <path class="hit" d={pathOf(line.points)}>
                  <title>
                    {say.line(`${names.get(line.from)} → ${names.get(line.to)}`, line.state_label, line.shared)}
                  </title>
                </path>
              </g>
            ))}
          </g>
          {/* The chosen loop over the rest, at full strength. */}
          <g class="lit">
            {lit.map(({ line, late }) => (
              <g key={line.key} data-late={late || undefined}>
                <Stroke line={line} lit={!late && line.state === "ok"} />
              </g>
            ))}
          </g>
          {/* Under the boxes and the breaks: through the one, into the other. */}
          {trip && <circle ref={dot} class="dot" r="7" style={{ transform: move(trip.end) }} />}
          <g class="lines" data-dim={!!loop || undefined}>
            {[...layout.lines.values()].map((line) => <Break key={line.key} line={line} />)}
          </g>
          <g class="lit">
            {lit.map(({ line, late }) => (
              <g key={line.key} data-late={late || undefined}>
                <Break line={line} mark={line.key === trip?.block ? mark : undefined} />
              </g>
            ))}
          </g>
          {data.nodes.map((node) => (
            <Box
              key={node.id}
              node={node}
              at={layout.at.get(node.id)!}
              critical={critical.get(node.id)}
              step={loop ? loop.ring.indexOf(node.id) : null}
              stop={stop}
              picked={choice?.node === node.id}
              entry={entry === node.id}
              onEnter={setEntry}
            />
          ))}
        </svg>
      </div>
      <div class="key">
        {STATES.filter((state) => states.has(state)).map((state) => (
          <span key={state}>
            <svg viewBox="0 0 30 8" aria-hidden="true">
              <path class="stroke" data-state={state} d="M0 4H30" />
            </svg>
            {states.get(state)}
          </span>
        ))}
        <span>
          <svg class="outline" viewBox="0 0 30 12" aria-hidden="true">
            <rect x="1" y="1" width="28" height="10" rx="3" />
          </svg>
          {say.critical}
        </span>
        <span class="hint">{say.hint}</span>
      </div>
    </section>
  );
}

function Stroke({ line, lit }: { line: Line; lit?: boolean }) {
  return (
    <path
      class="stroke"
      data-state={lit ? "lit" : line.state}
      d={pathOf(line.points)}
      marker-end={`url(#to-${lit ? "lit" : line.state})`}
    />
  );
}

/** Where nothing gets through; a question mark when its setting cannot be read. */
function Break({ line, mark }: { line: Line; mark?: RefObject<SVGGElement | null> | undefined }) {
  if (line.state !== "missing" && line.state !== "off") return null;
  const [x, y] = middleOf(line.points);
  return (
    <g ref={mark} class="break" data-state={line.state}>
      <circle cx={x} cy={y} r="10" />
      {line.switch?.value === null ? (
        <text x={x} y={y}>
          ?
        </text>
      ) : (
        <g class="mark" transform={`translate(${x - 6} ${y - 6})`}>
          <MarkShape status={line.state === "off" ? "off" : "broken"} />
        </g>
      )}
    </g>
  );
}

interface BoxProps {
  node: LoopNode;
  at: Point;
  critical: Critical | undefined;
  /** Its place in the chosen loop: -1 outside it, null without one. */
  step: number | null;
  stop: number;
  picked: boolean;
  entry: boolean;
  onEnter: (id: string) => void;
}

function Box({ node, at: [x, y], critical, step, stop, picked, entry, onEnter }: BoxProps) {
  const text = useText();
  const say = useLoopsText();
  const { width, height } = BOX;
  const trouble = critical && critical.status !== "closed" ? critical : null;
  const number = step !== null && step >= 0 ? step + 1 : "";
  const second = trouble ? trouble.status_label : node.age_s === null ? "" : ago(text, node.age_s);
  const left = 12 - width / 2;
  return (
    <g
      class="box"
      transform={`translate(${x} ${y})`}
      role="button"
      tabindex={entry ? 0 : -1}
      aria-pressed={picked}
      // What it shows, then what only its outline says.
      aria-label={[[node.label, second, number].filter(Boolean).join(" "), critical && say.critical]
        .filter(Boolean)
        .join(", ")}
      data-node={node.id}
      data-kind={node.kind}
      data-critical={!!critical || undefined}
      data-dim={step === -1 || undefined}
      data-picked={picked || undefined}
      onFocus={() => onEnter(node.id)}
    >
      <rect x={-width / 2} y={-height / 2} width={width} height={height} rx="8" />
      <text class="label" x={left} y={second ? -9 : 0}>
        {node.label}
      </text>{" "}
      {trouble ? (
        <g class="status" data-status={trouble.status}>
          <g class="mark" transform={`translate(${left} 4.5)`}>
            <MarkShape status={trouble.status} />
          </g>
          <text x={left + 17} y="11">
            {second}
          </text>
        </g>
      ) : (
        second && (
          <text class="age" x={left} y="11">
            {second}
          </text>
        )
      )}{" "}
      {number && (
        <g class="step" data-late={number - 1 > stop || undefined}>
          <circle cx={-width / 2} cy={-height / 2} r="10" />
          <text x={-width / 2} y={-height / 2}>
            {number}
          </text>
        </g>
      )}
    </g>
  );
}

/** Runs the dot, and the break it hits. A refresh that changes nothing on the
    way does not start it over. */
function useTrip(trip: Trip | null, still: boolean) {
  const dot = useRef<SVGCircleElement>(null);
  const mark = useRef<SVGGElement>(null);
  const runs = useRef<Animation[]>([]);
  const way = JSON.stringify(trip);
  useLayoutEffect(() => {
    if (!trip || !dot.current?.animate || reducedMotion()) return;
    const { ms, stops, hitMs } = trip;
    const timing = { duration: ms, iterations: Infinity };
    const frames = stops.map((s) => ({ transform: move(s.at), opacity: s.opacity, offset: s.ms / ms }));
    runs.current = [dot.current.animate(frames, timing)];
    if (mark.current) {
      const scale = (size: number, at: number) => ({ transform: `scale(${size})`, offset: at / ms });
      runs.current.push(
        mark.current.animate(
          [scale(1, 0), scale(1, hitMs), scale(1.5, hitMs + 160), scale(1, hitMs + 520), scale(1, ms)],
          timing,
        ),
      );
    }
    return () => {
      for (const run of runs.current) run.cancel();
      runs.current = [];
    };
  }, [way]);
  useLayoutEffect(() => {
    for (const run of runs.current) still ? run.pause() : run.play();
  }, [way, still]);
  return { dot, mark };
}
