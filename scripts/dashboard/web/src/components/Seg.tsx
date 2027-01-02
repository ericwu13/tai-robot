import type { ComponentChildren } from "preact";
import { useSlide } from "./useSlide";

interface Props<T extends string> {
  name: string;
  legend: string;
  value: T;
  /** With an icon, the label is only read out and shown as a tooltip. */
  options: { value: T; label: string; icon?: ComponentChildren }[];
  onChange: (value: T) => void;
}

/** A choice between a few values: radio buttons, so the arrow keys work. */
export function Seg<T extends string>({ name, legend, value, options, onChange }: Props<T>) {
  const box = useSlide<HTMLFieldSetElement>(value);
  return (
    <fieldset class="seg" ref={box}>
      <legend class="sr">{legend}</legend>
      {options.map((option) => (
        <label
          key={option.value}
          data-on={option.value === value || undefined}
          title={option.icon ? option.label : undefined}
        >
          <input
            type="radio"
            class="sr"
            name={name}
            checked={option.value === value}
            onChange={() => onChange(option.value)}
          />
          {option.icon}
          <span class={option.icon ? "sr" : undefined}>{option.label}</span>
        </label>
      ))}
    </fieldset>
  );
}
