interface Props {
  value: number | null;
  /** What either end stands for. */
  span: number;
  ticks: { at: number | null; dotted?: boolean }[];
  title: string;
}

/** A line filled from zero in the middle to a value, past the thresholds that count. */
export function Gauge({ value, span, ticks, title }: Props) {
  const at = (v: number) => Math.max(0, Math.min(100, 50 + (v / span) * 50));
  return (
    <span class="gauge" title={title}>
      {value !== null && (
        <i
          class={value >= 0 ? "up" : "down"}
          style={{ left: `${Math.min(50, at(value))}%`, right: `${100 - Math.max(50, at(value))}%` }}
        />
      )}
      <b style={{ left: "50%" }} />
      {ticks.map(
        (tick, i) =>
          tick.at !== null && (
            <b key={i} class={tick.dotted ? "vote" : "alert"} style={{ left: `${at(tick.at)}%` }} />
          ),
      )}
    </span>
  );
}
