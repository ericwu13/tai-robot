import { useEffect, useState } from "preact/hooks";

export const VIEWS = ["bots", "news", "workflows", "loops"] as const;
export type View = (typeof VIEWS)[number];
export type Route = { view: View; loop?: string } | { view: "bot"; id: string };

/** The current page's hashes, so its links and bookmarks work here too. */
export function parseRoute(hash: string): Route {
  const name = hash.slice(1);
  if (name.startsWith("bot=") && name.length > 4) {
    const id = name.slice(4);
    try {
      return { view: "bot", id: decodeURIComponent(id) };
    } catch {
      return { view: "bot", id };
    }
  }
  const loop = /^loops=([a-z_]+)$/.exec(name)?.[1];
  if (loop) return { view: "loops", loop };
  return { view: VIEWS.find((view) => view === name) ?? "bots" };
}

export const hashOf = (route: Route) =>
  route.view === "bot" ? `#bot=${encodeURIComponent(route.id)}` : viewHash(route.view);
export const viewHash = (view: View) => (view === "bots" ? "#" : `#${view}`);

export function useRoute(): Route {
  const [route, setRoute] = useState(() => parseRoute(location.hash));
  useEffect(() => {
    const follow = () => {
      setRoute(parseRoute(location.hash));
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", follow);
    return () => window.removeEventListener("hashchange", follow);
  }, []);
  return route;
}
