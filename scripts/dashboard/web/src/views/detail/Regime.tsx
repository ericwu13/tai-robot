import type { ComponentChildren } from "preact";
import type { RegimeDetail } from "../../api";
import { monthDay } from "../../app/format";
import { RegimeName } from "../../components/chips";
import { Money } from "../../components/Money";
import { useText } from "../../i18n";
import { type DetailStrings, useDetailText } from "../../i18n/detail";
import { useFirst } from "./useFirst";

/** `2026-10-23|NIGHT` as a session's name. */
function keyName({ regime: { slots } }: DetailStrings, key: string): string {
  const [date, slot = ""] = key.split("|");
  return date ? `${date} ${slots[slot] ?? slot}`.trim() : "—";
}

/** Where the switching stands: beside the chart its band is drawn on. */
export function RegimeNow({ regime: r }: { regime: RegimeDetail }) {
  const text = useText();
  const detail = useDetailText();
  const { regime: say } = detail;
  const { next, pause } = r;
  const strategy = { long: r.long_strategy, short: r.short_strategy }[r.active_leg];
  const left = pause && Math.max(0, pause.until_session - pause.session_count);
  const row = (label: string, value: ComponentChildren, notes: (string | false | undefined)[], tip?: string) => (
    <div title={tip}>
      <dt>{label}</dt>
      <dd>
        {value}
        {notes.filter(Boolean).map((note) => (
          <small key={note as string}>{note}</small>
        ))}
      </dd>
    </div>
  );
  return (
    <section class="panel regime-now">
      <h2 title={say.titleTip}>{say.title}</h2>
      {r.flags.length > 0 && (
        <ul>
          {r.flags.map(({ sev, text: why }) => (
            <li key={why}>
              <b class={sev === "P1" ? "bad" : "warn"}>{sev}</b> {why}
            </li>
          ))}
        </ul>
      )}
      <dl>
        {row(say.now, <RegimeName regime={r.effective} />, [r.since && say.since(monthDay(r.since))])}
        {row(say.active, text.regime.legs[r.active_leg] ?? (r.active_leg || text.flat), [strategy])}
        {row(
          say.next,
          say.actions[next.action] ?? (next.action || "—"),
          [
            next.strategy,
            next.executed
              ? say.applied(next.executed_at.slice(5, 16).replace("T", " "))
              : say.notApplied,
          ],
          next.date ? say.nextTip(next.date) : undefined,
        )}
        {row(
          say.confirm,
          <RegimeName regime={r.pending_label || r.raw} />,
          [say.nights(r.pending_count)],
          say.rawTip(text.regime.names[r.raw] ?? (r.raw || "—")),
        )}
        {pause &&
          row(
            say.switching,
            <span class="warn">{text.regime.lock}</span>,
            [say.lockLeft(left!, pause.until_session, pause.session_count), say.keeps],
            text.regime.lockTip(left!),
          )}
        {row(say.latest, keyName(detail, r.last_assessed).replace(/^\d{4}-/, ""), [
          !!r.manual_override && r.manual_override !== "auto" && say.manual(r.manual_override),
        ])}
      </dl>
    </section>
  );
}

