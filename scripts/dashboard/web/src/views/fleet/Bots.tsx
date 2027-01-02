import type { Bot, Fleet, RealBook } from "../../api";
import { ago, int, shownSession, signed } from "../../app/format";
import { hashOf } from "../../app/route";
import { Level } from "../../components/Level";
import { Money } from "../../components/Money";
import { useText } from "../../i18n";
import { isAlive, maybeReal, staleReason, total, visibleBots } from "./rules";
import type { Money as MoneyKind } from "./series";

interface Props {
  fleet: Fleet;
  book: RealBook | null;
  money: MoneyKind;
  retired: boolean;
  onRetired: (on: boolean) => void;
  realOnly: boolean;
  onRealOnly: (on: boolean) => void;
}

/** One table, two sections: real money and paper are never added together. */
export function Bots(props: Props) {
  const { fleet, book, money, retired, realOnly } = props;
  const text = useText();
  const { bots: say } = text;
  const session = shownSession(text, fleet);
  const { shown, hidden } = visibleBots(fleet.bots, retired, realOnly);
  const real = shown.filter((b) => maybeReal(b.trading_mode));
  const paper = shown.filter((b) => !maybeReal(b.trading_mode));
  const row = (bot: Bot) => <Row key={bot.id} bot={bot} session={session} money={money} />;
  return (
    <section class="bots">
      <div class="toolbar">
        <label class="check">
          <input
            type="checkbox"
            checked={realOnly}
            onChange={(e) => props.onRealOnly(e.currentTarget.checked)}
          />
          {say.realOnly}
          {hidden > 0 && <span class="soft">{say.paperHidden(hidden)}</span>}
        </label>
        <label class="check">
          <input
            type="checkbox"
            checked={retired}
            onChange={(e) => props.onRetired(e.currentTarget.checked)}
          />
          {say.retired}
        </label>
      </div>
      <table key={money}>
        <thead>
          <tr>
            <th>{say.bot}</th>
            <th>{say.position}</th>
            <th class="num">{say.unrealized}</th>
            <th class="num" title={say.sessionTip}>
              {session}
            </th>
            <th class="num" title={say.totalTip}>
              {say.total}
            </th>
            <th class="num">{say.winRate}</th>
          </tr>
        </thead>
        {real.length > 0 && (
          <tbody>
            {/* The account nets its bots against each other, so with a book the
                real rows do not add up to it: its total is the chart's. */}
            <Section
              label={say.realSection(real.length)}
              rows={real}
              session={session}
              day={money === "sim" ? total(real, (b) => b.pnl_session) : undefined}
              all={
                money === "sim"
                  ? total(real, (b) => b.pnl_total)
                  : book
                    ? undefined
                    : total(real, (b) => b.real?.pnl_total ?? 0)
              }
            />
            {real.map(row)}
          </tbody>
        )}
        {paper.length > 0 && (
          <tbody>
            <Section
              label={say.paperSection(paper.length)}
              rows={paper}
              session={session}
              day={total(paper, (b) => b.pnl_session)}
              all={total(paper, (b) => b.pnl_total)}
            />
            {paper.map(row)}
          </tbody>
        )}
        {shown.length === 0 && (
          <tbody>
            <tr>
              <td class="empty" colSpan={6}>
                {say.empty}
              </td>
            </tr>
          </tbody>
        )}
      </table>
    </section>
  );
}

interface SectionProps {
  label: string;
  rows: Bot[];
  session: string;
  /** Left out where the rows do not add up to anything. */
  day?: number | null;
  all?: number | null;
}

function Section({ label, rows, session, day, all }: SectionProps) {
  const { bots: say } = useText();
  const held = rows.filter((b) => b.position);
  return (
    <tr class="section">
      <th class="wide" colSpan={2} scope="rowgroup">
        {label}
      </th>
      <td class="num" data-label={say.unrealized}>
        {held.length > 0 && <Money value={total(held, (b) => b.position!.unrealized)} live />}
      </td>
      <td class="num" data-label={session}>
        {day !== undefined && <Money value={day} live />}
      </td>
      <td class="num" data-label={say.total}>
        {all !== undefined && <Money value={all} live />}
      </td>
      <td />
    </tr>
  );
}

