import type { IChartApi, SeriesMarker, Time, UTCTimestamp } from "lightweight-charts";
import type { ComponentChildren } from "preact";
import { useCallback, useEffect, useMemo, useState } from "preact/hooks";
import { int, signed } from "../../app/format";
import { usePoll } from "../../app/usePoll";
import { faded, scrollWithKeys, token } from "../../components/charts";
import { useFirst } from "../../components/useFirst";
import { useText } from "../../i18n";
import { type NewsStrings, useNewsText } from "../../i18n/news";
import { type FlowDay, getFlows, type Positions } from "./api";
import { Symbols } from "./Mood";
import { byDate, type KnownFlows, toneOf, yi } from "./rules";
import { band, drawn, reaching, useStack } from "./stack";

type Say = NewsStrings["flows"];

/** What foreign investors did, day by day, against the index. */
export function Flows({ positions, theme }: { positions: Positions; theme: string }) {
  const { lang } = useText();
  const { flows: say } = useNewsText();
  const [symbol, choose] = useState("");
  const { data, failed } = usePoll(
    useCallback((signal: AbortSignal) => getFlows(lang, symbol, signal), [lang, symbol]),
    60_000,
  );
  const net = positions.latest?.net_oi;
  return (
    <section class="panel flows">
      <div class="toolbar">
        <h2>{say.title}</h2>
        {typeof net === "number" && <small>{say.net(int(net))}</small>}
        {data?.available && <Symbols label={say.symbol} trend={data} onChoose={choose} />}
      </div>
      {!data ? (
        <p class="empty">{failed ? say.failed : say.loading}</p>
      ) : !data.available ? (
        <p class="notes pad">{say.notSet}</p>
      ) : (
        <>
          <Verdict flows={data} />
          {data.days.length + data.price.length > 0 && (
            <Days key={data.symbol} flows={data} theme={theme} />
          )}
          <Table flows={data} />
        </>
      )}
    </section>
  );
}

/** One plain line for the last week. */
function Verdict({ flows: { summary: s, thresholds } }: { flows: KnownFlows }) {
  const { flows: say, lots } = useNewsText();
  if (!s) return <p class="notes pad">{say.empty}</p>;
  const [label, tail, tone] = say.verdicts[s.verdict] ?? [say.unknown];
  const { in: into, out, buy, sell } = say.words;
  return (
    <p class="verdict">
      <b class={tone}>
        {label}
        {tail && ` (${tail})`}
      </b>
      <span class="soft" title={s.date}>
        {say.window(s.flow_days)}
      </span>
      <span>
        {say.futures}{" "}
        <Amount
          sum={s.flow}
          moved={Math.abs(s.flow_avg ?? 0) >= thresholds.hysteresis}
          say={(n) => lots(signed(n))}
          words={[into, out]}
        />
      </span>
      <span>
        {say.cash}{" "}
        <Amount
          sum={s.equity_flow}
          moved={Math.abs(s.equity_avg ?? 0) >= thresholds.equity_ntd}
          say={(n) => say.yi(yi(n))}
          words={[buy, sell]}
        />
      </span>
    </p>
  );
}

interface AmountProps {
  sum: number | null;
  /** Its daily average is more than W4 takes for noise. */
  moved: boolean;
  say: (sum: number) => string;
  words: [up: string, down: string];
}

function Amount({ sum, moved, say, words: [up, down] }: AmountProps) {
  const { flows } = useNewsText();
  if (sum === null) return <>—</>;
  if (!moved) return <span class="soft">{flows.flat(say(sum))}</span>;
  return (
    <b class={toneOf(sum)}>
      {sum > 0 ? up : down} {say(sum)}
    </b>
  );
}

function addSeries([price, futures, cash]: IChartApi[]) {
  const [up, down] = [token("--up"), token("--down")];
  const quiet = { priceLineVisible: false, lastValueVisible: false };
  const reach = { futures: 0, cash: 0 };
  const bars = (chart: IChartApi, at: () => number) =>
    chart.addHistogramSeries({ ...quiet, autoscaleInfoProvider: reaching(at) });
  const average = (chart: IChartApi) =>
    chart.addLineSeries({
      ...quiet,
      color: token("--ink"),
      lineWidth: 2,
      crosshairMarkerVisible: false,
    });
  const candles = price!.addCandlestickSeries({
    ...quiet,
    upColor: up,
    downColor: down,
    wickUpColor: up,
    wickDownColor: down,
    borderVisible: false,
  });
  const futuresBars = bars(futures!, () => reach.futures);
  const futuresAverage = average(futures!);
  const cashBars = bars(cash!, () => reach.cash);
  const cashAverage = average(cash!);
  const bands = { futures: band(), cash: band() };
  futuresBars.attachPrimitive(bands.futures);
  cashBars.attachPrimitive(bands.cash);
  return {
    lead: [candles, futuresBars, cashBars],
    candles,
    futuresBars,
    futuresAverage,
    cashBars,
    cashAverage,
    bands,
    reach,
  };
}

