import { useCallback } from "preact/hooks";
import { type Book, type BookRange, type Fleet, getPnlHistory } from "../../api";
import { isReal } from "../../app/bots";
import { hashOf } from "../../app/route";
import { type Poll, usePoll } from "../../app/usePoll";
import { useSwitch } from "../../app/useSetting";
import { hasReal } from "../../components/series";
import { useText } from "../../i18n";
import { Bots } from "./Bots";
import { Lead } from "./Lead";
import { Ledger } from "./Ledger";
import { findIssues, type Issue } from "./rules";
import { Strip } from "./Strip";

interface Props {
  fleet: Fleet;
  book: Poll<Book>;
  range: BookRange;
  onRange: (range: BookRange) => void;
  /** Paper figures were asked for. */
  paper: boolean;
  onPaper: (paper: boolean) => void;
}

/** Every bot at once: what they made, the account behind them, their state. */
export function Overview({ fleet, book, range, onRange, paper, onPaper }: Props) {
  const text = useText();
  const [retired, setRetired] = useSwitch("showRetired");
  const [realOnly, setRealOnly] = useSwitch("fleetRealOnly");
  const [market, setMarket] = useSwitch("fleetPnlMarket");
  const history = usePoll(
    useCallback(
      (signal: AbortSignal) => getPnlHistory({ retired, realOnly, market }, signal),
      [retired, realOnly, market],
    ),
    60_000,
  );

  const account = book.data?.available ? book.data : null;
  // Real money first; paper when it is asked for or nothing here is real.
  const anyReal =
    !!account ||
    fleet.bots.some((b) => b.active && (isReal(b.trading_mode) || !!b.real?.trades)) ||
    hasReal(history.data?.points ?? []);
  const money = paper || !anyReal ? "sim" : "real";
  const issues = findIssues(text, fleet, book.data, book.failed);
  return (
    <div class="view">
      {issues.length > 0 && <Issues issues={issues} />}
      <Lead
        fleet={fleet}
        book={account}
        history={history}
        money={money}
        onMoney={anyReal ? (next) => onPaper(next === "sim") : null}
        market={market}
        onMarket={setMarket}
      />
      <Strip fleet={fleet} book={account} bookFailed={book.failed} issues={issues} />
      <Bots
        fleet={fleet}
        book={account}
        money={money}
        retired={retired}
        onRetired={setRetired}
        realOnly={realOnly}
        onRealOnly={setRealOnly}
      />
      <Ledger book={book.data} range={range} onRange={onRange} now={fleet.now} />
    </div>
  );
}

function Issues({ issues }: { issues: Issue[] }) {
  const text = useText();
  return (
    <ul class="issues" aria-label={text.issues.label}>
      {issues.map(({ bot, what, why }) => (
        <li key={`${bot?.id} ${what}`}>
          {bot && <a href={hashOf({ view: "bot", id: bot.id })}>{bot.bot_name}</a>} <b>{what}</b>{" "}
          {why && <span>{why}</span>}
        </li>
      ))}
    </ul>
  );
}
