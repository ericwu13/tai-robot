import { useSetting } from "../../app/useSetting";
import { Seg } from "../../components/Seg";
import { type NewsStrings, useNewsText } from "../../i18n/news";
import type { Bias, Pulse, Risk } from "./api";
import { score, whole } from "./rules";

const VIEWS = ["pure", "fused"] as const;
const TONES: Record<string, string> = { up: "up", down: "down", unknown: "soft" };

/** Where the market stands. Three separate reads, never one score: the risk
    leads (it sets the size), the trend comes under it, and the votes have the
    table beside them. */
export function Direction({ bias }: { bias: Pulse["bias"] }) {
  const { bias: say } = useNewsText();
  if (!bias.available)
    return <p class="lead-figure soft">{bias.error ? say.error(bias.error) : say.none}</p>;
  const { level, reasons, atr_ratio: ratio } = bias.risk;
  return (
    <div class="lead-figure">
      <h2 title={ratio === null ? undefined : say.ratio(ratio)}>{say.risk}</h2>
      <p class={level === "high" ? "word warn" : "word"}>{say.levels[level] ?? say.unknown}</p>
      <ul class="because">
        {reasons.map((reason) => (
          <li key={reason.code}>
            <Why reason={reason} />
          </li>
        ))}
        {ratio === null && <li>{say.noRatio}</li>}
        {level === "high" && <li>{say.size}</li>}
      </ul>
      <Backdrop bias={bias} />
    </div>
  );
}

function Why({ reason }: { reason: Risk }) {
  const { bias: say, comma } = useNewsText();
  switch (reason.code) {
    case "atr":
      return <>{say.atr(reason.value)}</>;
    case "wide_day":
      return <>{say.wideDay(reason.day.slice(5), reason.value)}</>;
    case "event":
      return <>{say.event[reason.when](reason.name)}</>;
    case "w2_fire":
      return <>{say.alert(reason.age_min, reason.labels.join(comma))}</>;
  }
}

/** The trend from prices alone, or with each live vote counted in. */
function Backdrop({ bias }: { bias: Bias }) {
  const { bias: say } = useNewsText();
  const [chosen, choose] = useSetting("mbView", VIEWS);
  const { trend } = bias;
  const fused = chosen === "fused" ? bias.fused : undefined;
  const direction = fused ? fused.label : trend.state;
  return (
    <div class="backdrop">
      <h3 title={say.span(bias.symbol, bias.first_day, bias.last_day, trend.days, bias.in_progress)}>
        {fused ? say.fused : say.trend}
      </h3>
      {bias.fused && (
        <Seg
          name="backdrop"
          legend={say.view}
          value={chosen}
          onChange={choose}
          options={VIEWS.map((value) => ({ value, label: say.views[value] }))}
        />
      )}
      <p class={`sum ${TONES[direction] ?? ""}`}>{say.directions[direction]}</p>
      <ul class="because">
        {fused && <Votes fused={fused} say={say} />}
        <Averages trend={trend} say={say} />
        <li title={fused ? say.fusedTip : say.advisoryTip}>{say.advisory}</li>
      </ul>
    </div>
  );
}

type Say = NewsStrings["bias"];

function Votes({ fused, say }: { fused: NonNullable<Bias["fused"]>; say: Say }) {
  const { qualifier, tally, price_state: price, event } = fused;
  return (
    <>
      {qualifier && (
        <li class={qualifier === "divergent" ? "warn" : undefined}>{say.qualifiers[qualifier]}</li>
      )}
      {(tally.active > 0 || price === "mixed") && <li>{say.tally(tally.up, tally.down)}</li>}
      <li>{say.priceOnly(say.directions[price])}</li>
      {event && <li class="warn">{say.event[event.when](event.name)}</li>}
    </>
  );
}

function Averages({ trend, say }: { trend: Bias["trend"]; say: Say }) {
  const { basis, close, ma20, ma60, days } = trend;
  if (!basis) return <li>{say.needDays(days)}</li>;
  const long = basis === "ma60";
  const away = trend.dist_pct === null ? "—" : score(trend.dist_pct);
  return (
    <>
      <li title={say.averages(whole(close), whole(ma20), long ? whole(ma60) : undefined)}>
        {say.from(basis.toUpperCase(), away)}
      </li>
      {!long && <li>{say.onlyMa20(days)}</li>}
    </>
  );
}
