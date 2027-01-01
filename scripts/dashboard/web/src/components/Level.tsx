interface Props {
  /** 0 to 1. */
  value: number;
  tone?: string;
  /** What the line compares. Leave out when the figure is right beside it. */
  label?: string;
}

/** A thin line filled to a real ratio. */
export function Level({ value, tone, label }: Props) {
  const filled = Math.max(0, Math.min(1, value));
  const named = label && `${label} ${Math.round(filled * 100)}%`;
  return (
    <span
      class={`level ${tone ?? ""}`}
      role={named ? "img" : undefined}
      aria-label={named}
      aria-hidden={!named}
      title={named}
    >
      <i style={{ transform: `scaleX(${filled})` }} />
    </span>
  );
}
