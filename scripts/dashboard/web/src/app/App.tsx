import { useCallback, useEffect, useLayoutEffect, useState } from "preact/hooks";
import { type BookRange, getBook, getFleet } from "../api";
import { Text, texts } from "../i18n";
import { Overview } from "../views/fleet/Overview";
import { NotYet } from "../views/NotYet";
import { Header, LANGS, THEMES } from "./Header";
import { useRoute } from "./route";
import { runtimeText, versionsDiffer } from "./runtime";
import { usePoll } from "./usePoll";
import { useSetting } from "./useSetting";

const POLL_MS = 5000;
const TOAST_MS = 6000;

export function App() {
  const [lang, setLang] = useSetting("dashboardLang", LANGS);
  const [theme, setTheme] = useSetting("dashboardTheme", THEMES);
  const route = useRoute();
  const fleet = usePoll(getFleet, POLL_MS);
  // Optional: a failed book never raises the offline banner.
  const [range, setRange] = useState<BookRange>("7d");
  const book = usePoll(
    useCallback((signal: AbortSignal) => getBook(range, signal), [range]),
    POLL_MS,
  );
  // Kept here so a look at a bot does not lose it. Every visit opens on real.
  const [paper, setPaper] = useState(false);
  const reconnected = useReconnected(fleet.failed);

  const text = texts[lang];
  const name = route.view === "bot" ? route.id : text.views[route.view];
  useLayoutEffect(() => {
    document.documentElement.lang = lang === "zh" ? "zh-Hant-TW" : "en";
    document.title = `${name} | ${text.title}`;
  }, [lang, name]);
  useLayoutEffect(() => {
    document.documentElement.dataset.theme = theme;
  }, [theme]);

  return (
    <Text.Provider value={text}>
      <Header
        view={route.view === "bot" ? "bots" : route.view}
        fleet={fleet}
        book={book.data}
        lang={lang}
        theme={theme}
        onLang={setLang}
        onTheme={setTheme}
      />
      <main>
        {fleet.failed && (
          <p class="banner" role="alert">
            {text.offline}
          </p>
        )}
        {route.view !== "bots" ? (
          <NotYet route={route} />
        ) : fleet.data && (book.data || book.failed) ? (
          // Not before the book has answered: without one the figures come from
          // the bots, and the page would open on a number it then corrects.
          <Overview
            fleet={fleet.data}
            book={book}
            range={range}
            onRange={setRange}
            paper={paper}
            onPaper={setPaper}
          />
        ) : (
          !fleet.failed && <p class="empty">{text.market.loading}</p>
        )}
      </main>
      <footer>
        {fleet.data && (
          <>
            <span>{fleet.data.host}</span>
            <span data-differ={versionsDiffer(fleet.data, book.data) || undefined}>
              {runtimeText(text, fleet.data, book.data)}
            </span>
          </>
        )}
      </footer>
      <p class="toast" role="status">
        {reconnected && text.reconnected}
      </p>
    </Text.Provider>
  );
}

/** True for a few seconds once a failure is over. */
function useReconnected(failed: boolean): boolean {
  const [shown, setShown] = useState(false);
  useEffect(() => {
    if (!failed) return;
    setShown(false);
    return () => setShown(true);
  }, [failed]);
  useEffect(() => {
    if (!shown) return;
    const timer = setTimeout(() => setShown(false), TOAST_MS);
    return () => clearTimeout(timer);
  }, [shown]);
  return shown;
}
