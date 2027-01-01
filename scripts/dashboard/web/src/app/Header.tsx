import type { Book, Fleet } from "../api";
import { Seg } from "../components/Seg";
import { useSlide } from "../components/useSlide";
import { type Strings, useText } from "../i18n";
import { marketStatus, sessionProgress } from "./market";
import { type View, VIEWS, viewHash } from "./route";
import { versionsDiffer } from "./runtime";
import { type Poll, useNow } from "./usePoll";

export const LANGS = ["en", "zh"] as const;
export type Lang = (typeof LANGS)[number];
export const THEMES = ["dark", "light"] as const;
export type Theme = (typeof THEMES)[number];

const Moon = (
  <svg viewBox="0 0 16 16" aria-hidden="true">
    <path d="M13.2 9.8A5.8 5.8 0 0 1 6.2 2.8a5.8 5.8 0 1 0 7 7Z" />
  </svg>
);
const Sun = (
  <svg viewBox="0 0 16 16" aria-hidden="true">
    <circle cx="8" cy="8" r="2.9" />
    <path d="M8 1.4v1.5M8 13.1v1.5M1.4 8h1.5M13.1 8h1.5M3.3 3.3l1.1 1.1M11.6 11.6l1.1 1.1M3.3 12.7l1.1-1.1M11.6 4.4l1.1-1.1" />
  </svg>
);

interface Props {
  view: View;
  fleet: Poll<Fleet>;
  book: Book | null;
  lang: Lang;
  theme: Theme;
  onLang: (lang: Lang) => void;
  onTheme: (theme: Theme) => void;
}

export function Header({ view, fleet, book, lang, theme, onLang, onTheme }: Props) {
  const text = useText();
  const { data } = fleet;
  const market = data ? marketStatus(text, data.market) : null;
  const progress = data && sessionProgress(data.market, data.now);
  return (
    <header>
      <h1>{text.title}</h1>
      <Nav view={view} />
      <p class="market" data-tone={market?.tone ?? "off"}>
        {market?.label ?? text.market.loading}
      </p>
      {data && versionsDiffer(data, book) && <p class="differ">{text.versionsDiffer}</p>}
      <Updated fleet={fleet} />
      <div class="settings">
        <Seg
          name="lang"
          legend={text.language}
          value={lang}
          onChange={onLang}
          options={[
            { value: "en", label: "EN" },
            { value: "zh", label: "中文" },
          ]}
        />
        <Seg
          name="theme"
          legend={text.theme}
          value={theme}
          onChange={onTheme}
          options={[
            { value: "dark", label: text.dark, icon: Moon },
            { value: "light", label: text.light, icon: Sun },
          ]}
        />
      </div>
      {progress != null && <div class="session" style={{ transform: `scaleX(${progress})` }} />}
    </header>
  );
}

function Nav({ view }: { view: View }) {
  const text = useText();
  const box = useSlide<HTMLElement>(view);
  return (
    <nav aria-label={text.viewsLabel} ref={box}>
      {VIEWS.map((name) => (
        <a
          key={name}
          href={viewHash(name)}
          aria-current={name === view ? "page" : undefined}
          data-on={name === view || undefined}
        >
          {text.views[name]}
        </a>
      ))}
    </nav>
  );
}

const STALE_S = 30;

function Updated({ fleet: { data, at } }: { fleet: Poll<Fleet> }) {
  const text = useText();
  const now = useNow();
  if (!data || at === null) return null;
  const seconds = Math.max(0, Math.round((now - at) / 1000));
  const stale = seconds > STALE_S;
  return (
    <p class="updated" data-stale={stale || undefined}>
      {stale ? text.updated(data.now.slice(11), ago(text, seconds)) : ago(text, seconds)}
    </p>
  );
}

function ago({ ago: say }: Strings, seconds: number): string {
  if (seconds < 60) return say.seconds(seconds);
  if (seconds < 3600) return say.minutes(Math.floor(seconds / 60));
  if (seconds < 86_400) return say.hours(Math.floor(seconds / 3600));
  return say.days(Math.floor(seconds / 86_400));
}
