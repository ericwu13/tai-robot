import type { ComponentChildren } from "preact";
import { useLayoutEffect, useRef } from "preact/hooks";
import type { BotDetail, Decision, Fleet, Trade } from "../../api";
import { maybeReal } from "../../app/bots";
import { dayName, int, shownSession } from "../../app/format";
import { Money } from "../../components/Money";
import { Seg } from "../../components/Seg";
import { useFirst } from "../../components/useFirst";
import { useText } from "../../i18n";
import { useDetailText } from "../../i18n/detail";
import type { Picked } from "./Detail";
import { RegimeEvidence } from "./Regime";

export type Tab = "trades" | "decisions" | "regime" | "log";

interface Props {
  detail: BotDetail;
  fleet: Fleet | null;
  tab: Tab;
  onTab: (tab: Tab) => void;
  picked: Picked | null;
  onClear: () => void;
}

/** What the bot did, decided and logged. */
export function Records({ detail, fleet, tab, onTab, picked, onClear }: Props) {
  const { records: say } = useDetailText();
  const tabs: Tab[] = ["trades", "decisions", ...(detail.regime ? (["regime"] as const) : []), "log"];
  return (
    <section class="panel records">
      <div class="toolbar">
        <Seg
          name="records"
          legend={say.label}
          value={tab}
          onChange={onTab}
          options={tabs.map((value) => ({ value, label: say.tabs[value] }))}
        />
      </div>
      {tab === "trades" && (
        <Trades detail={detail} fleet={fleet} picked={picked} onClear={onClear} />
      )}
      {tab === "decisions" && <Decisions decisions={detail.decisions} />}
      {tab === "regime" && detail.regime && <RegimeEvidence regime={detail.regime} />}
      {tab === "log" && <Log file={detail.log_file} lines={detail.log} />}
    </section>
  );
}

/** This year's times drop the year. */
const tradeTime = (at: string, now: string) =>
  (at.slice(0, 4) === now.slice(0, 4) ? at.slice(5, 16) : at.slice(0, 16)) || "—";

type TradesProps = Pick<Props, "detail" | "fleet" | "picked" | "onClear">;

function Trades({ detail: { bot, trades }, fleet, picked, onClear }: TradesProps) {
  const text = useText();
  const { records: say } = useDetailText();
  const now = fleet?.now ?? "";
  const listed = picked ? trades.filter((t) => t.session === picked.night) : trades;
  const [shown, more] = useFirst(listed);
  const real = !!bot.real || maybeReal(bot.trading_mode);
  const columns = real ? 9 : 7;
  // By the time each closed, not by position: the log may be out of order.
  const start = bot.session_start;
  const fresh = (t: Trade) => !!start && t.exit_dt.slice(0, 16) >= start;
  const recent = trades.filter(fresh);
  const grouped = !picked && recent.length > 0 && recent.length < trades.length;
  const older = shown.filter((t) => !fresh(t));
  const row = (t: Trade, i: number) => (
    <tr key={`${t.entry_dt}${t.exit_dt}${i}`}>
      <td class={`side ${t.side === "LONG" ? "up" : "down"}`}>{text.sides[t.side] ?? t.side}</td>
      <td data-label={say.entryTime} title={t.entry_dt}>
        {tradeTime(t.entry_dt, now)}
      </td>
      <td class="num" data-label={say.entry}>
        <Price sim={t.entry_price} real={t.real_entry_price} />
      </td>
      <td class="exit-time" data-label={say.exitTime} title={t.exit_dt}>
        {tradeTime(t.exit_dt, now)}
      </td>
      <td class="num exit-price" data-label={say.exit}>
        {t.exit_price ? <Price sim={t.exit_price} real={t.real_exit_price} /> : "—"}
      </td>
      <td class="num sim" data-label={say.sim}>
        <Money value={t.pnl} />
      </td>
      {real && (
        <td class="num real" data-label={say.real}>
          <RealPnl trade={t} />
        </td>
      )}
      <td class="why" data-label={say.why}>{say.exits[t.exit_tag] ?? (t.exit_tag || "—")}</td>
      {real && <td class="source">{say.sources[t.source] ?? (t.source || "—")}</td>}
    </tr>
  );
  const heading = (label: ComponentChildren) => (
    <tr class="section">
      <th colSpan={columns} scope="rowgroup">
        {label}
      </th>
    </tr>
  );
  return (
    <>
      <table class="trades">
        <thead>
          <tr>
            <th>{say.side}</th>
            <th>{say.entryTime}</th>
            <th class="num">{say.entry}</th>
            <th>{say.exitTime}</th>
            <th class="num">{say.exit}</th>
            <th class="num">{say.sim}</th>
            {real && <th class="num">{say.real}</th>}
            <th>{say.why}</th>
            {real && <th>{say.source}</th>}
          </tr>
        </thead>
        {picked && (
          <tbody>
            {heading(
              <>
                {say.filter(dayName(text, picked.night, picked.day, now), listed.length)}{" "}
                <button type="button" onClick={onClear}>
                  {say.clear}
                </button>
              </>,
            )}
          </tbody>
        )}
        {grouped ? (
          <>
            <tbody>
              {heading(
                <>
                  {say.session(fleet ? shownSession(text, fleet) : text.session.latest, recent.length)}
                  {bot.real && (
                    <small>
                      {bot.real.trades_session_real ? (
                        <>
                          {say.sources.real} <Money value={bot.real.pnl_session_real} />{" "}
                          {say.count(bot.real.trades_session_real)}
                        </>
                      ) : (
                        say.noTrusted
                      )}
                    </small>
                  )}
                </>,
              )}
              {shown.filter(fresh).map(row)}
            </tbody>
            {older.length > 0 && (
              <tbody>
                {heading(say.older)}
                {older.map(row)}
              </tbody>
            )}
          </>
        ) : (
          <tbody>
            {shown.map(row)}
            {listed.length === 0 && (
              <tr>
                <td class="empty" colSpan={columns}>
                  {!picked ? say.noTrades : picked.traded ? say.notInList : say.noneClosed}
                </td>
              </tr>
            )}
          </tbody>
        )}
      </table>
      {more}
    </>
  );
}