function Row({ bot, session, money }: { bot: Bot; session: string; money: MoneyKind }) {
  const text = useText();
  const { bots: say } = text;
  const { position: held, win_rate: won } = bot;
  // Real fills for a bot on real orders; on Paper every row is simulated, so
  // the sections add up to the chart.
  const real = money === "real" && maybeReal(bot.trading_mode);
  const open = hashOf({ view: "bot", id: bot.id });
  return (
    <tr
      class="link"
      onClick={(e) => {
        // The name is a real link; a click on it is the browser's to handle.
        if (!(e.target as Element).closest("a")) location.assign(open);
      }}
    >
      <td class="wide">
        <Name bot={bot} open={open} />
      </td>
      <td class={held ? "wide" : "wide flat"} data-label={say.position}>
        {held ? (
          <span class={held.side === "LONG" ? "up" : "down"}>
            {say.size(
              text.sides[held.side] ?? held.side,
              held.size,
              // Zero means the entry price is unknown.
              held.real_entry_price || held.entry_price
                ? int(held.real_entry_price || held.entry_price)
                : "—",
            )}
          </span>
        ) : (
          <span class="soft">{text.flat}</span>
        )}
      </td>
      <td class="num" data-label={say.unrealized}>
        {held && <Money value={held.unrealized} live />}
      </td>
      <td class="num" data-label={session}>
        {real ? <RealSession real={bot.real} /> : <Money value={bot.pnl_session} live />}
      </td>
      <td class="num" data-label={say.total}>
        {real ? <RealTotal real={bot.real} /> : <Money value={bot.pnl_total} live />}
      </td>
      <td class="num" data-label={say.winRate} title={say.trades(int(bot.trades))}>
        {won === null ? (
          "—"
        ) : (
          <>
            {Math.round(won * 100)}%<Level value={won} />
          </>
        )}
      </td>
    </tr>
  );
}

/** Both fill prices recorded and trusted; a dash means nothing like that closed. */
function RealSession({ real }: Pick<Bot, "real">) {
  const { bots: say } = useText();
  if (!real?.trades_session_real) return <Money value={null} />;
  return (
    <span title={say.realSessionTip(real.trades_session_real)}>
      <Money value={real.pnl_session_real} live />
    </span>
  );
}

function RealTotal({ real }: Pick<Bot, "real">) {
  const { bots: say } = useText();
  if (!real) return <Money value={null} />;
  if (!real.trades)
    return (
      <span class="soft" title={say.noTrustedTip(real.unreliable + real.missing)}>
        {say.noTrusted}
      </span>
    );
  return (
    <span title={say.realTip(real.trades, real.estimated, signed(real.slippage_total))}>
      <Money value={real.pnl_total} live />
    </span>
  );
}

/** The bot's name and everything about it that is not as usual. */
function Name({ bot, open }: { bot: Bot; open: string }) {
  const text = useText();
  const { bots: say } = text;
  const { loss, sleeve, pending, regime } = bot;
  const state = text.states[bot.state] ?? bot.state;
  const seen =
    bot.heartbeat_age_s !== null
      ? ago(text, bot.heartbeat_age_s)
      : bot.state === "STOPPED"
        ? say.lastActivity(ago(text, bot.last_activity_age_s))
        : "—";
  const running = bot.state === "RUNNING";
  const tone = bot.state === "STOPPED" ? "off" : isAlive(bot.state) ? "warn" : "bad";
  return (
    <>
      <div class="name">
        {running && (
          <i class="running" role="img" aria-label={state} title={`${state} ${seen}`} />
        )}
        <a href={open} title={`${bot.symbol} ${bot.strategy || "—"}`}>
          {bot.bot_name}
        </a>
        {!running && (
          <>
            <span class="chip" data-tone={tone}>
              {state}
            </span>
            <small>{seen}</small>
          </>
        )}
        {bot.trading_mode === "semi_auto" && <span class="chip">{text.modes.semi_auto}</span>}
        {bot.session_stale && sleeve && (
          <span
            class="chip"
            data-tone="warn"
            title={
              text.stale.tip(staleReason(text, bot), sleeve.book_updated_at || "—") +
              (sleeve.added_trades && !sleeve.added_session
                ? text.stale.missing(sleeve.added_trades)
                : "")
            }
          >
            {text.stale.label}
          </span>
        )}
        {loss?.paused && (
          <span class="chip" data-tone="bad" title={loss.title}>
            {loss.badge}
          </span>
        )}
        {pending?.stop ? (
          <span class="warn">{say.stopping}</span>
        ) : (
          pending?.mode && (
            <span class="warn">{say.queued(text.modes[pending.mode] ?? pending.mode)}</span>
          )
        )}
        {bot.error && (
          <span class="bad" title={bot.error}>
            {say.unreadable}
          </span>
        )}
        {bot.inflight_call && <small>{say.waiting(bot.inflight_call)}</small>}
      </div>
      {loss?.text && <small>{loss.text}</small>}
      {regime && (
        <small class="regime">
          {text.regime.label}
          <span
            class={
              { "trending-up": "up", "trending-down": "down", transitional: "warn" }[
                regime.effective
              ]
            }
          >
            {text.regime.names[regime.effective] ?? (regime.effective || text.regime.unknown)}
          </span>
          <span>{text.regime.legs[regime.active_leg] ?? (regime.active_leg || text.flat)}</span>
          {regime.pause && (
            <span
              class="warn"
              title={text.regime.lockTip(
                Math.max(0, regime.pause.until_session - regime.pause.session_count),
              )}
            >
              {text.regime.lock}
            </span>
          )}
          {regime.news_suppressed && <span class="warn">{text.regime.news}</span>}
        </small>
      )}
    </>
  );
}
