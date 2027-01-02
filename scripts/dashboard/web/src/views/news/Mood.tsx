import type { AutoscaleInfo, IChartApi } from "lightweight-charts";
import { useCallback, useEffect, useMemo, useRef, useState } from "preact/hooks";
import { int } from "../../app/format";
import { usePoll } from "../../app/usePoll";
import { faded, scrollWithKeys, token } from "../../components/charts";
import { Level } from "../../components/Level";
import { useText } from "../../i18n";
import { useNewsText } from "../../i18n/news";
import { type Driver, getTrend, type NewsTrend, type Pulse } from "./api";
import { clock, isLink, joinTrend, score, sentimentCap, sentimentSteps, type Step, tailOf, toneOf } from "./rules";
import { band, drawn, useStack } from "./stack";

/** Whether the news says more than the price already did. */
export function Mood({ pulse, theme }: { pulse: Pulse; theme: string }) {
  const { mood: say } = useNewsText();
  const [ghost, setGhost] = useState(false);
  const [trend, failed, choose] = useTrend();
  const { w3, threshold } = pulse;
  return (
    <section class="panel mood">
      <div class="toolbar">
        <h2>{say.title}</h2>
        <label class="check" title={say.ghostTip}>
          <input type="checkbox" checked={ghost} onChange={(e) => setGhost(e.currentTarget.checked)} />
          {say.ghost}
        </label>
        {trend && <Symbols label={say.symbol} trend={trend} onChoose={choose} />}
      </div>
      <div class="mood-body">
        {trend ? (
          <Plots
            key={trend.symbol}
            trend={trend}
            ghost={ghost}
            now={w3.known && w3.current ? w3.session_net : null}
            threshold={threshold}
            theme={theme}
          />
        ) : (
          <p class="empty">{failed ? say.failed : say.loading}</p>
        )}
        <Drivers {...pulse.drivers} />
      </div>
    </section>
  );
}

interface SymbolsProps {
  label: string;
  trend: { symbol: string; symbols: string[] };
  onChoose: (symbol: string) => void;
}

export function Symbols({ label, trend, onChoose }: SymbolsProps) {
  // The choice shows at once; what is drawn follows with the reply.
  const [wanted, want] = useState("");
  useEffect(() => want(""), [trend]);
  return (
    <select
      class="symbols"
      aria-label={label}
      value={wanted || trend.symbol}
      onChange={(e) => {
        want(e.currentTarget.value);
        onChoose(e.currentTarget.value);
      }}
    >
      {trend.symbols.map((name) => (
        <option key={name}>{name}</option>
      ))}
    </select>
  );
}

/** The whole history once, then only its tail. */
function useTrend(): [NewsTrend | null, boolean, (symbol: string) => void] {
  const [chosen, choose] = useState("");
  const kept = useRef<NewsTrend | null>(null);
  const { data, failed } = usePoll(
    useCallback(
      async (signal: AbortSignal) => {
        const symbol = chosen || kept.current?.symbol || "";
        const was = kept.current?.symbol === symbol ? kept.current : null;
        const after = was && tailOf(was);
        let got = await getTrend(symbol, `${after ?? ""}`, signal);
        if (was && after !== null)
          got = got.symbol === symbol ? joinTrend(was, after, got) : await getTrend("", "", signal);
        kept.current = got;
        return got;
      },
      [chosen],
    ),
    60_000,
  );
  return [data, failed, choose];
}

interface PlotsProps {
  trend: NewsTrend;
  ghost: boolean;
  /** The session's total right now. */
  now: number | null;
  threshold: number;
  theme: string;
}

const DAY_S = 86_400;

function addSeries([price, mood]: IChartApi[]) {
  const [up, down] = [token("--up"), token("--down")];
  const quiet = { priceLineVisible: false, lastValueVisible: false };
  // What the sentiment scale has to fit.
  const fit = { steps: [] as Step[], threshold: 1 };
  const cap = () => {
    const view = mood!.timeScale().getVisibleLogicalRange();
    const seen = view
      ? fit.steps.slice(Math.max(0, Math.floor(view.from)), Math.ceil(view.to) + 1)
      : fit.steps;
    return sentimentCap(seen, fit.threshold);
  };
  const scale = {
    autoscaleInfoProvider: (): AutoscaleInfo => ({
      priceRange: { minValue: -cap(), maxValue: cap() },
      margins: { above: 2, below: 2 },
    }),
    priceFormat: { type: "price", precision: 1, minMove: 0.1 },
  } as const;
  mood!.applyOptions({ localization: { priceFormatter: (v: number) => v.toFixed(1) } });
  const candles = price!.addCandlestickSeries({
    ...quiet,
    upColor: up,
    downColor: down,
    wickUpColor: up,
    wickDownColor: down,
    borderVisible: false,
  });
  const ghost = mood!.addLineSeries({
    ...quiet,
    ...scale,
    lineType: 1,
    lineWidth: 1,
    lineStyle: 2,
    color: token("--ink-soft"),
    crosshairMarkerVisible: false,
  });
  const line = mood!.addBaselineSeries({
    ...quiet,
    ...scale,
    baseValue: { type: "price", price: 0 },
    lineType: 1,
    lineWidth: 2,
    topLineColor: up,
    topFillColor1: faded("--up", 0.3),
    topFillColor2: faded("--up", 0.08),
    bottomLineColor: down,
    bottomFillColor1: faded("--down", 0.08),
    bottomFillColor2: faded("--down", 0.3),
  });
  const noVote = band();
  line.attachPrimitive(noVote);
  return { lead: [candles, line], candles, ghost, line, noVote, fit, cap };
}

