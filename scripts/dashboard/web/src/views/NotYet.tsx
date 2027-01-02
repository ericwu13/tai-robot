import { hashOf, type Route } from "../app/route";
import { useText } from "../i18n";

/** Stands in for a view that has not been ported: names it and leads to it. */
export function NotYet({ route }: { route: Route }) {
  const text = useText();
  const name = route.view === "bot" ? route.id : text.views[route.view];
  return (
    <section class="not-yet">
      <h2>{name}</h2>
      <p>{text.notYet.body}</p>
      <a class="action" href={`/legacy${hashOf(route)}`}>
        {text.notYet.open(name)}
      </a>
    </section>
  );
}
