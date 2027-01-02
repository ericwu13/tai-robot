import { useLayoutEffect, useRef } from "preact/hooks";
import { signed } from "../app/format";
import { animate } from "./motion";

const tone = (value: number) => {
  const whole = Math.round(value);
  return whole > 0 ? "up" : whole < 0 ? "down" : "soft";
};

interface Props {
  /** Null means unknown, which is never shown as zero. */
  value: number | null;
  /** Flash when the value changes. */
  live?: boolean;
}

/** A gain or a loss in NT dollars. */
export function Money({ value, live }: Props) {
  const box = useRef<HTMLSpanElement>(null);
  const last = useRef(value);
  useLayoutEffect(() => {
    const was = last.current;
    last.current = value;
    if (live && was !== null && value !== null && was !== value)
      animate(box.current, { opacity: [0.35, 0] }, { duration: 200, pseudoElement: "::after" });
  }, [value]);
  if (value === null) return <span class="soft">—</span>;
  return (
    <span ref={box} class={`money ${tone(value)}`}>
      {signed(value)}
    </span>
  );
}

/** The page's main figure: the digits that changed roll in. */
export function RollingMoney({ value }: { value: number | null }) {
  const text = value === null ? "—" : signed(value);
  const box = useRef<HTMLSpanElement>(null);
  const last = useRef({ text, value });
  useLayoutEffect(() => {
    const was = last.current;
    last.current = { text, value };
    if (was.value === null || value === null) return;
    const from = value > was.value ? "0.35em" : "-0.35em";
    [...box.current!.children].reverse().forEach((digit, i) => {
      if (digit.textContent === was.text.at(-1 - i)) return;
      animate(
        digit,
        { transform: [`translateY(${from})`, "none"], opacity: [0, 1] },
        { duration: 260, delay: i * 20, fill: "backwards", easing: "cubic-bezier(0.2, 0.9, 0.25, 1)" },
      );
    });
  }, [text]);
  return (
    <span ref={box} class={`roll ${tone(value ?? 0)}`}>
      {[...text].map((char, i) => (
        <span key={text.length - i}>{char}</span>
      ))}
    </span>
  );
}
