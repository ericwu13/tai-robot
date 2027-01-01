import type { ComponentChildren } from "preact";
import { isAlive, isReal } from "../../app/bots";
import { hashOf } from "../../app/route";
import { int, signed } from "../../app/format";
import { StateChip } from "../../components/chips";
import { Money } from "../../components/Money";
import { useText } from "../../i18n";
import { useNewsText } from "../../i18n/news";
import type { NewsBots } from "./api";
import { toneOf } from "./rules";

/** The bot that trades the releases: whether it runs, when it looks next, and
    why it did or did not trade. */
export function NewsBot({ bot: { bots, error, next_check: next, forecasts } }: { bot: NewsBots }) {
  const { bot: say } = useNewsText();
  const when = next?.slice(5) ?? "—";
  return (
    <section class="panel news-bot">
      <div class="toolbar">
        <h2>{say.title}</h2>
        <small>{say.note}</small>
      </div>
      {error ? (
        <p class="warn pad">{say.error(error)}</p>
      ) : (
        bots.length === 0 && (
          <p class="notes pad">
            <span>{say.none}</span>
            {next && (
              <span>
                {say.next} {when}
              </span>
            )}
          </p>
        )
      )}
      {bots.map((bot) => (
        <Standing key={bot.id} bot={bot} next={when} />
      ))}
      <div class="halves">
        {bots.map((bot) => (
          <Checks key={bot.id} checks={bot.checks} />
        ))}
        <Forecasts forecasts={forecasts ?? []} />
      </div>
    </section>
  );
}

type Bot = NewsBots["bots"][number];

function Standing({ bot, next }: { bot: Bot; next: string }) {
  const text = useText();
  const { bot: say } = useNewsText();
  const { position: held, trades } = bot;
  const won = bot.win_rate === null ? "—" : `${Math.round(bot.win_rate * 100)}%`;
  const cell = (label: string, value: ComponentChildren, note?: ComponentChildren) => (
    <div>
      <h3>{label}</h3>
      <p class="value">{value}</p>
      {note}
    </div>
  );
  return (
    <div class="strip cells">
      {cell(
        say.state,
        <>
          <a href={hashOf({ view: "bot", id: bot.id })}>{bot.bot_name}</a>{" "}
          <StateChip state={bot.state} />{" "}
          <span class="chip" data-tone={isReal(bot.trading_mode) ? "real" : undefined}>
            {text.modes[bot.trading_mode] ?? (bot.trading_mode || "—")}
          </span>
        </>,
        say.lastPrice(bot.last_bar_dt.slice(5) || "—"),
      )}
      {isAlive(bot.state) ? cell(say.next, next) : cell(say.next, "—", say.notRunning)}
      {cell(
        say.total,
        <Money value={trades ? bot.pnl_total : null} />,
        trades ? say.record(trades, won, signed(bot.points)) : say.noTrades,
      )}
      {cell(say.position, held ? text.sides[held.side] : text.flat, held && int(held.entry_price))}
    </div>
  );
}

function Checks({ checks }: Pick<Bot, "checks">) {
  const { bot: say } = useNewsText();
  return (
    <div>
      <h3 class="pad">{say.checks}</h3>
      {checks.length === 0 ? (
        <p class="notes pad">{say.noChecks}</p>
      ) : (
        <table class="checks">
          <thead>
            <tr>
              <th>{say.time}</th>
              <th class="num">{say.move}</th>
              <th>{say.outcome}</th>
            </tr>
          </thead>
          <tbody>
            {checks.map(({ at, slot, move, need, result }) => (
              <tr key={at}>
                <td title={say.slot(slot)}>{at.slice(5)}</td>
                <td class="num">
                  <span class={toneOf(move)}>{signed(move)}</span> / {int(need)}
                </td>
                <td>{say.outcomes[result] ?? result}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

function Forecasts({ forecasts }: { forecasts: NonNullable<NewsBots["forecasts"]> }) {
  const { bot: say } = useNewsText();
  return (
    <div>
      <h3 class="pad">{say.forecasts}</h3>
      {forecasts.length === 0 ? (
        <p class="notes pad">{say.noForecasts}</p>
      ) : (
        <table class="checks">
          <thead>
            <tr>
              <th>{say.time}</th>
              <th>{say.release}</th>
              <th class="num">{say.values}</th>
            </tr>
          </thead>
          <tbody>
            {forecasts.map((r) => (
              <tr key={r.at + r.title}>
                <td>{r.at.slice(5)}</td>
                <td>{r.high ? <b title={say.high}>{r.title}</b> : r.title}</td>
                <td class="num">
                  {r.forecast || "—"} / {r.previous || "—"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
