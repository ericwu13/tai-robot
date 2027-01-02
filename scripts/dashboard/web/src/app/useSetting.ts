import { useState } from "preact/hooks";

/** A choice kept in this browser. The first value is the default. */
export function useSetting<T extends string>(
  key: string,
  values: readonly [T, ...T[]],
): [T, (value: T) => void] {
  const [value, setValue] = useState<T>(() => {
    try {
      const saved = localStorage.getItem(key);
      return values.find((v) => v === saved) ?? values[0];
    } catch {
      return values[0];
    }
  });
  return [
    value,
    (next) => {
      setValue(next);
      try {
        localStorage.setItem(key, next);
      } catch {
        /* private mode: the choice lasts until the page closes */
      }
    },
  ];
}

/** An on/off choice, kept as the current page keeps it ("1" or "0"). */
export function useSwitch(key: string, first = false): [boolean, (on: boolean) => void] {
  const [value, setValue] = useSetting(key, first ? ["1", "0"] : ["0", "1"]);
  return [value === "1", (on) => setValue(on ? "1" : "0")];
}