/** What the next classification will read, and every night's so far. */
export function RegimeEvidence({ regime: r }: { regime: RegimeDetail }) {
  const text = useText();
  const { regime: say } = useDetailText();
  const [nights, more] = useFirst(r.history);
  const f = r.features;
  const number = (value: number | undefined, digits: number) =>
    value?.toLocaleString("en-US", { maximumFractionDigits: digits }) ?? "—";
  const facts: [string, string][] = [
    ["ADX", number(f.adx, 1)],
    ["+DI", number(f.plus_di, 1)],
    ["−DI", number(f.minus_di, 1)],
    [say.features.atr, number(f.atr_ratio, 2)],
    [say.features.slope, number(f.ema_slope, 1)],
    [say.features.close, `${number(f.last_close, 0)} / ${number(f.ema_50, 0)}`],
    [say.features.votes, r.votes.join(", ") || say.none],
    [say.features.news, r.news_enabled ? say.on : say.off],
  ];
  return (
    <>
      <dl class="facts">
        {facts.map(([name, value]) => (
          <div key={name}>
            <dt>{name}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
      <Votes regime={r} />
      <h3 class="pad">{say.history}</h3>
      <div class="wide-table">
        <table>
          <thead>
            <tr>
              <th>{say.date}</th>
              <th>{say.session}</th>
              <th>{say.effective}</th>
              <th>{say.raw}</th>
              <th class="num">{say.confirms}</th>
              <th>{say.decision}</th>
              <th>{say.strategy}</th>
              <th>{say.appliedShort}</th>
              <th>{say.votes}</th>
              <th class="num">{say.pnl}</th>
              <th class="num">{say.trades}</th>
            </tr>
          </thead>
          <tbody>
            {nights.map((h) => (
              <tr key={`${h.date}|${h.session}`}>
                <td>{h.date}</td>
                <td data-label={say.session}>{say.slots[h.session] ?? h.session}</td>
                <td data-label={say.effective}>
                  {h.effective_regime ? <RegimeName regime={h.effective_regime} /> : "—"}
                </td>
                <td data-label={say.raw}>{text.regime.names[h.raw_regime] ?? (h.raw_regime || "—")}</td>
                <td class="num" data-label={say.confirms}>
                  {h.confirm_count || "—"}
                </td>
                <td data-label={say.decision}>{say.actions[h.decision] ?? (h.decision || "—")}</td>
                <td data-label={say.strategy}>{h.strategy_active || "—"}</td>
                <td data-label={say.appliedShort}>
                  {{ true: "✓", false: say.no }[h.applied] ?? "—"}
                </td>
                <td data-label={say.votes}>{h.votes || "—"}</td>
                <td class="num" data-label={say.pnl}>
                  <Money value={h.pnl} />
                </td>
                <td class="num" data-label={say.trades}>
                  {h.trades || "0"}
                </td>
              </tr>
            ))}
            {r.history.length === 0 && (
              <tr>
                <td class="empty" colSpan={11}>
                  {say.noRows}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      {more}
    </>
  );
}

/** The outside votes waiting for the next classification, and the news breaker. */
function Votes({ regime: r }: { regime: RegimeDetail }) {
  const text = useText();
  const detail = useDetailText();
  const { votes: say } = detail;
  const status = r.vote_status;
  if (!status) return <p class="notes pad">{say.unreadable}</p>;
  const { breaker } = status;
  const session = (key: string) => keyName(detail, key);
  return (
    <div class="votes">
      {!status.consumes_votes ? (
        <p class="notes">{say.noNews}</p>
      ) : !status.configured ? (
        <p class="notes">{say.noSettings}</p>
      ) : (
        <>
          <h3>{say.next(session(status.tonight))}</h3>
          <ul>
            {status.sources.map((s) => {
              const [state, tone] = !s.known
                ? [text.states.UNKNOWN, "off"]
                : s.stale
                  ? [say.stale, "warn"]
                  : [text.states.RUNNING, "ok"];
              const vote = say.directions[s.vote] ?? s.vote;
              return (
                <li key={s.source}>
                  <span class="dot-state" data-tone={tone} title={state}>
                    {s.label}
                  </span>
                  {!s.vote ? (
                    <span class="soft">
                      {s.vote_expired ? say.expired(session(s.vote_target)) : say.none}
                    </span>
                  ) : s.will_count ? (
                    <span class={s.vote === "trending-up" ? "up" : "down"}>{vote}</span>
                  ) : (
                    <span class="soft">{say.willNotCount(vote)}</span>
                  )}
                  <small>
                    {s.stale && <span class="warn">{say.stale} </span>}
                    {s.why_not || s.context}
                  </small>
                  <small>{s.last_check && say.lastCheck(s.last_check)}</small>
                </li>
              );
            })}
          </ul>
        </>
      )}
      <p class="notes">
        {say.consumed(session(status.last_assessed), status.consumed || "—")}
        {status.consumed_rule && say.rule(status.consumed_rule)}
      </p>
      {(r.news_enabled || status.news_enabled) && (
        <p class="notes breaker">
          {breaker.signal_suppressed ? (
            <>
              <span class="warn">{say.breakerFired}</span>
              <span>
                {[
                  say.bias[breaker.direction] ?? breaker.direction,
                  say.severity[breaker.severity] ?? breaker.severity,
                  breaker.since && detail.regime.since(breaker.since),
                ]
                  .filter(Boolean)
                  .join(", ")}
              </span>
              <span class={breaker.blocks_active_leg ? "bad" : undefined}>
                {breaker.blocks_active_leg ? say.blocks : say.otherOnly}
              </span>
              {breaker.reason && <span>{breaker.reason}</span>}
            </>
          ) : (
            <span>{say.breakerClear}</span>
          )}
          {breaker.event_suppressed && <span class="warn">{say.event(breaker.event_name)}</span>}
          {breaker.suppressed_bars_24h !== null && (
            <span>{say.bars(breaker.suppressed_bars_24h)}</span>
          )}
        </p>
      )}
    </div>
  );
}
