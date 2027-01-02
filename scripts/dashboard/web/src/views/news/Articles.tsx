import { useCallback, useEffect, useMemo, useState } from "preact/hooks";
import { ago, int, keyName, shortTime } from "../../app/format";
import { usePoll } from "../../app/usePoll";
import { useSwitch } from "../../app/useSetting";
import { useText } from "../../i18n";
import { type NewsStrings, useNewsText } from "../../i18n/news";
import { type Article, type Articles as List, getArticles } from "./api";
import { isLink, score, secondsSince, toneOf } from "./rules";

const FIRST_ROWS = 20;
const MORE_ROWS = 50;
const SEEN = "newsSeenScoredAt";

/** When the newest article was scored that this browser has shown. */
function readSeen(): string {
  try {
    return localStorage.getItem(SEEN) ?? "";
  } catch {
    return "";
  }
}

type Scores = keyof NewsStrings["list"]["scores"];

/** Every scored article, by scoring round. */
export function Articles() {
  const text = useText();
  const { all, list: say } = useNewsText();
  const [open, setOpen] = useState(false);
  const [session, setSession] = useState("");
  const [range, setRange] = useState<Scores>("");
  const [source, setSource] = useState("");
  const [neutral, setNeutral] = useSwitch("newsShowNeutral");
  const [rows, setRows] = useState(FIRST_ROWS);
  // As it was on arrival, or when the tab was last left: a page left open
  // overnight marks what came since.
  const [seen, setSeen] = useState(readSeen);
  useEffect(() => {
    const leave = () => document.hidden && setSeen(readSeen());
    document.addEventListener("visibilitychange", leave);
    return () => document.removeEventListener("visibilitychange", leave);
  }, []);
  const asked = useMemo(() => {
    const [min = "", max = ""] = range.split(":");
    // Closed, only the counts show.
    return { session, source, min, max, limit: open ? "" : "1" };
  }, [open, session, source, range]);
  const { data: reply, failed } = usePoll(
    useCallback(
      async (signal: AbortSignal) => ({ asked, list: await getArticles(asked, signal) }),
      [asked],
    ),
    60_000,
  );
  const data = reply?.list;
  const latest = (reply?.asked === asked && data?.latest?.scored_at) || "";
  useEffect(() => {
    // Only what was on screen counts as seen.
    if (!open || document.hidden || latest <= readSeen()) return;
    try {
      localStorage.setItem(SEEN, latest);
    } catch {
      /* private mode */
    }
  }, [open, latest]);

  if (!data) return <p class="panel empty">{failed ? say.failed : text.market.loading}</p>;
  const { total, matched, summary } = data;
  const current = reply.asked === asked;
  // Until the reply to another filter is in, the last one stays, dimmed.
  const usable = current || !(failed || reply.asked.limit);
  const count = matched === total ? int(total) : `${int(matched)} / ${int(total)}`;
  return (
    <details class="ledger articles" onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary>
        <h2>{say.title(count)}</h2>
        <span>{say.counts(int(summary.bullish), int(summary.bearish), int(summary.neutral))}</span>
        {data.latest && <span>{say.scored(ago(text, secondsSince(data.latest.scored_at)))}</span>}
      </summary>
      {open && (
        <>
          <div class="filters">
            <Filter
              label={say.session}
              value={session}
              onChange={setSession}
              options={[["", all], ...data.sessions.map((key) => [key, keyName(text, key)] as const)]}
            />
            <Filter
              label={say.score}
              value={range}
              onChange={(value) => setRange(value as Scores)}
              options={Object.entries(say.scores)}
            />
            <Filter
              label={say.source}
              value={source}
              onChange={setSource}
              options={[
                ["", all],
                ...data.sources.map(({ name, count: n }) => [name, say.sourceCount(name, n)] as const),
              ]}
            />
            <label class="check">
              <input
                type="checkbox"
                checked={neutral}
                onChange={(e) => setNeutral(e.currentTarget.checked)}
              />
              {say.neutral}
            </label>
          </div>
          {usable ? (
            <div aria-busy={!current}>
              <Rounds
                list={data}
                neutral={neutral || range === "0:0"}
                rows={rows}
                seen={seen}
                onMore={() => setRows(rows + MORE_ROWS)}
              />
            </div>
          ) : (
            <p class="empty">{failed ? say.failed : text.market.loading}</p>
          )}
          <p class="notes">{say.note}</p>
        </>
      )}
    </details>
  );
}

