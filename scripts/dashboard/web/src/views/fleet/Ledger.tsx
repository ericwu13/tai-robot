import { useState } from "preact/hooks";
import { BOOK_RANGES, type Book, type BookRange, type Order, type RealBook, type Sum, type Trip } from "../../api";
import { dayName, int, lots, shortTime, signed } from "../../app/format";
import { hashOf } from "../../app/route";
import { useSwitch } from "../../app/useSetting";
import { Money } from "../../components/Money";
import { useText } from "../../i18n";
import { gapNote, holdings, sumTrips } from "./holdings";

interface Props {
  book: Book | null;
  range: BookRange;
  onRange: (range: BookRange) => void;
  /** The server's clock. */
  now: string;
}

/** The real account's book: what it holds, every closed trade, every order. */
export function Ledger({ book, range, onRange, now }: Props) {
  const text = useText();
  const { book: say } = text;
  const [open, setOpen] = useSwitch("bookOpen");
  if (!book?.available)
    return book?.status === "ambiguous" ? (
      <section class="ledger">
        <h2>{say.title}</h2>
        <p class="warn">{say.ambiguous}</p>
      </section>
    ) : null;

  const { period } = book;
  const tip = [
    `${say.gross} ${int(period.gross_pnl)}`,
    `${text.bots.trades(int(period.trades))} ${text.lead.record(period.wins, period.losses)}`,
    book.updated_at && say.updated(shortTime(book.updated_at)),
  ];
  return (
    <details class="ledger" open={open} onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary>
        <h2>{say.title}</h2>
        <span class="chip">{text.modes[book.execution_mode] ?? book.execution_mode}</span>
        <span title={tip.filter(Boolean).join("\n")}>
          {say.allTime} <Money value={period.net_pnl} />
        </span>
      </summary>
      {open && <Body book={book} range={range} onRange={onRange} now={now} />}
    </details>
  );
}

function Body({ book, range, onRange, now }: Props & { book: RealBook }) {
  const text = useText();
  const { book: say } = text;
  const { bridge, history } = book;
  const today = dayName(text, book.current_night, book.current_trading_day, now);
  const gap = gapNote(text, book);
  return (
    <div class="ledger-body" aria-busy={book.range !== range}>
      <div class="holdings">
        <h3>目前持有 Holdings now</h3>
        {holdings(book).map((line) => (
          <p key={line}>{line}</p>
        ))}
      </div>
      <label class="range">
        {say.range}
        <select
          value={range}
          onChange={(e) => onRange(e.currentTarget.value as BookRange)}
        >
          {BOOK_RANGES.map((value) => (
            <option key={value} value={value}>
              {value === "today" ? today : say.ranges[value]}
            </option>
          ))}
        </select>
      </label>
      <Trips book={book} />
      <Days book={book} now={now} />
      <div class="notes">
        {[
          [say.bridge, bridge.session] as const,
          [say.dayBridge, bridge.trading_day] as const,
        ].map(
          ([line, b], i) =>
            b && (
              <p key={i}>
                {line(signed(b.bridge_net), signed(b.account_net), signed(b.strategy_net))}
              </p>
            ),
        )}
        {gap && <p>{gap}</p>}
      </div>
      <Orders book={book} today={today} />
      <div class="notes prose">
        <p>
          {[
            say.notes.history,
            book.open_episode && say.notes.open,
            history.notes.includes("no_pre_cutover_recovered") && say.notes.noEarlier,
            history.skipped_log_lines > 0 && say.notes.skipped(history.skipped_log_lines),
          ]
            .filter(Boolean)
            .join(" ")}
        </p>
        <p>{say.notes.legend}</p>
      </div>
    </div>
  );
}

/** What a total leaves out or guesses. */
function Caveats({ of }: { of: Sum }) {
  const text = useText();
  return (
    <>
      {of.missing > 0 && <small class="warn">{text.excluded(of.missing)}</small>}
      {of.estimated > 0 && <small class="warn">{text.estimates(of.estimated)}</small>}
    </>
  );
}

