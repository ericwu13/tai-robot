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
