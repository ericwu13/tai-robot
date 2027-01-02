import type {
  AutoscaleInfo,
  IChartApi,
  ISeriesApi,
  ISeriesPrimitivePaneRenderer,
  ISeriesPrimitivePaneView,
  LogicalRange,
  SeriesAttachedParameter,
  SeriesType,
  Time,
} from "lightweight-charts";
import { useEffect, useRef, useState } from "preact/hooks";
import { faded, look, token, useCharts } from "../../components/charts";
import { useText } from "../../i18n";

/** The library types times as its own brand of number. */
export const drawn = (points: { time: number }[]) => points as never[];

interface Stack<Parts> {
  charts: IChartApi[];
  parts: Parts;
  /** Moves all of them to a span of time slots. */
  show: (range: LogicalRange) => void;
}

/**
 * Small charts one under the other, sharing one time axis: a drag or a hover
 * moves them all. They fill the `.plot` boxes inside `root`. Every chart has to
 * hold every time, with gaps where it has no value, so that they line up.
 * `build` adds the series; `lead` is the one in each chart that carries the
 * crosshair.
 */
export function useStack<Parts extends { lead: ISeriesApi<SeriesType>[] }>(
  theme: string,
  build: (charts: IChartApi[]) => Parts,
) {
  const { lang } = useText();
  const { charts: library, failed } = useCharts();
  const root = useRef<HTMLDivElement>(null);
  const view = useRef<LogicalRange | null>(null);
  const [stack, setStack] = useState<Stack<Parts> | null>(null);
  const [hovered, setHovered] = useState<number | null>(null);
  useEffect(() => {
    if (!library) return;
    const boxes = [...root.current!.querySelectorAll<HTMLElement>(".plot")];
    const charts = boxes.map((box, i) => {
      const axis = i === boxes.length - 1;
      const chart = library.createChart(box, look(lang));
      const line = { color: token("--ink-soft"), style: 0, width: 1, labelVisible: axis } as const;
      chart.applyOptions({
        rightPriceScale: { minimumWidth: 72, scaleMargins: { top: 0.12, bottom: 0.08 } },
        timeScale: { visible: axis, rightOffset: 1 },
        crosshair: { horzLine: { visible: false, labelVisible: false }, vertLine: line },
      });
      return chart;
    });
    const parts = build(charts);
    setStack({ charts, parts, show: link(charts, parts.lead, setHovered) });
    return () => {
      // Another theme or language draws them anew, over the same span.
      view.current = charts[0]!.timeScale().getVisibleLogicalRange();
      setStack(null);
      setHovered(null);
      for (const chart of charts) chart.remove();
    };
  }, [library, theme, lang]);

  const opened = useRef<Stack<Parts> | null>(null);
  /** Shows `from` to `to` once; after that the charts stay where they are. */
  const open = (from: number, to: number) => {
    if (!stack || opened.current === stack) return;
    opened.current = stack;
    stack.show(view.current ?? ({ from, to } as LogicalRange));
  };
  return { root, stack, hovered, failed, open };
}

const same = (a: LogicalRange | undefined, b: LogicalRange) =>
  !!a && Math.abs(a.from - b.from) < 0.05 && Math.abs(a.to - b.to) < 0.05;

/** Keeps the charts on the same span and under one crosshair. Returns what
    moves all of them. */
function link(
  charts: IChartApi[],
  lead: ISeriesApi<SeriesType>[],
  onHover: (time: number | null) => void,
) {
  // A chart reports its span a frame later, also one it was given. Passing
  // that on would push the chart under the pointer back to where it was.
  const given: (LogicalRange | undefined)[] = [];
  const show = (range: LogicalRange, except = -1) =>
    charts.forEach((chart, i) => {
      if (i === except) return;
      given[i] = range;
      chart.timeScale().setVisibleLogicalRange(range);
    });
  let busy = false;
  charts.forEach((source, n) => {
    source.timeScale().subscribeVisibleLogicalRangeChange((range) => {
      if (!range) return;
      const own = !same(given[n], range);
      given[n] = undefined;
      if (own) show(range, n);
    });
    source.subscribeCrosshairMove(({ point, time, sourceEvent }) => {
      // Moved by one of the others.
      if (busy || (point && !sourceEvent)) return;
      const at = point ? time : undefined;
      busy = true;
      charts.forEach((chart, i) => {
        if (i === n) return;
        if (at === undefined) chart.clearCrosshairPosition();
        else chart.setCrosshairPosition(0, at, lead[i]!);
      });
      busy = false;
      onHover((at as number | undefined) ?? null);
    });
  });
  return show;
}

/** A scale that always reaches `-at` and `at`. */
export const reaching =
  (at: () => number) =>
  (own: () => AutoscaleInfo | null): AutoscaleInfo => {
    const { minValue, maxValue } = own()?.priceRange ?? { minValue: 0, maxValue: 0 };
    return {
      priceRange: { minValue: Math.min(minValue, -at()), maxValue: Math.max(maxValue, at()) },
      // Room for the markers; the library's own would squeeze the bars.
      margins: { above: 18, below: 18 },
    };
  };

/** The grey zone around zero that does not count, drawn under a series. */
export function band() {
  const colour = faded("--ink-soft", 0.16);
  let edge = 0;
  let on: SeriesAttachedParameter<Time> | undefined;
  const draw: ISeriesPrimitivePaneRenderer["draw"] = (target) => {
    const [top, bottom] = [edge, -edge].map((price) => on?.series.priceToCoordinate(price) ?? null);
    if (top == null || bottom == null) return;
    target.useBitmapCoordinateSpace(({ context, bitmapSize, verticalPixelRatio: ratio }) => {
      context.fillStyle = colour;
      context.fillRect(0, Math.round(top * ratio), bitmapSize.width, Math.round((bottom - top) * ratio));
    });
  };
  const views: ISeriesPrimitivePaneView[] = [{ zOrder: () => "bottom", renderer: () => ({ draw }) }];
  return {
    attached: (param: SeriesAttachedParameter<Time>) => {
      on = param;
    },
    paneViews: () => views,
    set: (to: number) => {
      edge = to;
      on?.requestUpdate();
    },
  };
}
