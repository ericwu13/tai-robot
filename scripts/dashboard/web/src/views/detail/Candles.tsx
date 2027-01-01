import type {
  IChartApi,
  ISeriesApi,
  LogicalRange,
  SeriesMarker,
  Time,
  UTCTimestamp,
} from "lightweight-charts";
import { useEffect, useMemo, useRef, useState } from "preact/hooks";
import type { Bot, Candle, Marker, RegimeDetail } from "../../api";
import { int, signed } from "../../app/format";
import { look, token, useCharts } from "../../components/charts";
import { RegimeName } from "../../components/chips";
import { Money } from "../../components/Money";
import { Seg } from "../../components/Seg";
import { useText } from "../../i18n";
import { useDetailText } from "../../i18n/detail";
import { aggregate, INTERVALS, type Interval, lastAt, OPENING } from "./bars";
import { useBars } from "./useBars";

interface Props {
  bot: Bot;
  /** The classifications behind the coloured band; null for a bot without. */
  band: RegimeDetail["band"] | null;
  theme: string;
}

/** What the bot saw and where it traded. */
export function Candles({ bot, band, theme }: Props) {
  const text = useText();
  const { candles: say } = useDetailText();
  const { series, loaded, failed, loadingOlder, loadOlder } = useBars(bot.id);
  const [interval, choose] = useState<Interval>(
    () => INTERVALS.find((n) => n === bot.interval_s) ?? 60,
  );
  const candles = useMemo(() => aggregate(series.bars, interval), [series.bars, interval]);
  return (
    <section class="panel candles">
      <div class="toolbar">
        <h2>{say.title}</h2>
        <Seg
          name="interval"
          legend={say.interval}
          value={`${interval}`}
          onChange={(next) => choose(Number(next) as Interval)}
          options={INTERVALS.map((n) => ({ value: `${n}`, label: say.intervals[n] }))}
        />
        <small title={say.legendTip}>{say.legend}</small>
        {band && (
          <small class="band-legend">
            {say.band}
            {["trending-up", "trending-down", "range-bound", "transitional"].map((regime) => (
              <span key={regime} data-regime={regime}>
                {text.regime.names[regime]}
              </span>
            ))}
          </small>
        )}
        {loadingOlder && <small role="status">{say.older}</small>}
      </div>
      {candles.length > 0 ? (
        <Plot
          bot={bot}
          candles={candles}
          interval={interval}
          markers={series.markers}
          band={band}
          theme={theme}
          onLeftEdge={loadOlder}
        />
      ) : (
        <p class="empty">{loaded ? say.empty : failed ? say.failed : say.loading}</p>
      )}
    </section>
  );
}

const REGIME_COLOUR: Record<string, string> = {
  "trending-up": "--up",
  "trending-down": "--down",
  "range-bound": "--action",
  transitional: "--warn",
};

interface PlotProps extends Props {
  candles: Candle[];
  interval: Interval;
  markers: Marker[];
  onLeftEdge: () => void;
}

interface Drawing {
  chart: IChartApi;
  candles: ISeriesApi<"Candlestick">;
  band: ISeriesApi<"Histogram">;
  /** What is on screen now. */
  drawn: { interval: number; candles: Point[]; band: Point[] };
}

/** The library types times as its own brand of number. */
const at = (time: number) => time as UTCTimestamp;

