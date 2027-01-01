import type { ComponentChildren } from "preact";
import { useState } from "preact/hooks";
import type { Fleet, PnlHistory, RealBook } from "../../api";
import { int, sessionName, shownSession, signed } from "../../app/format";
import type { Poll } from "../../app/usePoll";
import { useSetting } from "../../app/useSetting";
import { Level } from "../../components/Level";
import { Money, RollingMoney } from "../../components/Money";
import { PnlChart } from "../../components/PnlChart";
import { Seg } from "../../components/Seg";
import {
  clampView,
  fromPeak,
  hasAccount,
  inView,
  type Money as MoneyKind,
  RANGES,
  rangeView,
  toDays,
  type View,
} from "../../components/series";
import { type Strings, useText } from "../../i18n";

interface Props {
  fleet: Fleet;
  book: RealBook | null;
  history: Poll<PnlHistory>;
  money: MoneyKind;
  /** Null while nothing here is real money. */
  onMoney: ((money: MoneyKind) => void) | null;
  market: boolean;
  onMarket: (on: boolean) => void;
}

/** The page's answer: this session's P&L, beside how it got there. */
export function Lead({ fleet, book, history, money, onMoney, market, onMarket }: Props) {
  const text = useText();
  const [range, setRange] = useSetting("fleetPnlRange", RANGES);
  // A view the reader zoomed to, tied to the first day so older days that
  // arrive later do not move it.
  const [custom, setCustom] = useState<(View & { first: string }) | null>(null);

  const now = figure(text, fleet, book, money);
  const days = history.data ? toDays(history.data, money) : [];
  const account = hasAccount(history.data?.points ?? []);
  const shift = custom ? days.findIndex((d) => d.day === custom.first) : -1;
  const view =
    custom && shift >= 0
      ? clampView({ from: custom.from + shift, to: custom.to + shift }, days.length)
      : rangeView(days, range);
  const seen = inView(days, view);
  const biggest = Math.max(...[...seen, ...days.slice(-1)].map((d) => Math.abs(d.pnl)), 0);
  const size = Math.abs(now.value ?? 0);
  return (
    <section class="lead">
      <div class="lead-figure">
        <Seg
          name="money"
          legend={text.money.label}
          value={money}
          onChange={(next) => onMoney?.(next)}
          options={[
            {
              value: "real",
              label: text.money.real,
              unavailable: onMoney ? undefined : text.money.noReal,
            },
            { value: "sim", label: text.money.sim },
          ]}
        />
        <h2>{now.label}</h2>
        <p class="figure" title={now.tip || undefined}>
          <RollingMoney key={money} value={now.value} />
        </p>
        {size > 0 && days.length > 0 && (
          <Level
            value={size / Math.max(size, biggest)}
            tone={now.value! > 0 ? "up" : "down"}
            label={text.lead.level}
          />
        )}
        <div class="notes">{now.notes}</div>
        {seen.length > 0 && (
          <WindowSummary
            label={custom ? text.lead.custom : text.pnl.ranges[range]}
            seen={seen}
            peak={fromPeak(days)}
            account={account}
          />
        )}
      </div>
      <div class="lead-plot">
        <div class="toolbar">
          <Seg
            name="range"
            legend={text.pnl.range}
            value={range}
            onChange={(next) => {
              setRange(next);
              setCustom(null);
            }}
            options={(["7d", "30d", "90d", "all"] as const).map((value) => ({
              value,
              label: text.pnl.ranges[value],
            }))}
          />
          {custom && (
            <button type="button" onClick={() => setCustom(null)}>
              {text.reset}
            </button>
          )}
          <label class="check" title={text.pnl.marketTip}>
            <input
              type="checkbox"
              checked={market}
              onChange={(e) => onMarket(e.currentTarget.checked)}
            />
            {text.pnl.market}
          </label>
        </div>
        {days.length > 0 ? (
          <PnlChart
            days={days}
            view={view}
            onView={(next) => setCustom({ ...next, first: days[0]!.day })}
            sim={money === "sim"}
            account={account}
            symbol={market ? history.data?.market?.symbol : undefined}
            now={fleet.now}
          />
        ) : (
          <p class="empty">
            {history.data
              ? text.pnl.empty
              : history.failed
                ? text.pnl.failed
                : text.market.loading}
          </p>
        )}
      </div>
    </section>
  );
}

interface WindowProps {
  label: string;
  seen: ReturnType<typeof toDays>;
  peak: number;
  account: boolean;
}

