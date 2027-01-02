import { type Account, type Fleet, getAccount, type RealBook } from "../../api";
import { isAlive, isReal } from "../../app/bots";
import { int, lots, shortTime } from "../../app/format";
import { useNow, usePoll } from "../../app/usePoll";
import { Level } from "../../components/Level";
import { Money } from "../../components/Money";
import { useText } from "../../i18n";
import { bookIsBehind, type Issue, total } from "./rules";

interface Props {
  fleet: Fleet;
  book: RealBook | null;
  bookFailed: boolean;
  issues: Issue[];
}

/** The account, its net position, and whether the bots are well. */
export function Strip({ fleet, book, bookFailed, issues }: Props) {
  return (
    <section class="strip">
      <Equity />
      <Net fleet={fleet} book={book} bookFailed={bookFailed} />
      <Health fleet={fleet} issues={issues} />
    </section>
  );
}

const STALE_S = 180;

/** The balance, or null when any part of it is missing. */
function readBalance(account: Account | null) {
  const { equity, available, updated_at } = account ?? {};
  const at = Date.parse(updated_at ?? "");
  if (equity === undefined || available === undefined || Number.isNaN(at)) return null;
  return { equity, available, at, label: shortTime(updated_at!) };
}

function Equity() {
  const { account: say } = useText();
  const balance = readBalance(usePoll(getAccount, 5000).data);
  // Checked every second: a page left open still turns stale.
  const stale = useNow() - (balance?.at ?? 0) > STALE_S * 1000;
  return (
    <div>
      <h3>{say.equity}</h3>
      {balance ? (
        <>
          <p class="value">{int(balance.equity)}</p>
          <p>
            {say.available} {int(balance.available)}
            {stale && (
              <span class="warn">
                {" "}
                {say.stale} {balance.label}
              </span>
            )}
          </p>
          {balance.equity > 0 && (
            <Level value={balance.available / balance.equity} label={say.level} />
          )}
        </>
      ) : (
        <p class="value soft">{say.unavailable}</p>
      )}
    </div>
  );
}

function Net({ fleet, book, bookFailed }: Omit<Props, "issues">) {
  const text = useText();
  const { account: say, orders } = text;
  const bots = fleet.bots.filter((b) => b.active && b.position);
  const held = bots.filter((b) => isReal(b.trading_mode));
  const unrealized = held.length > 0 && (
    <p title={say.unrealizedTip}>
      {say.unrealized} <Money value={total(held, (b) => b.position!.unrealized)} live />
    </p>
  );
  if (!book)
    return (
      <div>
        <h3>{say.holding}</h3>
        <p class="value">{bots.length}</p>
        {unrealized}
      </div>
    );

  const { net_qty: net, guard } = book;
  const target = book.pending_target_net;
  const behind = bookFailed || bookIsBehind(book, fleet);
  const blocked = guard.halted || guard.paused;
  return (
    <div>
      <h3>{say.net}</h3>
      <p class={`value ${net ? (net > 0 ? "up" : "down") : ""}`}>{lots(text, net)}</p>
      {!isReal(book.execution_mode) && <p class="warn">{say.paperBook}</p>}
      {!!net && !!book.avg_entry && (
        <p>
          {say.avg} {int(book.avg_entry)}
        </p>
      )}
      {unrealized}
      {/* Nothing to say about the orders while they run normally. */}
      {(blocked || guard.fill_pending || target !== null || behind) && (
        <p>
          {orders.label}{" "}
          <span class={blocked ? "bad" : undefined} title={guard.reason || undefined}>
            {guard.halted ? orders.halted : guard.paused ? orders.paused : orders.ok}
          </span>
          {guard.fill_pending && <span class="warn"> {orders.fillPending}</span>}
          {target !== null && <span class="warn"> {orders.target(lots(text, target))}</span>}
          {behind && (
            <span class={bookFailed ? "warn" : undefined}>
              {" "}
              {orders.updated(shortTime(book.updated_at))}
            </span>
          )}
        </p>
      )}
    </div>
  );
}

const MAX_DOTS = 24;

function Health({ fleet, issues }: Pick<Props, "fleet" | "issues">) {
  const { bots: say } = useText();
  const bots = fleet.bots.filter((b) => b.active);
  const alive = bots.filter((b) => isAlive(b.state)).length;
  const stopped = bots.filter((b) => b.state === "STOPPED").length;
  const toCheck = new Set(issues.flatMap((i) => i.bot?.id ?? [])).size;
  const allOk = bots.length > 0 && !issues.length && alive === bots.length;
  return (
    <div>
      <h3>{say.running}</h3>
      <p class="value">
        {alive} / {bots.length}
      </p>
      {stopped > 0 && <p>{say.stopped(stopped)}</p>}
      {toCheck > 0 && <p class="warn">{say.toCheck(toCheck)}</p>}
      {allOk && <p>{say.allOk}</p>}
      {bots.length <= MAX_DOTS && (
        <p class="dots" aria-hidden="true">
          {bots.map((b) => (
            <i
              key={b.id}
              title={b.bot_name}
              data-tone={b.state === "STOPPED" ? "off" : isAlive(b.state) ? "ok" : "bad"}
            />
          ))}
        </p>
      )}
    </div>
  );
}
