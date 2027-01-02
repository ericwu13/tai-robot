import { type View, viewHash } from "../app/route";
import { useText } from "../i18n";

/** Stands in for a view that has not been ported: names it and leads to it. */
export function NotYet({ view }: { view: View }) {
  const text = useText();
  const name = text.views[view];
  return (
    <section class="not-yet">
      <h2>{name}</h2>
      <p>{text.notYet.body}</p>
      <a class="action" href={`/legacy${viewHash(view)}`}>
        {text.notYet.open(name)}
      </a>
    </section>
  );
}