function Trips({ book }: { book: RealBook }) {
  const text = useText();
  const { book: say } = text;
  const trips = book.sleeve_trips;
  const sum = sumTrips(trips);
  return (
    <table class="trips">
      <thead>
        <tr>
          <th>{say.entryTime}</th>
          <th class="num">{say.entry}</th>
          <th>{say.exitTime}</th>
          <th class="num">{say.exit}</th>
          <th>{say.side}</th>
          <th class="num">{say.lots}</th>
          <th class="num">{say.gross}</th>
          <th class="num">{say.net}</th>
          <th>{say.result}</th>
          <th>{say.strategy}</th>
        </tr>
      </thead>
      <tbody>
        {/* Over the whole history the account's own total below says it. */}
        {book.range !== "all" && trips.length > 0 && (
          <tr class="section">
            <th class="wide" colSpan={6} scope="row">
              {say.selected} <small>{text.bots.trades(int(sum.trades))}</small>{" "}
              <small>{text.lead.record(sum.wins, sum.losses)}</small>
            </th>
            <td class="num" data-label={say.gross}>
              <Money value={sum.gross_pnl} />
            </td>
            <td class="num" data-label={say.net}>
              <Money value={sum.net_pnl} />
            </td>
            <td class="wide" colSpan={2}>
              <Caveats of={sum} />
            </td>
          </tr>
        )}
        {trips.map((trip, i) => (
          <TripRow key={`${trip.exit_time} ${trip.strategy} ${i}`} trip={trip} />
        ))}
        {trips.length === 0 && (
          <tr>
            <td class="empty wide" colSpan={10}>
              {book.period.trades > 0
                ? say.noTripsInRange
                : book.orders_file
                  ? say.noTrips
                  : say.noLog}
            </td>
          </tr>
        )}
      </tbody>
    </table>
  );
}

function TripRow({ trip }: { trip: Trip }) {
  const text = useText();
  const { book: say } = text;
  const unknown = <span class="soft">{trip.unattributed ? say.unattributed : say.noPrice}</span>;
  const price = (value: number | null) =>
    value === null ? (
      unknown
    ) : (
      <>
        {int(value)}
        {trip.estimated && <small> {say.estimate}</small>}
      </>
    );
  return (
    <tr>
      <td data-label={say.entryTime}>{shortTime(trip.entry_time)}</td>
      <td class="num" data-label={say.entry}>
        {price(trip.entry_price)}
      </td>
      <td data-label={say.exitTime}>{shortTime(trip.exit_time)}</td>
      <td class="num" data-label={say.exit}>
        {price(trip.exit_price)}
      </td>
      <td data-label={say.side}>
        <span class={trip.side === "LONG" ? "up" : trip.side === "SHORT" ? "down" : ""}>
          {text.sides[trip.side] ?? "—"}
        </span>
      </td>
      <td class="num" data-label={say.lots}>
        {trip.lots}
      </td>
      <td class="num" data-label={say.gross}>
        {trip.missing ? unknown : <Money value={trip.gross_pnl} />}
      </td>
      <td class="num" data-label={say.net}>
        {trip.missing ? unknown : <Money value={trip.net_pnl} />}
      </td>
      <td data-label={say.result}>
        {trip.unattributed || trip.missing ? unknown : (say.results[trip.result] ?? "—")}
        {trip.estimated && <small> {say.estimate}</small>}
      </td>
      <td class="strategy" data-label={say.strategy}>
        {trip.strategy || "—"}
      </td>
    </tr>
  );
}

