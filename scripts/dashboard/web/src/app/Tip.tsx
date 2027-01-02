import { useEffect, useState } from "preact/hooks";

/** A tap on one of these already does something. */
const BUSY = "a, button, select, summary, input, .link, label:not(:has(:disabled))";

/**
 * Explanations are `title`s, which a mouse reads by hovering. Where nothing can
 * hover, a tap on the text shows them until the next tap.
 */
export function Tip() {
  const [tip, setTip] = useState("");
  useEffect(() => {
    if (!matchMedia("(hover: none)").matches) return;
    // Not on the document: Safari sends it no taps on plain text.
    const app = document.getElementById("app");
    const show = ({ target }: Event) => {
      const tapped = target as Element;
      const title = tapped.closest("[title]")?.getAttribute("title");
      setTip(title && !tapped.closest(BUSY) ? title : "");
    };
    app?.addEventListener("click", show);
    return () => app?.removeEventListener("click", show);
  }, []);
  // Not announced: a screen reader has the `title` itself.
  return tip ? <p class="tip">{tip}</p> : null;
}