/** The simulated price the P&L beside it comes from, and the fill when it differs. */
function Price({ sim, real }: { sim: number; real: number }) {
  const { records: say } = useDetailText();
  return (
    <>
      {int(sim)}
      {!!real && real !== sim && <small>{say.actual(int(real))}</small>}
    </>
  );
}

function RealPnl({ trade: t }: { trade: Trade }) {
  const text = useText();
  const { records: say } = useDetailText();
  if (t.real_status === "real")
    return (
      <span title={`${text.lead.gross} ${int(t.real_pnl ?? 0)}`}>
        <Money value={t.real_net} />
      </span>
    );
  if (t.real_status === "estimated")
    return (
      <span title={t.real_reason}>
        <Money value={t.real_net} /> <span class="soft">{say.est}</span>
      </span>
    );
  const why = { unreliable: say.unreliable, missing: say.noPrice }[t.real_status];
  return (
    <span class="soft" title={why && t.real_reason}>
      {why ?? "—"}
    </span>
  );
}

function Decisions({ decisions }: { decisions: Decision[] }) {
  const text = useText();
  const { records: say } = useDetailText();
  const [shown, more] = useFirst(decisions);
  return (
    <>
      <table class="decisions">
        <thead>
          <tr>
            <th>{say.barTime}</th>
            <th>{say.action}</th>
            <th>{say.side}</th>
            <th class="num">{say.price}</th>
            <th>{say.reason}</th>
          </tr>
        </thead>
        <tbody>
          {shown.map((d, i) => {
            const blocked = text.issues.blocked[d.action];
            return (
              <tr key={`${d.bar_dt}${i}`}>
                <td>{d.bar_dt}</td>
                <td class={blocked && "warn"}>{blocked ?? say.actions[d.action] ?? d.action}</td>
                <td data-label={say.side}>{text.sides[d.side] ?? (d.side || "—")}</td>
                <td class="num" data-label={say.price}>
                  {d.price ? int(d.price) : "—"}
                </td>
                <td class="reason wide">{d.reason}</td>
              </tr>
            );
          })}
          {decisions.length === 0 && (
            <tr>
              <td class="empty" colSpan={5}>
                {say.noDecisions}
              </td>
            </tr>
          )}
        </tbody>
      </table>
      {more}
    </>
  );
}

const TONES: Record<string, string> = { P1: "bad", P2: "warn", P3: "strong" };

/** The newest lines; it follows them while scrolled to the end. */
function Log({ file, lines }: { file: string; lines: BotDetail["log"] }) {
  const { records: say } = useDetailText();
  const box = useRef<HTMLPreElement>(null);
  const atEnd = useRef(true);
  useLayoutEffect(() => {
    if (atEnd.current) box.current!.scrollTop = box.current!.scrollHeight;
  }, [lines]);
  return (
    <>
      <p class="notes pad" title={say.redacted}>
        {file ? say.logFile(file, lines.length) : say.noLog}
      </p>
      <pre
        ref={box}
        tabIndex={0}
        aria-label={say.tabs.log}
        onScroll={(e) => {
          const { scrollTop, clientHeight, scrollHeight } = e.currentTarget;
          atEnd.current = scrollTop + clientHeight >= scrollHeight - 20;
        }}
      >
        {lines.map(({ text, sev }, i) => (
          <span key={i} class={TONES[sev]}>
            {text}
            {"\n"}
          </span>
        ))}
      </pre>
    </>
  );
}