/** What the days on the chart add up to. */
function WindowSummary({ label, seen, peak, account }: WindowProps) {
  const text = useText();
  const sum = (of: (day: (typeof seen)[number]) => number) => seen.reduce((n, d) => n + of(d), 0);
  const count = (is: (pnl: number) => boolean) => seen.filter((d) => is(d.pnl)).length;
  const missing = sum((d) => d.missing);
  const estimated = sum((d) => d.estimated);
  return (
    <div class="window">
      <h3>{label}</h3>
      <p class="sum" title={text.lead.upDown(count((n) => n > 0), count((n) => n < 0))}>
        <Money value={sum((d) => d.pnl)} />
      </p>
      <div class="notes">
        <p>
          {peak < 0 ? (
            <>
              {text.lead.fromPeak} <Money value={peak} />
            </>
          ) : (
            text.lead.atPeak
          )}
        </p>
        {missing > 0 && <p class="warn">{text.excluded(missing)}</p>}
        {estimated > 0 && (
          <p class="warn">{account ? text.estimates(estimated) : text.lead.notCounted(estimated)}</p>
        )}
      </div>
    </div>
  );
}

interface Figure {
  label: string;
  /** Null when everything that closed lacks a price. */
  value: number | null;
  tip?: string;
  notes: ComponentChildren;
}

/** This session's P&L and everything that qualifies it. */
function figure(text: Strings, fleet: Fleet, book: RealBook | null, money: MoneyKind): Figure {
  const { lead } = text;
  const session = shownSession(text, fleet);
  const bots = fleet.bots.filter((b) => b.active);
  const sum = (of: (bot: (typeof bots)[number]) => number | undefined) =>
    bots.reduce((n, b) => n + (of(b) ?? 0), 0);
  // The chart's last column is the night before plus this day session: say
  // that total too, so the figure and the column never look at odds.
  const night = fleet.market.shown?.slot === "DAY" && bots.find((b) => b.trading_day_start);
  const withNight = (whole: number, value: number) =>
    night &&
    whole !== value && (
      <p>
        {lead.withNight(sessionName(text, night.trading_day_start!, "NIGHT"))}
        <Money value={whole} live />
      </p>
    );

  if (money === "sim") {
    const value = sum((b) => b.pnl_session);
    return {
      label: lead.sim(session),
      value,
      notes: (
        <>
          {withNight(sum((b) => b.pnl_today), value)}
          <p>{lead.simNote}</p>
        </>
      ),
    };
  }
  if (book) {
    const { trades, wins, losses, missing, estimated, gross_pnl, net_pnl } = book.session;
    return {
      label: lead.real(session),
      value: !trades && missing ? null : net_pnl,
      tip: trades
        ? [lead.record(wins, losses), `${lead.gross} ${int(gross_pnl)}`, lead.costs].join("\n")
        : "",
      notes: (
        <>
          {!trades && <p>{lead.noneClosed}</p>}
          {withNight(book.today.net_pnl, net_pnl)}
          <BrokerLine broker={book.broker_period} />
          {!!book.open_episode && <p class="warn">{lead.openPart}</p>}
          {missing > 0 && <p class="warn">{text.excluded(missing)}</p>}
          {estimated > 0 && <p class="warn">{text.estimates(estimated)}</p>}
        </>
      ),
    };
  }
  // No account book: a bot switched to paper keeps what it made for real.
  const closed = sum((b) => b.real?.trades_session);
  const counted = sum((b) => (b.real?.trades_session ? b.real.trades_session_real : 0));
  const value = sum((b) => (b.real?.trades_session ? b.real.pnl_session_real : 0));
  return {
    label: lead.real(session),
    value: counted || !closed ? value : null,
    notes: (
      <>
        {withNight(sum((b) => b.real?.pnl_today_real), value)}
        <p>{closed ? lead.costs : lead.noneClosed}</p>
        {closed > counted && <p class="warn">{lead.notCounted(closed - counted)}</p>}
      </>
    ),
  };
}

/** The broker's own figure over the same sessions: the two should agree, and a
    gap is said beside it. */
function BrokerLine({ broker }: { broker: RealBook["broker_period"] }) {
  const { broker: say } = useText();
  if (!broker) return null;
  const tip = [
    say.now(signed(broker.raw)),
    broker.removed ? say.removed(signed(broker.removed)) : "",
    broker.open ? say.open : broker.agrees ? say.agrees : "",
  ];
  return (
    <p title={tip.filter(Boolean).join("\n")}>
      {say.label} <Money value={broker.value} live />
      {broker.agrees && " ✓"}
      {broker.agrees === false && <span class="warn"> {say.off(signed(broker.diff))}</span>}
    </p>
  );
}