function Days({ book, now }: { book: RealBook; now: string }) {
  const text = useText();
  const { book: say } = text;
  const cells = (sum: Sum) => (
    <>
      <td class="num" data-label={say.gross}>
        <Money value={sum.gross_pnl} />
      </td>
      <td class="num" data-label={say.net}>
        <Money value={sum.net_pnl} />
      </td>
      <td class="num" data-label={say.trades}>
        {int(sum.trades)}
      </td>
      <td class="num" data-label={say.wins}>
        {int(sum.wins)}
      </td>
      <td class="num" data-label={say.losses}>
        {int(sum.losses)}
      </td>
    </>
  );
  return (
    <table class="days">
      <thead>
        <tr>
          <th>{say.sessions}</th>
          <th class="num">{say.gross}</th>
          <th class="num">{say.net}</th>
          <th class="num">{say.trades}</th>
          <th class="num">{say.wins}</th>
          <th class="num">{say.losses}</th>
        </tr>
      </thead>
      <tbody>
        <tr class="section">
          <th class="wide" scope="row">
            {say.period} <Caveats of={book.period} />
          </th>
          {cells(book.period)}
        </tr>
        {book.days.map((day) => (
          <tr key={day.trading_day}>
            <td class="wide">{dayName(text, day.night, day.trading_day, now)}</td>
            {cells(day)}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function Orders({ book, today }: { book: RealBook; today: string }) {
  const { book: say } = useText();
  const [open, setOpen] = useState(false);
  const [all, setAll] = useState(false);
  const current = book.orders.filter((o) => o.today);
  const earlier = book.orders.length - current.length;
  const rows = all ? book.orders : current;
  return (
    <details class="orders" open={open} onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary>{say.orders}</summary>
      <table>
        <thead>
          <tr>
            <th>{say.time}</th>
            <th>{say.orderSide}</th>
            <th class="num">{say.lots}</th>
            <th>{say.netMove}</th>
            <th class="num">{say.fill}</th>
            <th>{say.legs}</th>
            <th>{say.reason}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((order) => (
            <OrderRow key={order.seq || order.time} order={order} />
          ))}
          {rows.length === 0 && (
            <tr>
              <td class="empty wide" colSpan={7}>
                {book.orders_file ? say.noOrders(today) : say.noLog}
              </td>
            </tr>
          )}
        </tbody>
      </table>
      {earlier > 0 && (
        <button type="button" onClick={() => setAll(!all)}>
          {all ? say.hideEarlier : say.earlier(earlier)}
        </button>
      )}
    </details>
  );
}

function OrderRow({ order }: { order: Order }) {
  const text = useText();
  const { book: say } = text;
  const move = `${lots(text, order.net_from)} → ${lots(text, order.net_to)}`;
  const tip =
    order.price_source === "paper" ? say.paperTip : order.estimated ? say.estimateTip : undefined;
  return (
    <tr>
      <td data-label={say.time}>
        {order.today ? order.time.slice(11, 19) : shortTime(order.time)}
      </td>
      <td data-label={say.orderSide}>
        <span class={order.side === "BUY" ? "up" : order.side === "SELL" ? "down" : ""}>
          {say.orderSides[order.side] ?? "—"}
        </span>
      </td>
      <td class="num" data-label={say.lots}>
        {order.filled && order.filled !== order.qty ? `${order.filled}/${order.qty}` : order.qty}
      </td>
      <td class="move" data-label={say.netMove}>
        {move} <small>{say.effects[order.effect] ?? order.effect}</small>
      </td>
      <td class="num" data-label={say.fill} title={tip}>
        {order.price ? int(order.price) : "—"}
        {!!order.price && order.estimated && <small> {say.estimate}</small>}
      </td>
      <td class="wide" data-label={say.legs}>
        {order.legs.map((leg, i) => (
          <div key={`${leg.bot_id} ${leg.action} ${i}`}>
            <a href={hashOf({ view: "bot", id: leg.bot_id })} title={leg.bot_id}>
              {leg.strategy || leg.sleeve}
            </a>{" "}
            {say.legActions[leg.action] ?? leg.action} {text.sides[leg.side] ?? leg.side}
            {!!leg.real_price && <small> @{int(leg.real_price)}</small>}
            {leg.open && <small> {say.legOpen}</small>}
            {leg.hedge && (
              <span
                class="chip"
                title={(leg.action === "entry" ? say.nettedEntry : say.nettedExit)(move)}
              >
                {say.netted}
              </span>
            )}
          </div>
        ))}
        {order.legs.length === 0 && (
          <span class="soft" title={say.noLegTip}>
            {say.noLeg}
          </span>
        )}
      </td>
      <td class="wide reason" data-label={say.reason}>
        {order.reason || "—"}
      </td>
    </tr>
  );
}
