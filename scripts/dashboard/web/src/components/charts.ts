import type * as Library from "lightweight-charts";
import type { DeepPartial, ChartOptions } from "lightweight-charts";
import { useEffect, useState } from "preact/hooks";
import { int } from "../app/format";

export type Charts = typeof Library;

declare global {
  interface Window {
    LightweightCharts?: Charts;
  }
}

/** The pinned build, kept out of the bundles; the dev server has only the
    current page's address for it. */
const FILE = import.meta.env.DEV
  ? "/static/lwc.js"
  : `${import.meta.env.BASE_URL}vendor/lightweight-charts-4.1.3.js`;

let loading: Promise<Charts> | undefined;

function load(): Promise<Charts> {
  loading ??= new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = FILE;
    script.onload = () => resolve(window.LightweightCharts!);
    script.onerror = () => {
      loading = undefined;
      script.remove();
      reject(new Error(`${FILE} did not load`));
    };
    document.head.append(script);
  });
  return loading;
}

/** lightweight-charts, loaded with the first chart that needs it. */
export function useCharts(): { charts: Charts | null; failed: boolean } {
  const [state, setState] = useState<{ charts: Charts | null; failed: boolean }>({
    charts: window.LightweightCharts ?? null,
    failed: false,
  });
  useEffect(() => {
    if (state.charts) return;
    let gone = false;
    load().then(
      (charts) => gone || setState({ charts, failed: false }),
      () => gone || setState({ charts: null, failed: true }),
    );
    return () => {
      gone = true;
    };
  }, []);
  return state;
}

/** A design token's current value: canvas cannot read CSS variables. */
export const token = (name: string) =>
  getComputedStyle(document.documentElement).getPropertyValue(name).trim();

/** What every chart shares, in the current theme. */
export function look(lang: string): DeepPartial<ChartOptions> {
  const edge = token("--edge");
  return {
    autoSize: true,
    layout: {
      background: { color: "transparent" },
      textColor: token("--ink-soft"),
      fontFamily: getComputedStyle(document.body).fontFamily,
    },
    grid: { vertLines: { visible: false }, horzLines: { color: edge } },
    rightPriceScale: { borderVisible: false },
    timeScale: { borderColor: edge, timeVisible: true, secondsVisible: false },
    localization: { locale: lang === "zh" ? "zh-TW" : "en-US", dateFormat: "yyyy-MM-dd", priceFormatter: int },
    // A finger moving up or down scrolls the page.
    handleScroll: { vertTouchDrag: false },
  };
}
