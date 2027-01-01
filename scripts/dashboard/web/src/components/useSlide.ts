import { useLayoutEffect, useRef } from "preact/hooks";

/**
 * The mark behind the chosen item (its `::before`) slides over from the item
 * chosen before: one transform per change, nothing running in between.
 * The chosen item carries `data-on`.
 */
export function useSlide<T extends HTMLElement>(chosen: string) {
  const box = useRef<T>(null);
  const last = useRef<HTMLElement | null>(null);
  useLayoutEffect(() => {
    const from = last.current;
    const to = box.current?.querySelector<HTMLElement>("[data-on]") ?? null;
    last.current = to;
    if (!from || !to || from === to || !to.offsetWidth) return;
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const shift = from.offsetLeft - to.offsetLeft;
    const scale = from.offsetWidth / to.offsetWidth;
    to.animate(
      [
        { transform: `translateX(${shift}px) scaleX(${scale})`, transformOrigin: "0 50%" },
        { transform: "none", transformOrigin: "0 50%" },
      ],
      { duration: 240, easing: "cubic-bezier(0.2, 0.9, 0.25, 1)", pseudoElement: "::before" },
    );
  }, [chosen]);
  return box;
}
