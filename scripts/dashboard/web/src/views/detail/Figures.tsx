import type { ComponentChildren } from "preact";
import type { Bot, Fleet } from "../../api";
import { maybeReal } from "../../app/bots";
import { int, shownSession, signed } from "../../app/format";
import { Level } from "../../components/Level";
import { Money } from "../../components/Money";
import { useText } from "../../i18n";
import { useDetailText } from "../../i18n/detail";

interface CellProps {
  label: string;
  tip?: string;
  children: ComponentChildren;
  notes?: ComponentChildren;
}

const Cell = ({ label, tip, children, notes }: CellProps) => (
  <div>
    <h3>{label}</h3>
    <p class="value" title={tip}>
      {children}
    </p>
    {notes}
  </div>
);

/** The money the bot makes now comes first: real for a bot on real orders,
    simulated otherwise. The other record is under it. */
export function Figures({ bot, fleet }: { bot: Bot; fleet: Fleet | null }) {
  const text = useText();
  const { figures: say } = useDetailText();
  const { position: held, real } = bot;
  const session = fleet ? shownSession(text, fleet) : text.session.latest;
  const counted = !!real?.trades;
  const entry = held && (held.real_entry_price || held.entry_price);
  const sim = (value: number) => (
    <p>
      {say.sim} <Money value={value} live />
    </p>
  );
  const inReal = (value: number) =>
    counted && (
      <p>
        {say.real} <Money value={value} live />
      </p>
    );
  // Fills that cannot be trusted are always said.
  const left = real && [
    real.unreliable && say.unreliable(real.unreliable, real.trusted_from),
    real.missing && say.missing(real.missing),
  ].filter(Boolean);
  const excluded = !!left?.length && <p class="warn">{say.excluded(left.join("; "))}</p>;
  return (
    <section class="strip cells">
      <Cell
        label={text.bots.position}
        notes={
          held && (
            <p>
              {text.bots.unrealized} <Money value={held.unrealized} live />
            </p>
          )
        }
      >
        {held ? (
          <span class={held.side === "LONG" ? "up" : "down"}>
            {/* Zero means the entry price is unknown. */}
            {text.bots.size(text.sides[held.side] ?? held.side, held.size, entry ? int(entry) : "—")}
          </span>
        ) : (
          <span class="soft">{text.flat}</span>
        )}
      </Cell>
      {real && maybeReal(bot.trading_mode) ? (
        <>
          <Cell
            label={say.sessionReal(session)}
            tip={counted ? say.fills(real.trades_session) : undefined}
            notes={sim(bot.pnl_session)}
          >
            <Money value={counted ? real.pnl_session : null} live />
          </Cell>
          <Cell
            label={say.totalReal}
            tip={counted ? `${say.realTip(real.trades, real.estimated)}\n${text.lead.costs}` : undefined}
            notes={
              <>
                {sim(bot.pnl_total)}
                {excluded}
              </>
            }
          >
            {counted ? (
              <Money value={real.pnl_total} live />
            ) : (
              <span class="soft">{text.bots.noTrusted}</span>
            )}
          </Cell>
          {counted && (
            <Cell label={say.slippage} tip={say.slippageTip(signed(real.sim_pnl_same_trades))}>
              <Money value={real.slippage_total} live />
            </Cell>
          )}
        </>
      ) : (
        <>
          <Cell label={session} notes={!!real?.trades_session && inReal(real.pnl_session)}>
            <Money value={bot.pnl_session} live />
          </Cell>
          <Cell
            label={say.totalSim}
            notes={
              real && (
                <>
                  {inReal(real.pnl_total)}
                  {excluded}
                </>
              )
            }
          >
            <Money value={bot.pnl_total} live />
          </Cell>
        </>
      )}
      <Cell label={text.bots.winRate} notes={<p>{text.bots.trades(int(bot.trades))}</p>}>
        {bot.win_rate === null ? (
          "—"
        ) : (
          <>
            {Math.round(bot.win_rate * 100)}%<Level value={bot.win_rate} />
          </>
        )}
      </Cell>
    </section>
  );
}
