import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import type { MarketDay } from "../api";
import { dayName, dayOpened, int, monthDay, signed } from "../app/format";
import { useText } from "../i18n";
import { Money } from "./Money";
import { clampView, type Day, ticks, type View, zoomView } from "./series";

interface Props {
  days: Day[];
  view: View;
  /** Left out where the chart neither zooms nor pans. */
  onView?: (view: View) => void;
  /** The same days in the other money, as a second total. */
  other?: { label: string; days: Day[] };
  /** A day was clicked, or chosen with Enter. */
  onPick?: (day: Day) => void;
  /** The day chosen, by its `night`. */
  picked?: string | null;
  /** Paper money, which has no costs taken off. */
  sim: boolean;
  /** The real figures are the account's own net. */
  account: boolean;
  /** The futures symbol of `day.market`, when it is drawn. */
  symbol?: string;
  /** The server's clock. */
  now: string;
}

const HEAD = 28;
const AXIS = 26;
const INSET = 8;

/** Maps a value range onto pixels, top to bottom. */
function scale(values: number[], top: number, height: number) {
  let [lo, hi] = [Math.min(...values), Math.max(...values)];
  if (lo === hi) [lo, hi] = [lo - 1, hi + 1];
  const y = (v: number) => top + INSET + ((hi - v) / (hi - lo)) * (height - 2 * INSET);
  return { y, marks: ticks(lo, hi, height > 110 ? 4 : 3).map((v) => ({ v, y: y(v) })) };
}

/** A column from the zero line, rounded at its far end. */
function column(x: number, width: number, zero: number, tip: number): string {
  const up = tip < zero ? 1 : -1;
  const end = Math.abs(tip - zero) < 1 ? zero - up : tip;
  const r = Math.min(3, width / 2, Math.abs(end - zero));
  return `M${x},${zero}V${end + up * r}Q${x},${end} ${x + r},${end}H${x + width - r}Q${x + width},${end} ${x + width},${end + up * r}V${zero}Z`;
}

function candle(x: number, half: number, m: MarketDay, y: (price: number) => number): string {
  return `M${x},${y(m.high)}V${y(m.low)}M${x - half},${y(m.open)}H${x + half}V${y(m.close)}H${x - half}Z`;
}

/**
 * One column per trading day over the running total, on one time axis.
 * The crosshair sticks to the nearest day; the headings read that day out.
 * Mouse: wheel zooms, drag pans. Touch: one finger reads, two zoom and pan.
 * Keyboard: arrows, Home, End; Enter picks a day where days can be picked.
 */
