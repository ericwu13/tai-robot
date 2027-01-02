import "./loops.css";
import { useCallback, useLayoutEffect, useMemo, useRef, useState } from "preact/hooks";
import type { Route } from "../../app/route";
import { usePoll } from "../../app/usePoll";
import { useSwitch } from "../../app/useSetting";
import { reducedMotion } from "../../components/motion";
import { useText } from "../../i18n";
import { useLoopsText } from "../../i18n/loops";
import { getLoops, type LoopsReply } from "./api";
import { Bar, Detail } from "./Chosen";
import { CriticalOutputs } from "./Critical";
import { LoopMap } from "./Map";
import { LoopChip } from "./Mark";
import { type Choice, chosenBy, layOut } from "./rules";

interface Props {
  /** `#loops=<id>` opens that loop. */
  route: Route;
  offline: boolean;
}

/** Which outputs nobody corrects, and where each feedback loop stops. */
export function Loops({ route, offline }: Props) {
  const text = useText();
  const say = useLoopsText();
  const { data, failed } = usePoll(
    useCallback((signal: AbortSignal) => getLoops(text.lang, signal), [text.lang]),
    30_000,
  );
  if (!data) return <p class="empty">{failed ? say.failed : text.market.loading}</p>;
  return (
    <div class="view loops">
      {failed && !offline && (
        <p class="warn" role="status">
          {say.stale}
        </p>
      )}
      <Shown data={data} route={route} />
      <section class="panel kept">
        <h2>{say.records}</h2>
        <p class="notes">{say.recordsNote}</p>
        <dl>
          {data.records.map(({ name, desc }) => (
            <div key={name}>
              <dt>{name}</dt>
              <dd>{desc}</dd>
            </div>
          ))}
        </dl>
      </section>
      <p class="notes">{say.foot}</p>
    </div>
  );
}

const linked = (route: Route): Choice | null =>
  route.view === "loops" && route.loop ? { loop: route.loop } : null;

/** The choice, and everything that follows it: outputs, map, steps, list, address. */
function Shown({ data, route }: { data: LoopsReply; route: Route }) {
  const say = useLoopsText();
  const layout = useMemo(() => layOut(data), [data]);
  const [asked, setAsked] = useState<Choice | null>(null);
  // Before it is drawn, so a link never undoes a click that came after it.
  useLayoutEffect(() => setAsked(linked(route)), [route]);
  const [still, setStill] = useSwitch("loopsStill");
  const box = useRef<HTMLDivElement>(null);
  const reveal = useRef(false);

  const loop = data.loops.find((one) => one.id === asked?.loop) ?? null;
  // A link to a loop that is gone chooses nothing.
  const choice = asked?.loop && !loop ? null : asked;

  const choose = (next: Choice | null, show = false) => {
    const hash = `#loops${next?.loop ? `=${next.loop}` : ""}`;
    if (location.hash !== hash) history.replaceState(null, "", hash);
    reveal.current = show;
    setAsked(next);
  };
  const toggle = (next: Choice, on: boolean) => choose(on ? null : next, !on);

  // Chosen from a list, the loop comes into view, at the step that stops it.
  useLayoutEffect(() => {
    const map = box.current;
    if (!reveal.current || !loop || !map) return;
    reveal.current = false;
    const [x] = layout.at.get(loop.ring[loop.blocks[0] ?? 0]!)!;
    const behavior = reducedMotion() ? "auto" : "smooth";
    const scale = map.firstElementChild!.clientWidth / layout.width;
    map.scrollTo({ left: x * scale - map.clientWidth / 2, behavior });
    map.scrollIntoView({ block: "nearest", behavior });
  }, [asked]);

  useLayoutEffect(() => {
    const clear = (event: KeyboardEvent) => event.key === "Escape" && choice && choose(null);
    addEventListener("keydown", clear);
    return () => removeEventListener("keydown", clear);
  }, [choice]);

  const close = () => {
    choose(null);
    // The button that had the focus is gone; the map takes it.
    box.current?.querySelector<SVGElement>('[tabindex="0"]')?.focus({ preventScroll: true });
  };

  return (
    <div class="overview">
      <CriticalOutputs data={data} choice={choice} onToggle={toggle} />
      <div class="stage">
        <LoopMap
          data={data}
          layout={layout}
          loop={loop}
          choice={choice}
          still={still}
          box={box}
          onHit={(hit) => choose(chosenBy(data, choice, hit))}
          onMiss={() => choose(null)}
        />
        {choice && (
          <Bar
            data={data}
            layout={layout}
            loop={loop}
            choice={choice}
            still={still}
            onStill={setStill}
            onChoose={(next) => (next ? choose(next) : close())}
          />
        )}
        {choice && loop && <Detail data={data} layout={layout} loop={loop} choice={choice} />}
        <section class="panel every">
          <h2>{say.all}</h2>
          <ul>
            {data.loops.map((one) => (
              <li key={one.id}>
                <button
                  type="button"
                  aria-pressed={one === loop}
                  onClick={() => toggle({ loop: one.id }, one === loop)}
                >
                  <LoopChip status={one.status} label={one.status_label} />
                  <span>
                    <b>{one.name}</b> {one.desc}
                  </span>
                </button>
              </li>
            ))}
          </ul>
        </section>
      </div>
    </div>
  );
}