/** The price above, the news total below, each on a scale of its own. */
function Plots({ trend, ghost, now, threshold, theme }: PlotsProps) {
  const text = useText();
  const { mood: say } = useNewsText();
  const { candles, runs, symbol } = trend;
  const steps = useMemo(
    () => sentimentSteps(candles, runs, "session_net", now),
    [candles, runs, now],
  );
  const { root, stack, hovered, failed, open } = useStack(theme, addSeries);
  // Where the sentiment scale ends; it follows what is on screen.
  const [cap, setCap] = useState(Number.POSITIVE_INFINITY);
  useEffect(() => {
    const scale = stack?.charts[1]!.timeScale();
    scale?.subscribeVisibleLogicalRangeChange(() => setCap(stack!.parts.cap()));
  }, [stack]);
  useEffect(() => {
    if (!stack) return;
    const { parts } = stack;
    parts.fit.steps = steps;
    parts.fit.threshold = threshold;
    parts.candles.setData(drawn(candles));
    parts.line.setData(drawn(steps));
    parts.noVote.set(threshold);
    const last = steps.at(-1);
    if (!last) return;
    // The last days; the rest of the history is a drag away.
    const from = steps.findIndex((step) => step.time >= last.time - 5 * DAY_S);
    open(from - 0.5, steps.length + 0.5);
    setCap(parts.cap());
  }, [stack, candles, steps, threshold]);
  useEffect(() => {
    // The same times either way, so that the two charts stay in line.
    stack?.parts.ghost.setData(
      drawn(ghost ? sentimentSteps(candles, runs, "ghost", null) : steps.map(({ time }) => ({ time }))),
    );
  }, [stack, ghost, candles, runs, steps]);

  const at = hovered ?? steps.at(-1)?.time;
  const bar = candles.find((c) => c.time === at);
  const value = steps.find((step) => step.time === at)?.value;
  if (failed) return <p class="empty">{text.noLibrary}</p>;
  const keys = (e: KeyboardEvent) => stack && scrollWithKeys(e, stack.charts[0]!);
  return (
    <div ref={root}>
      <p class="read">
        <span>
          {symbol || say.noSymbol} <b>{bar ? int(bar.close) : "—"}</b>
        </span>
        {at !== undefined && <span>{clock(at)}</span>}
      </p>
      <div class="plot" role="img" tabIndex={0} aria-label={say.priceLabel(symbol)} onKeyDown={keys} />
      <p class="read">
        {at === undefined ? (
          say.empty
        ) : (
          <>
            <span>
              {say.value}{" "}
              {value === undefined ? "—" : <b class={toneOf(value)}>{score(value)}</b>}
            </span>
            <span>
              {say.band}
              {value !== undefined && Math.abs(value) > cap && say.clipped}
            </span>
          </>
        )}
      </p>
      <div class="plot" role="img" aria-label={say.label} />
    </div>
  );
}

/** The articles behind tonight's total, the strongest first. */
function Drivers({ up, down }: Pulse["drivers"]) {
  const { mood: say } = useNewsText();
  if (!up.length && !down.length) return <p class="drivers empty">{say.noDrivers}</p>;
  return (
    <div class="drivers">
      <Side label={say.up} drivers={up} />
      <Side label={say.down} drivers={down} />
    </div>
  );
}

function Side({ label, drivers }: { label: string; drivers: Driver[] }) {
  const { mood: say } = useNewsText();
  return (
    <div>
      <h3>{label}</h3>
      {drivers.length === 0 && <p class="soft">—</p>}
      <ul>
        {drivers.map((d) => (
          <li key={d.scored_at + d.title} title={`${d.reason}\n${say.raw(score(d.score))}`.trim()}>
            <b class={toneOf(d.contribution)}>{score(d.contribution)}</b>
            <div>
              {isLink(d.link) ? (
                <a href={d.link} target="_blank" rel="noopener noreferrer">
                  {d.title}
                </a>
              ) : (
                d.title
              )}
              <small>
                {d.source} {d.scored_at.slice(11, 16)}
              </small>
              <Level value={d.weight} tone={toneOf(d.contribution)} label={say.weight} />
            </div>
          </li>
        ))}
      </ul>
    </div>
  );
}
