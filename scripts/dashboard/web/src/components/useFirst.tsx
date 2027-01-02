import type { ComponentChildren } from "preact";
import { useState } from "preact/hooks";
import { useText } from "../i18n";

const FIRST_ROWS = 15;

/** The first rows, and a button for the rest. */
export function useFirst<T>(rows: T[]): [T[], ComponentChildren] {
  const text = useText();
  const [all, setAll] = useState(false);
  const more = all ? 0 : rows.length - FIRST_ROWS;
  return [
    more > 0 ? rows.slice(0, FIRST_ROWS) : rows,
    more > 0 && (
      <button type="button" class="more" onClick={() => setAll(true)}>
        {text.more(more)}
      </button>
    ),
  ];
}
