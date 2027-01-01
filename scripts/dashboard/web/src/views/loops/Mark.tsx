import type { LoopStatus } from "./api";

/** Drawn, not typed: phones have no font with a power sign in it. */
const SHAPES: Record<LoopStatus, string> = {
  broken: "M3 3l6 6M9 3L3 9",
  off: "M6 1.5V6M3.4 3.4a4 4 0 1 0 5.2 0",
  partial: "M6 2a4 4 0 1 0 0 8a4 4 0 1 0 0-8",
  closed: "M2.5 6.5L5 9l4.5-5.5",
};
export const TONES = { broken: "bad", off: "off", partial: "warn", closed: "ok" } as const;

/** A loop's status as a 12-unit drawing. */
export function MarkShape({ status }: { status: LoopStatus }) {
  return (
    <>
      <path d={SHAPES[status]} />
      {status === "partial" && <path class="half" d="M6 2a4 4 0 0 0 0 8z" />}
    </>
  );
}

export function Mark({ status }: { status: LoopStatus }) {
  return (
    <svg class="mark" data-tone={TONES[status]} viewBox="0 0 12 12" aria-hidden="true">
      <MarkShape status={status} />
    </svg>
  );
}

/** Its name beside it: never the drawing or the colour alone. */
export function LoopChip({ status, label }: { status: LoopStatus; label: string }) {
  return (
    <span class="chip" data-tone={TONES[status]}>
      <Mark status={status} />
      {label}
    </span>
  );
}
