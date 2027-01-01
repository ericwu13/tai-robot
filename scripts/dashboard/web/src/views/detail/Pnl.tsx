import { useCallback, useEffect, useRef } from "preact/hooks";
import { type Bot, type BotDetail, getBotPnl, type PnlPoint } from "../../api";
import { maybeReal } from "../../app/bots";
import { int, signed } from "../../app/format";
import { usePoll } from "../../app/usePoll";
import { useSwitch } from "../../app/useSetting";
import { look, token, useCharts } from "../../components/charts";
import { PnlChart } from "../../components/PnlChart";
import { rangeView, toDays } from "../../components/series";
import { useText } from "../../i18n";
import { useDetailText } from "../../i18n/detail";
import type { Picked } from "./Detail";

interface Props {
  bot: Bot;
  equity: BotDetail["equity"];
  now: string;
  theme: string;
  /** The night whose trading day is chosen. */
  picked: string | null;
  onPick: (day: Picked | null) => void;
}

/** Since this deploy: by trading day, and trade by trade. */
export function Pnl({ bot, equity, now, theme, picked, onPick }: Props) {
  const text = useText();
  const { pnl: say, figures } = useDetailText();
  const [market, setMarket] = useSwitch("pnlMarket", true);
  const history = usePoll(
    useCallback((signal: AbortSignal) => getBotPnl(bot.id, market, signal), [bot.id, market]),
    60_000,
  );
  const points = history.data?.points ?? [];
  // Both records are drawn once there is a real one; the money made now leads.
  const both = points.some((p) => p.real > 0);
  const sim = !both || !maybeReal(bot.trading_mode);
  const days = history.data ? toDays(history.data, sim ? "sim" : "real") : [];
  return (
    <section class="panel pnl">
      <div class="by-day">
        <div class="toolbar">
          <h2>{say.title}</h2>
          <small>{say.hint}</small>
          <label class="check" title={say.marketTip}>
            <input
              type="checkbox"
              checked={market}
              onChange={(e) => setMarket(e.currentTarget.checked)}
            />
            {text.pnl.market}
          </label>
        </div>
        {days.length > 0 ? (
          <PnlChart
            days={days}
            view={rangeView(days, "all")}
            other={
              both
                ? {
                    label: sim ? figures.real : figures.sim,
                    days: toDays(history.data!, sim ? "real" : "sim"),
                  }
                : undefined
            }
            onPick={({ night, day }) =>
              onPick(
                night === picked
                  ? null
                  : { night, day, traded: points.some((p) => p.session === night) },
              )
            }
            picked={picked}
            sim={sim}
            account={false}
            symbol={market ? history.data?.market?.symbol : undefined}
            now={now}
          />
        ) : (
          <p class="empty">
            {history.data ? text.pnl.empty : history.failed ? text.pnl.failed : text.market.loading}
          </p>
        )}
        <RealNotes points={points} />
      </div>
      <div class="by-trade">
        <h3>{say.byTrade}</h3>
        {equity.length > 0 ? (
          <Curve equity={equity} theme={theme} />
        ) : (
          <p class="empty">{text.pnl.empty}</p>
        )}
      </div>
    </section>
  );
}

/** What the real line leaves out, said whenever there is something. */
function RealNotes({ points }: { points: PnlPoint[] }) {
  const { pnl: say } = useDetailText();
  const sum = (of: "estimated" | "unreliable" | "missing") => points.reduce((n, p) => n + p[of], 0);
  const [estimated, unreliable, missing] = [sum("estimated"), sum("unreliable"), sum("missing")];
  const last = points.at(-1);
  if (!last || !(estimated + unreliable + missing)) return null;
  return (
    <p class="notes">
      <span>{say.excluded(estimated, unreliable, missing)}</span>
      {last.real_est_cumulative !== last.real_cumulative && (
        <span title={say.withEstimatesTip}>{say.withEstimates(signed(last.real_est_cumulative))}</span>
      )}
    </p>
  );
}

/** The running total at every exit. */
function Curve({ equity, theme }: Pick<Props, "equity" | "theme">) {
  const text = useText();
  const { lang } = text;
  const { pnl: say } = useDetailText();
  const { charts, failed } = useCharts();
  const box = useRef<HTMLDivElement>(null);
  const draw = useRef(() => {});
  const latest = useRef(equity);
  latest.current = equity;
  useEffect(() => {
    if (!charts) return;
    const chart = charts.createChart(box.current!, {
      ...look(lang),
      handleScroll: false,
      handleScale: false,
    });
    const line = chart.addLineSeries({
      color: token("--ink"),
      lineWidth: 2,
      priceLineVisible: false,
      lastValueVisible: false,
    });
    line.createPriceLine({
      price: 0,
      color: token("--edge-strong"),
      lineWidth: 1,
      lineStyle: 0,
      axisLabelVisible: false,
    });
    draw.current = () => {
      line.setData(latest.current as never[]);
      chart.timeScale().fitContent();
    };
    draw.current();
    return () => {
      draw.current = () => {};
      chart.remove();
    };
  }, [charts, theme, lang]);
  useEffect(() => draw.current(), [equity.length, equity.at(-1)?.value]);
  if (failed) return <p class="empty">{text.noLibrary}</p>;
  return (
    <div
      ref={box}
      class="plot"
      role="img"
      aria-label={`${say.byTrade}: ${int(equity.at(-1)!.value)}`}
    />
  );
}
