import { ago } from "../../app/format";
import { useText } from "../../i18n";
import { useNewsText } from "../../i18n/news";
import type { Quote, Quotes as Markets } from "./api";
import { Gauge } from "./Gauge";
import { isShut, score, secondsSince, toneOf } from "./rules";

/** Markets abroad against the moves that raise an alert or a vote. */
export function Quotes({ quotes: w2 }: { quotes: Markets }) {
  const text = useText();
  const { quotes: say, votes } = useNewsText();
  const age = w2.age_s ?? null;
  const rows = (w2.groups ?? []).flatMap((group) => group.rows);
  const shut = rows.filter(isShut);
  const open = rows.filter((row) => !isShut(row));
  return (
    <section class="panel">
      <div class="toolbar">
        <h2>{say.title}</h2>
        {w2.known && (
          <>
            {(w2.stale || age === null) && <span class="warn">{say.updated(ago(text, age))}</span>}
            {w2.idle && <small>{votes.idle}</small>}
            {!!w2.fetch_failed && <span class="warn">{say.fetchFailed(w2.fetch_failed)}</span>}
            <small class="aside">{say.note}</small>
          </>
        )}
      </div>
      {!w2.known && (
        <p class="notes pad">
          {w2.configured ? say.noFile : say.notSet}
          {w2.last_result && (
            <span>
              {say.lastRound(ago(text, secondsSince(w2.last_check)))} {w2.last_result}
            </span>
          )}
        </p>
      )}
      {open.length > 0 && <List quotes={open} />}
      {shut.length > 0 && (
        <details class="shut">
          <summary>{say.closed(shut.length)}</summary>
          <List quotes={shut} />
        </details>
      )}
    </section>
  );
}

const List = ({ quotes }: { quotes: Quote[] }) => (
  <ul class="quotes">
    {quotes.map((quote) => (
      <Row key={quote.symbol} quote={quote} />
    ))}
  </ul>
);

const price = (value: number | null) =>
  value === null ? "—" : value.toLocaleString("en-US", { maximumFractionDigits: 2 });

function Row({ quote: q }: { quote: Quote }) {
  const text = useText();
  const { quotes: say } = useNewsText();
  const limits = [q.down, q.up, q.vote_down, q.vote_up];
  const sizes = limits.map((limit) => Math.abs(limit ?? 0) * 1.5);
  const [down, up, voteDown, voteUp] = limits.map((limit) => `${limit ?? "—"}`);
  return (
    <li data-old={!q.fresh || undefined}>
      <div>
        <b>{q.name}</b> <small>{q.symbol}</small>
        {q.breach && (
          <>
            {" "}
            <span class={`chip ${q.breach}`}>{say.breach[q.breach]}</span>
          </>
        )}
        <small class="prices">
          {q.price === null ? say.noPrice : say.price(price(q.price), price(q.prev_close))}
          {q.age_s !== null && say.age(ago(text, q.age_s))}
        </small>
      </div>
      <span class={`pct ${q.fresh && q.pct !== null ? toneOf(q.pct) : "soft"}`}>
        {q.pct === null ? "—" : `${score(q.pct)}%`}
      </span>
      <Gauge
        value={q.pct}
        span={Math.max(3, ...sizes, Math.abs(q.pct ?? 0) * 1.1)}
        ticks={limits.map((at, i) => ({ at, dotted: i > 1 }))}
        title={say.bar(down!, up!, voteDown!, voteUp!)}
      />
      {!q.fresh && (
        <small class="old" title={q.stale_reason}>
          {q.stale_label}
        </small>
      )}
    </li>
  );
}