/** The days worth a mark, and what the mark stands for. */
const MARKS = {
  up: { shape: "arrowUp", position: "aboveBar", color: "--up" },
  down: { shape: "arrowDown", position: "belowBar", color: "--down" },
  hedge: { shape: "circle", color: "--warn" },
  pending: { shape: "circle", color: "--ink-soft" },
  settlement: { shape: "square", color: "--ink-soft" },
} as const;

function markOf(day: FlowDay): keyof typeof MARKS | null {
  if (day.kind === "vote") return day.decision === "trending-up" ? "up" : "down";
  if (day.kind === "hedge" || day.kind === "pending") return day.kind;
  return day.settlement ? "settlement" : null;
}

const EQUITY_UNIT = 1e8;

/** Three charts, one question each, on the same days. */
function Days({ flows, theme }: { flows: KnownFlows; theme: string }) {
  const text = useText();
  const { flows: say, lots } = useNewsText();
  const { thresholds: t } = flows;
  const dates = useMemo(() => byDate(flows), [flows]);
  const { root, stack, hovered, failed, open } = useStack(theme, addSeries);
  useEffect(() => {
    if (!stack) return;
    const { parts } = stack;
    const { times, flow, price } = dates;
    const column = (
      pick: (day: FlowDay) => number | null,
      colour?: (day: FlowDay, value: number) => string,
    ) =>
      drawn(
        times.map((time) => {
          const day = flow.get(time);
          const value = day ? pick(day) : null;
          if (value === null) return { time };
          return { time, value, ...(colour && { color: colour(day!, value) }) };
        }),
      );
    const side = (value: number) => (value >= 0 ? "--up" : "--down");
    parts.reach.futures = t.strong * 1.15;
    parts.reach.cash = (t.equity_ntd / EQUITY_UNIT) * 2;
    parts.candles.setData(drawn(times.map((time) => price.get(time) ?? { time })));
    // On a settlement day contracts expire, so the change is not all trading.
    parts.futuresBars.setData(
      column((d) => d.delta_oi, (d, v) => faded(side(v), d.settlement ? 0.35 : 0.85)),
    );
    parts.futuresAverage.setData(column((d) => d.flow_avg));
    parts.cashBars.setData(
      column((d) => d.equity_net && d.equity_net / EQUITY_UNIT, (_, v) => faded(side(v), 0.85)),
    );
    parts.cashAverage.setData(column((d) => d.equity_avg && d.equity_avg / EQUITY_UNIT));
    parts.bands.futures.set(t.hysteresis);
    parts.bands.cash.set(t.equity_ntd / EQUITY_UNIT);
    parts.futuresBars.setMarkers(
      flows.days.flatMap((day): SeriesMarker<Time>[] => {
        const mark = markOf(day);
        if (!mark) return [];
        const position = (day.delta_oi ?? 0) >= 0 ? "aboveBar" : "belowBar";
        const look = { position, ...MARKS[mark] } as const;
        return [{ ...look, time: day.time as UTCTimestamp, color: token(look.color), size: 0.7 }];
      }),
    );
    // A quarter on a wide screen, a month on a phone; the rest is a drag away.
    const span = root.current!.clientWidth < 600 ? 20 : 60;
    open(Math.max(0, times.length - span) - 0.5, times.length + 0.5);
  }, [stack, dates]);
  useEffect(() => {
    if (!stack) return;
    const { futuresBars } = stack.parts;
    const lines = [t.strong, -t.strong].map((price) =>
      futuresBars.createPriceLine({
        price,
        color: token("--ink-soft"),
        lineStyle: 2,
        lineWidth: 1,
        axisLabelVisible: false,
        title: "",
      }),
    );
    return () => {
      for (const line of lines) futuresBars.removePriceLine(line);
    };
  }, [stack, t.strong]);

  if (failed) return <p class="empty">{text.noLibrary}</p>;
  const at = hovered ?? dates.times.at(-1)!;
  const day = dates.flow.get(at);
  const bar = dates.price.get(at);
  const before = flows.price[flows.price.findIndex((p) => p.time === at) - 1];
  const keys = (e: KeyboardEvent) => stack && scrollWithKeys(e, stack.charts[0]!);
  const marks = new Set(flows.days.map(markOf));
  const average = (
    <span>
      <i class="line" />
      {say.average}
    </span>
  );
  return (
    <div ref={root} class="flow-days">
      <p class="read">
        <Name of={say.price} />
        {bar ? (
          <span>
            {say.close} <b>{int(bar.close)}</b>{" "}
            {before && <Signed value={bar.close - before.close} say={signed} />}
          </span>
        ) : (
          <span>{say.noPrice}</span>
        )}
      </p>
      <div class="plot" role="img" tabIndex={0} aria-label={say.price.join(", ")} onKeyDown={keys} />
      <p class="read">
        <Name of={say.oi} />
        {day && (
          <>
            <span>
              ΔOI <Signed value={day.delta_oi} say={(n) => lots(signed(n))} />
            </span>
            <span>
              {say.average} <Signed value={day.flow_avg} say={(n) => lots(signed(n))} />
            </span>
          </>
        )}
      </p>
      <div class="plot" role="img" aria-label={say.oi.join(", ")} />
      <p class="key">
        {(marks.has("up") || marks.has("down")) && (
          <span>
            <i class="up">▲</i>
            <i class="down">▼</i>
            {say.keys.vote}
          </span>
        )}
        {marks.has("hedge") && (
          <span>
            <i class="warn">●</i>
            {say.keys.hedge}
          </span>
        )}
        {marks.has("settlement") && (
          <span>
            <i>■</i>
            {say.keys.settlement}
          </span>
        )}
        {marks.has("pending") && (
          <span>
            <i>●</i>
            {say.keys.pending}
          </span>
        )}
        <span>
          <i class="zone" />
          {say.keys.band(int(t.hysteresis))}
        </span>
        <span>
          <i class="line dashed" />
          {say.keys.strong(int(t.strong))}
        </span>
        {average}
      </p>
      <p class="read">
        <Name of={say.equity} />
        {day && (
          <>
            <span>
              {say.day} <Signed value={day.equity_net} say={(n) => say.yi(yi(n))} />
            </span>
            <span>
              {say.average} <Signed value={day.equity_avg} say={(n) => say.yi(yi(n))} />
            </span>
          </>
        )}
      </p>
      <div class="plot" role="img" aria-label={say.equity.join(", ")} />
      <p class="key">
        <span>
          <i class="zone" />
          {say.keys.cashBand(int(t.equity_ntd / EQUITY_UNIT))}
        </span>
        {average}
      </p>
      <p class="read decided">
        <b>
          {new Date(at * 1000).toISOString().slice(0, 10)} (
          {say.weekdays[new Date(at * 1000).getUTCDay()]})
        </b>
        {day ? (
          <>
            <span>
              W4 <Decision day={day} say={say} />
            </span>
            <span>{day.reason_zh}</span>
            {day.settlement && <span class="warn">{say.settlementNote}</span>}
          </>
        ) : (
          <span>{say.noDay}</span>
        )}
      </p>
    </div>
  );
}