export function PnlChart(props: Props) {
  const { days, view, onView, other, onPick, picked, sim, account, symbol, now } = props;
  const text = useText();
  const box = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
  const [read, setRead] = useState<string | null>(null);
  useLayoutEffect(() => {
    const fit = () => setWidth(box.current!.clientWidth);
    fit();
    const watch = new ResizeObserver(fit);
    watch.observe(box.current!);
    return () => watch.disconnect();
  }, []);

  const phone = width < 560;
  const dayHeight = phone ? 100 : 136;
  const totalTop = HEAD + dayHeight + HEAD;
  const totalHeight = phone ? 124 : 180;
  const bottom = totalTop + totalHeight;

  const first = Math.max(0, Math.ceil(view.from));
  const last = Math.min(days.length - 1, Math.floor(view.to));
  const shown = days.slice(first, last + 1);
  const perDay = scale([0, ...shown.map((d) => d.pnl)], HEAD, dayHeight);
  const totals = [...shown, ...(other?.days.slice(first, last + 1) ?? [])];
  const total = scale(totals.map((d) => d.total), totalTop, totalHeight);
  const candles = symbol ? shown.flatMap((d) => d.market ?? []) : [];
  const price = candles.length
    ? scale(candles.flatMap((m) => [m.low, m.high]), totalTop, totalHeight)
    : null;

  const gutter = (marks: { v: number }[]) =>
    10 + 7 * Math.max(0, ...marks.map(({ v }) => int(v).length));
  const left = price ? gutter(price.marks) : 0;
  const right = width - gutter([...perDay.marks, ...total.marks]);
  const step = (right - left) / (view.to - view.from);
  const x = (i: number) => left + (i - view.from) * step;
  const bar = Math.max(1, Math.min(22, step - 3));

  const hovered = days.findIndex((d) => d.day === read);
  const day = days[hovered] ?? days.at(-1)!;
  const cursor = hovered < first || hovered > last ? null : hovered;

  // Several moves can arrive between two renders, so they build on this.
  const live = useRef(view);
  live.current = view;
  const move = (next: View) => {
    const { from, to } = clampView(next, days.length);
    if (!onView || (from === live.current.from && to === live.current.to)) return;
    live.current = { from, to };
    onView(live.current);
  };
  const pan = (by: number) => move({ from: live.current.from + by, to: live.current.to + by });
  const zoom = (at: number, by: number) => move(zoomView(live.current, at, by, days.length));
  const indexAt = (clientX: number) =>
    live.current.from + (clientX - box.current!.getBoundingClientRect().left - left) / step;
  const readAt = (index: number) => {
    const { from, to } = live.current;
    const nearest = Math.round(Math.min(Math.max(index, Math.ceil(from)), Math.floor(to)));
    setRead(days[nearest]?.day ?? null);
  };

  const wheel = useRef<(e: WheelEvent) => void>(() => {});
  wheel.current = (e) => {
    const was = live.current;
    if (Math.abs(e.deltaX) > Math.abs(e.deltaY)) pan(e.deltaX / step);
    else zoom(indexAt(e.clientX), Math.exp(e.deltaY * 0.0015));
    // At its limits the chart lets the page scroll.
    if (was.from !== live.current.from || was.to !== live.current.to) e.preventDefault();
  };
  useEffect(() => {
    const onWheel = (e: WheelEvent) => wheel.current(e);
    const target = box.current!;
    target.addEventListener("wheel", onWheel, { passive: false });
    return () => target.removeEventListener("wheel", onWheel);
  }, []);

  const held = useRef(new Map<number, number>());
  const onPointerMove = (e: PointerEvent) => {
    const was = held.current.get(e.pointerId);
    if (was === undefined) return readAt(indexAt(e.clientX));
    const other = [...held.current].find(([id]) => id !== e.pointerId)?.[1];
    held.current.set(e.pointerId, e.clientX);
    if (other !== undefined) {
      const spread = Math.max(1, Math.abs(e.clientX - other));
      zoom(indexAt(other), Math.max(1, Math.abs(was - other)) / spread);
      return;
    }
    if (e.pointerType === "mouse") pan((was - e.clientX) / step);
    readAt(indexAt(e.clientX));
  };
  const release = (e: PointerEvent) => held.current.delete(e.pointerId);

  const onKeyDown = (e: KeyboardEvent) => {
    if (onPick && hovered >= 0 && (e.key === "Enter" || e.key === " ")) {
      e.preventDefault();
      return onPick(day);
    }
    const at = hovered < 0 ? days.length : hovered;
    const to = { ArrowLeft: at - 1, ArrowRight: at + 1, Home: 0, End: days.length - 1 }[e.key];
    if (to === undefined) return;
    e.preventDefault();
    const next = Math.min(Math.max(0, to), days.length - 1);
    const { from, to: end } = live.current;
    if (next < from) pan(next - 0.5 - from);
    else if (next > end) pan(next + 0.5 - end);
    setRead(days[next]!.day);
  };

  // One more on each side: part of it may reach into view.
  const drawn = days
    .map((d, i) => [d, i] as const)
    .slice(Math.max(0, first - 1), last + 2);
  const strong = (d: Day, i: number) => (d.current || i === cursor ? "now" : "");
  const guessed = account ? day.estimated : 0;
  const leftOut = day.missing + day.estimated - guessed;
  const name = (d: Day) => dayName(text, d.night, d.day, now);
  const every = Math.ceil((phone ? 52 : 64) / step);
  const line = (of: Day[]) => of.map((d, i) => `${x(i)},${total.y(d.total)}`).join(" ");
  const chosen = picked ? days.findIndex((d) => d.night === picked) : -1;
  const beside = other?.days[hovered < 0 ? days.length - 1 : hovered];
  return (
    <div
      class="pnl-chart"
      ref={box}
      style={{ height: `${bottom + AXIS}px` }}
      role="slider"
      tabIndex={0}
      aria-label={text.pnl.label}
      aria-valuemin={0}
      aria-valuemax={days.length - 1}
      aria-valuenow={hovered < 0 ? days.length - 1 : hovered}
      aria-valuetext={`${name(day)} ${day.known ? signed(day.pnl) : "—"}, ${text.pnl.total} ${signed(day.total)}`}
      onKeyDown={onKeyDown}
      onBlur={() => setRead(null)}
      onPointerDown={(e) => {
        held.current.set(e.pointerId, e.clientX);
        e.currentTarget.setPointerCapture(e.pointerId);
        if (e.pointerType !== "mouse") readAt(indexAt(e.clientX));
      }}
      onPointerMove={onPointerMove}
      onPointerUp={release}
      onClick={() => cursor !== null && onPick?.(day)}
      onPointerCancel={release}
      onPointerLeave={(e) => e.pointerType === "mouse" && setRead(null)}
    >
      <p class="chart-head" title={sim ? text.pnl.daySimTip : text.lead.costs}>
        {/* On a phone the day being read needs the whole line. */}
        {!(phone && cursor !== null) && <span>{sim ? text.pnl.daySim : text.pnl.day}</span>}
        {cursor !== null && (
          <>
            <b>{name(day)}</b>
            <Money value={day.known ? day.pnl : null} />
            {onPick && day.trades > 0 && <span>({day.trades})</span>}
            {leftOut > 0 && <span class="warn">{text.excluded(leftOut)}</span>}
            {guessed > 0 && <span class="warn">{text.estimates(guessed)}</span>}
          </>
        )}
      </p>
      <p class="chart-head" style={{ top: `${HEAD + dayHeight}px` }}>
        <span>{text.pnl.total}</span>
        <Money value={day.total} />
        {beside && (
          <span class="other">
            {other!.label} <Money value={beside.total} />
          </span>
        )}
        {symbol && day.market && (
          <span class="market-read">
            {symbol} {int(day.market.close)}{" "}
            {day.market.change === null ? text.pnl.noChange : <Money value={day.market.change} />}
          </span>
        )}
      </p>
      {width > 0 && (
        <svg width={width} height={bottom + AXIS} aria-hidden="true">
          <clipPath id="per-day">
            <rect x={left} y={HEAD} width={right - left} height={dayHeight} />
          </clipPath>
          <clipPath id="running-total">
            <rect x={left} y={totalTop} width={right - left} height={totalHeight} />
          </clipPath>
          {chosen >= 0 && (
            <rect
              class="picked"
              x={x(chosen) - Math.max(bar, 8) / 2 - 2}
              y={HEAD}
              width={Math.max(bar, 8) + 4}
              height={bottom - HEAD}
            />
          )}
          {[...perDay.marks, ...total.marks].map((mark) => (
            <g key={mark.y}>
              <line class={mark.v ? "grid" : "zero"} x1={left} x2={right} y1={mark.y} y2={mark.y} />
              <text x={width} y={mark.y} dy="0.35em" text-anchor="end">
                {int(mark.v)}
              </text>
            </g>
          ))}
          {price?.marks.map((mark) => (
            <text key={mark.v} x="0" y={mark.y} dy="0.35em">
              {int(mark.v)}
            </text>
          ))}
          <g clip-path="url(#per-day)">
            {drawn.map(
              ([d, i]) =>
                d.pnl !== 0 && (
                  <path
                    key={d.day}
                    class={`${d.pnl > 0 ? "up" : "down"} ${strong(d, i)}`}
                    d={column(x(i) - bar / 2, bar, perDay.y(0), perDay.y(d.pnl))}
                  />
                ),
            )}
          </g>
          <g clip-path="url(#running-total)">
            {price &&
              drawn.map(
                ([d, i]) =>
                  d.market && (
                    <path
                      key={d.day}
                      class={`candle ${(d.market.change ?? d.market.close - d.market.open) >= 0 ? "up" : "down"} ${strong(d, i)}`}
                      d={candle(x(i), bar / 3, d.market, price.y)}
                    />
                  ),
              )}
            {other && <polyline class="total other" points={line(other.days)} />}
            <polyline class="total" points={line(days)} />
          </g>
          {shown.map((d, i) => {
            const at = x(first + i);
            if ((last - first - i) % every || at < left + 16) return null;
            return (
              <text key={d.day} x={at} y={bottom + 18} text-anchor="middle">
                {dayOpened(d.day, now) ? monthDay(d.day) : text.session.nightTick(monthDay(d.night))}
              </text>
            );
          })}
          {cursor !== null && (
            <g class="cross" style={{ transform: `translateX(${x(cursor)}px)` }}>
              <line y1={HEAD} y2={HEAD + dayHeight} />
              <line y1={totalTop} y2={bottom} />
            </g>
          )}
          {(cursor ?? last) >= 0 && (
            <circle
              class="dot"
              r="4.5"
              style={{
                transform: `translate(${x(cursor ?? last)}px, ${total.y(days[cursor ?? last]!.total)}px)`,
              }}
            />
          )}
        </svg>
      )}
    </div>
  );
}
