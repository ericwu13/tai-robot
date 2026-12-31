import { useEffect, useState } from "preact/hooks";
import { type Fleet, getFleet } from "../api";
import { type Lang, strings } from "../i18n";

export function App({ lang }: { lang: Lang }) {
  const text = strings[lang];
  const [fleet, setFleet] = useState<Fleet | "loading" | "offline">("loading");

  useEffect(() => {
    const abort = new AbortController();
    getFleet(abort.signal).then(setFleet, () => {
      if (!abort.signal.aborted) setFleet("offline");
    });
    return () => abort.abort();
  }, []);

  return (
    <main class="notice">
      <h1>{text.title}</h1>
      <p class="lead">{text.status}</p>
      <p>{text.detail}</p>
      <a class="action" href="/">{text.open}</a>
      <p class="server" role="status">
        {fleet === "loading" && text.loading}
        {fleet === "offline" && text.offline}
        {typeof fleet === "object" && (
          <>
            {text.version} <span class="num">{fleet.dashboard.version}</span>
          </>
        )}
      </p>
    </main>
  );
}