function Plot({ bot, candles, interval, markers, band, theme, onLeftEdge }: PlotProps) {
  const text = useText();
  const { candles: say } = useDetailText();
  const { charts, failed } = useCharts();
  const box = useRef<HTMLDivElement>(null);
  const [drawing, setDrawing] = useState<Drawing | null>(null);
  const [read, setRead] = useState<number | null>(null);
  const leftEdge = useRef(onLeftEdge);
  leftEdge.current = onLeftEdge;

  useEffect(() => {
    if (!charts) return;
    const chart = charts.createChart(box.current!);
    const series = chart.addCandlestickSeries({ borderVisible: false });
    chart.priceScale("right").applyOptions({ scaleMargins: { top: 0.08, bottom: 0.08 } });
    const strip = chart.addHistogramSeries({
      priceScaleId: "band",
      lastValueVisible: false,
      priceLineVisible: false,
    });
    strip.priceScale().applyOptions({ scaleMargins: { top: 0.97, bottom: 0 }, visible: false });
    // Near the left edge, older days load. What ends the chain is the shift
    // below: the view moves right by what was put in front of it.
    chart.timeScale().subscribeVisibleLogicalRangeChange((range) => {
      if (range && range.from < 40) leftEdge.current();
    });
    chart.subscribeCrosshairMove(({ time }) => setRead(time ? (time as number) : null));
    setDrawing({
      chart,
      candles: series,
      band: strip,
      drawn: { interval: 0, candles: [], band: [] },
    });
    return () => {
      setDrawing(null);
      chart.remove();
    };
  }, [charts]);

  useEffect(() => {
    if (!drawing) return;
    drawing.chart.applyOptions(look(text.lang));
    const [upColor, downColor] = [token("--up"), token("--down")];
    drawing.candles.applyOptions({
      upColor,
      downColor,
      wickUpColor: upColor,
      wickDownColor: downColor,
    });
  }, [drawing, theme, text]);

  useEffect(() => {
    if (!drawing) return;
    // Another interval shares nothing with what is drawn.
    const drawn =
      interval === drawing.drawn.interval ? drawing.drawn : { candles: [], band: [] };
    const scale = drawing.chart.timeScale();
    const view = scale.getVisibleLogicalRange();
    const first = drawn.candles[0]?.time;
    // How many candles came in front; -1 when this is not the same series.
    const moved = first ? lastAt(candles, first) : -1;
    const colours = band ? bandOf(candles, band) : [];
    put(drawing.candles, drawn.candles, candles);
    put(drawing.band, drawn.band, colours);
    drawing.drawn = { interval, candles, band: colours };
    drawing.candles.setMarkers(
      markers.map((marker): SeriesMarker<Time> => {
        // Markers must sit on a candle.
        const time = at(candles[Math.max(0, lastAt(candles, marker.time))]!.time);
        const { long, price, pnl } = marker;
        return marker.kind === "entry"
          ? {
              time,
              position: long ? "belowBar" : "aboveBar",
              shape: long ? "arrowUp" : "arrowDown",
              color: token(long ? "--up" : "--down"),
              text: say.entry(text.sides[long ? "LONG" : "SHORT"]!, int(price)),
            }
          : {
              time,
              position: long ? "aboveBar" : "belowBar",
              shape: long ? "arrowDown" : "arrowUp",
              color: token("--ink-soft"),
              text: say.exit(signed(pnl ?? 0)),
            };
      }),
    );
    const last = candles.length - 1;
    if (moved < 0)
      scale.setVisibleLogicalRange({ from: Math.max(0, last - OPENING[interval]), to: last + 3 });
    else if (moved > 0 && view) scale.setVisibleLogicalRange(shift(view, moved));
  }, [drawing, candles, markers, band, theme, text]);

  const { position } = bot;
  const entry = position?.real_entry_price || position?.entry_price || 0;
  useEffect(() => {
    if (!drawing || !entry) return;
    const line = drawing.candles.createPriceLine({
      price: entry,
      color: token("--ink-soft"),
      lineWidth: 1,
      lineStyle: 2,
      title: text.sides[position!.side] ?? position!.side,
    });
    return () => drawing.candles.removePriceLine(line);
  }, [drawing, entry, position?.side, theme, text]);

  const shown = candles[read === null ? candles.length - 1 : lastAt(candles, read)];
  const regime = band && shown && band[lastAt(band, shown.time)]?.regime;
  return (
    <>
      <p class="read">
        {shown && (
          <>
            <b>{new Date(shown.time * 1000).toISOString().slice(5, 16).replace("T", " ")}</b>
            {[shown.open, shown.high, shown.low, shown.close].map((price, i) => (
              <span key={i}>
                {say.ohlc[i]} <b>{int(price)}</b>
              </span>
            ))}
            <Money value={shown.close - shown.open} />
            {regime && <RegimeName regime={regime} />}
          </>
        )}
      </p>
      {failed ? (
        <p class="empty">{say.noLibrary}</p>
      ) : (
        <div
          ref={box}
          class="plot"
          role="img"
          tabIndex={0}
          aria-label={say.label(bot.bot_name)}
          onKeyDown={(e) => {
            const scale = drawing?.chart.timeScale();
            if (e.key === "End") scale?.scrollToRealTime();
            else if (e.key === "ArrowLeft") scale?.scrollToPosition(scale.scrollPosition() - 12, false);
            else if (e.key === "ArrowRight") scale?.scrollToPosition(scale.scrollPosition() + 12, false);
            else return;
            e.preventDefault();
          }}
        />
      )}
    </>
  );
}

const shift = ({ from, to }: LogicalRange, by: number) => ({ from: from + by, to: to + by });

/** A candle or a piece of the band. */
type Point = { time: number; open?: number; high?: number; low?: number; close?: number; color?: string };

const same = (a: Point, b?: Point) =>
  a === b ||
  (a.time === b?.time &&
    a.close === b.close &&
    a.high === b.high &&
    a.low === b.low &&
    a.open === b.open &&
    a.color === b.color);

/** Draws only the end when nothing before it changed: a full redraw of weeks of
    candles every ten seconds would stutter. */
function put(series: ISeriesApi<"Candlestick" | "Histogram">, was: Point[], next: Point[]) {
  let kept = 0;
  while (kept < was.length && same(was[kept]!, next[kept])) kept++;
  const redraw = !was.length || kept < was.length - 1 || next.length - kept > 500;
  if (redraw) series.setData(next as never[]);
  else for (const point of next.slice(kept)) series.update(point as never);
}

/** The regime in force at each candle, as a thin strip along the bottom. */
function bandOf(candles: Candle[], band: RegimeDetail["band"]): Point[] {
  const colours = new Map(
    band.map(({ regime }) => [regime, token(REGIME_COLOUR[regime] ?? "--ink-soft")]),
  );
  const out: (Point & { value: number })[] = [];
  let i = -1;
  for (const { time } of candles) {
    while (band[i + 1] && band[i + 1]!.time <= time) i++;
    if (i >= 0) out.push({ time, value: 1, color: colours.get(band[i]!.regime) });
  }
  return out;
}