interface FilterProps {
  label: string;
  value: string;
  options: (readonly [value: string, label: string])[];
  onChange: (value: string) => void;
}

function Filter({ label, value, options, onChange }: FilterProps) {
  const listed = options.some(([option]) => option === value);
  return (
    <label>
      {label}{" "}
      <select value={value} onChange={(e) => onChange(e.currentTarget.value)}>
        {options.map(([option, name]) => (
          <option key={option} value={option}>
            {name}
          </option>
        ))}
        {/* The list moved on without the choice. */}
        {!listed && <option value={value}>{value}</option>}
      </select>
    </label>
  );
}

interface RoundsProps {
  list: List;
  neutral: boolean;
  rows: number;
  seen: string;
  onMore: () => void;
}

function Rounds({ list, neutral, rows, seen, onMore }: RoundsProps) {
  const text = useText();
  const { list: say } = useNewsText();
  const shown = list.items
    .filter((item) => neutral || item.direction !== "neutral")
    .sort(
      (a, b) =>
        b.scored_at.localeCompare(a.scored_at) || b.published_at.localeCompare(a.published_at),
    );
  if (!shown.length) {
    const why = !list.available
      ? say.noLog
      : !list.total
        ? say.empty
        : list.items.length
          ? say.onlyNeutral
          : say.noMatch;
    return <p class="empty">{why}</p>;
  }
  const rounds = new Map<string, Article[]>();
  for (const item of shown.slice(0, rows))
    rounds.set(item.scored_at, [...(rounds.get(item.scored_at) ?? []), item]);
  const hidden = (at: string) =>
    neutral
      ? 0
      : list.items.filter((i) => i.scored_at === at && i.direction === "neutral").length;
  return (
    <>
      <table>
        <thead>
          <tr>
            <th>{say.time}</th>
            <th>{say.source}</th>
            <th class="num">{say.score}</th>
            <th>{say.news}</th>
          </tr>
        </thead>
        {[...rounds].map(([at, [first, ...rest]]) => (
          <tbody key={at}>
            <tr class="section">
              <th class="wide" colSpan={4} scope="rowgroup">
                {say.group(
                  shortTime(at),
                  keyName(text, first!.session),
                  score(first!.run_net),
                  score(first!.session_net),
                )}
                {hidden(at) > 0 && say.hidden(hidden(at))}
              </th>
            </tr>
            {[first!, ...rest].map((item, i) => (
              <Row key={i} article={item} fresh={!!seen && at > seen} />
            ))}
          </tbody>
        ))}
      </table>
      {shown.length > rows && (
        <button type="button" class="more" onClick={onMore}>
          {say.more}
        </button>
      )}
    </>
  );
}

function Row({ article: a, fresh }: { article: Article; fresh: boolean }) {
  const { list: say, sides } = useNewsText();
  const side = toneOf(a.score);
  const size = Math.abs(a.score);
  return (
    <tr data-size={size >= 0.7 ? "strong" : size < 0.3 ? "faint" : undefined}>
      <td title={say.scoredAt(shortTime(a.scored_at))}>{shortTime(a.published_at)}</td>
      <td class="source">{a.source}</td>
      <td class="num score" title={say.confidence(a.confidence.toFixed(2))}>
        <span class={side}>
          {score(a.score)} {sides[side === "soft" ? "flat" : side]}
        </span>
      </td>
      <td class="headline wide">
        {fresh && <span class="chip fresh">{say.fresh}</span>}
        {isLink(a.link) ? (
          <a href={a.link} target="_blank" rel="noopener noreferrer">
            {a.title}
          </a>
        ) : (
          <span>{a.title}</span>
        )}
        {a.summary && <small>{a.summary}</small>}
        {a.reason && a.reason !== "(truncated)" && <small>{say.gemini(a.reason)}</small>}
      </td>
    </tr>
  );
}