const Name = ({ of: [title, unit] }: { of: string[] }) => (
  <span>
    <b>{title}</b> {unit}
  </span>
);

const Signed = ({ value, say }: { value: number | null; say: (n: number) => string }) =>
  value === null ? <>—</> : <b class={toneOf(value)}>{say(value)}</b>;

function Decision({ day, say }: { day: FlowDay; say: Say }) {
  const tone = { "trending-up": "up", "trending-down": "down", "": undefined }[day.decision];
  if (day.kind === "hedge") return <b class="warn">{say.hedge}</b>;
  return <b class={tone}>{day.final ? day.decision_label : say.keys.pending}</b>;
}

/** The charts' figures without hovering, the newest day first. */
function Table({ flows }: { flows: KnownFlows }) {
  const { comma, flows: say } = useNewsText();
  const [shown, setShown] = useState(false);
  const { days, price, sources, symbol } = flows;
  const from = Object.entries(sources).map(([name, n]) => `${say.from[name] ?? name} ${n}`);
  return (
    <details class="by-date" onToggle={(e) => setShown(e.currentTarget.open)}>
      <summary>
        {say.table}{" "}
        <small>
          {days[0]
            ? say.made(days.length, from.join(comma), price.length, symbol || "—", days[0].date)
            : say.empty}
        </small>
      </summary>
      {shown && <Rows flows={flows} />}
    </details>
  );
}

function Rows({ flows }: { flows: KnownFlows }) {
  const { flows: say } = useNewsText();
  const { times, flow, price } = useMemo(() => byDate(flows), [flows]);
  const [listed, more] = useFirst(useMemo(() => times.toReversed(), [times]));
  const { columns: c } = say;
  const figure = (label: string, value: ComponentChildren) => (
    <td class="num" data-label={label}>
      {value}
    </td>
  );
  return (
    <>
      <table>
        <thead>
          <tr>
            <th>{c.date}</th>
            {[c.close, c.net, c.oi, c.oiAvg, c.cash, c.cashAvg].map((label) => (
              <th key={label} class="num">
                {label}
              </th>
            ))}
            <th>W4</th>
            <th>{c.reason}</th>
          </tr>
        </thead>
        <tbody>
          {listed.map((time) => {
            const day = flow.get(time);
            const bar = price.get(time);
            const change = (value: number | null | undefined, say: (n: number) => string) => (
              <Signed value={value ?? null} say={say} />
            );
            return (
              <tr key={time}>
                <td class="date">{new Date(time * 1000).toISOString().slice(0, 10)}</td>
                {figure(c.close, bar ? int(bar.close) : "—")}
                {figure(c.net, day?.net_oi == null ? "—" : int(day.net_oi))}
                {figure(c.oi, change(day?.delta_oi, signed))}
                {figure(c.oiAvg, change(day?.flow_avg, signed))}
                {figure(c.cash, change(day?.equity_net, yi))}
                {figure(c.cashAvg, change(day?.equity_avg, yi))}
                <td class="verdict-of" data-label="W4">
                  {day ? <Decision day={day} say={say} /> : "—"}
                  {day?.settlement && <small> {say.settlementMark}</small>}
                </td>
                <td class="reason wide">{day?.reason_zh}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {more}
    </>
  );
}
