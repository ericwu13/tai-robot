import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import { type BookRange, getBook, getFleet } from "../api";
import type { Answer } from "../control/send";
import { Text, texts } from "../i18n";
import { Overview } from "../views/fleet/Overview";
import { Header, LANGS, THEMES } from "./Header";
import { lazy } from "./lazy";
import { useRoute } from "./route";
import { runtimeText, versionsDiffer } from "./runtime";
import { Tip } from "./Tip";
import { usePoll } from "./usePoll";
import { useSetting } from "./useSetting";

const Detail = lazy(() => import("../views/detail/Detail").then((file) => file.Detail));
const News = lazy(() => import("../views/news/News").then((file) => file.News));
const Workflows = lazy(() => import("../views/workflows/Workflows").then((file) => file.Workflows));
const Loops = lazy(() => import("../views/loops/Loops").then((file) => file.Loops));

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
  const text = texts[lang];
  const [toast, say] = useToast();
  const wasDown = useRef(false);
  useEffect(() => {
    if (wasDown.current && !fleet.failed) say({ ok: true, message: text.reconnected });
    wasDown.current = fleet.failed;
  }, [fleet.failed]);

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
        {route.view === "bot" ? (
          <Detail key={route.id} id={route.id} fleet={fleet} theme={theme} onSay={say} />
        ) : route.view === "news" ? (
          <News fleet={fleet.data} offline={fleet.failed} theme={theme} />
        ) : route.view === "workflows" ? (
          <Workflows offline={fleet.failed} />
        ) : route.view === "loops" ? (
          <Loops route={route} offline={fleet.failed} />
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
      <p class="toast" role="status" data-bad={(toast && !toast.ok) || undefined}>
        {toast?.message}
      </p>
      <Tip />
    </Text.Provider>
  );
}

/** The last thing worth saying, for a few seconds. */
function useToast(): [Answer | null, (toast: Answer) => void] {
  const [toast, setToast] = useState<Answer | null>(null);
  useEffect(() => {
    if (!toast) return;
    const timer = setTimeout(() => setToast(null), TOAST_MS);
    return () => clearTimeout(timer);
  }, [toast]);
  return [toast, setToast];
}
