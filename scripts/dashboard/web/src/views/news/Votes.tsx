import { keyName, shortTime, signed } from "../../app/format";
import { useText } from "../../i18n";
import { useNewsText } from "../../i18n/news";
import type { NewsTotal, Pulse, Vote } from "./api";
import { Gauge } from "./Gauge";
import { score, toneOf } from "./rules";

/** What the next classification will be told, and by whom. */
export function Votes({ pulse, now }: { pulse: Pulse; now: string }) {
  const text = useText();
  const { votes: say } = useNewsText();
  return (
    <>
      <h2 title={pulse.tonight && say.tip(keyName(text, pulse.tonight))}>{say.title}</h2>
      <table class="tonight">
        <thead>
          <tr>
            <th>{say.source}</th>
            <th>{say.basis}</th>
            <th>{say.vote}</th>
            <th>{say.checked}</th>
          </tr>
        </thead>
        <tbody>
          {pulse.votes.map((vote) => (
            <Row key={vote.source} vote={vote} pulse={pulse} now={now} />
          ))}
          {pulse.votes.length === 0 && (
            <tr>
              <td class="empty wide" colSpan={4}>
                {say.noPaths}
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </>
  );
}

const SIDE = { "trending-up": "up", "trending-down": "down" } as const;

/** What a source saw, how it votes, and whatever makes that vote worth less. */
function Row({ vote: v, pulse, now }: { vote: Vote; pulse: Pulse; now: string }) {
  const { votes: say, sides, sources } = useNewsText();
  const side = v.vote && SIDE[v.vote];
  const context = pulse.bias.available && pulse.bias.context.votes.find((c) => c.source === v.source);
  const at = v.last_check;
  return (
    <tr>
      <th scope="row">{sources[v.source] ?? v.source}</th>
      <td class="wide">
        <Basis source={v.source} pulse={pulse} />
        <p class="but">
          <Notes vote={v} pulse={pulse} />
          {!v.will_count && <span class="warn">{v.why_not || say.willExpire}</span>}
          {!v.known && <span class="warn">{say.noState}</span>}
          {side && context && <span>{say.versus(context.agrees)}</span>}
        </p>
      </td>
      {/* A vote the classification will drop is not painted as a live one. */}
      <td class={`vote ${side && v.will_count ? side : "soft"}`}>
        {side ? sides[side] : v.vote_expired ? say.expired : say.none}
      </td>
      <td class={v.stale || v.failing ? "warn" : "soft"} title={at}>
        {at ? (at.slice(0, 10) === now.slice(0, 10) ? at.slice(11, 16) : shortTime(at)) : "—"}
      </td>
    </tr>
  );
}

/** What a source goes by: one figure against what it needs. */
function Basis({ source, pulse }: { source: string; pulse: Pulse }) {
  const { votes: say, lots } = useNewsText();
  const { w2, w3, w4, threshold } = pulse;
  if (source === "W2") {
    const quorum = w2.known && w2.quorum;
    return quorum ? <p>{say.quorum(quorum.up.length, quorum.down.length, quorum.min_symbols)}</p> : null;
  }
  if (source === "W3") {
    if (!w3.known) return <p class="warn">{say.noScorer}</p>;
    const { session_net: net, session_peak: peak } = w3;
    return (
      <p>
        <b class={toneOf(net)}>{score(net)}</b> {say.threshold(threshold)}{" "}
        <Gauge
          value={net}
          span={Math.max(threshold * 2, Math.abs(net) * 1.15, Math.abs(peak) * 1.15)}
          ticks={[{ at: -threshold }, { at: threshold }]}
          title={say.threshold(threshold)}
        />
      </p>
    );
  }
  const day = w4.days?.[0];
  if (!day)
    return <p class="soft">{!w4.configured ? say.w4NotSet : w4.known ? say.w4NoDays : say.w4NoFile}</p>;
  const { delta_oi: delta } = day;
  return (
    <p>
      {say.foreign} <b class={toneOf(delta ?? 0)}>{delta === null ? "—" : lots(signed(delta))}</b>
    </p>
  );
}

/** What else there is to know about it, in short phrases. */
function Notes({ vote, pulse }: { vote: Vote; pulse: Pulse }) {
  const { votes: say, comma } = useNewsText();
  const { w2, w3, w4 } = pulse;
  if (vote.source === "W2") {
    const { idle, last_fired: fired } = w2;
    return (
      <>
        {idle && <span>{say.idle}</span>}
        {fired && <span>{say.fired(shortTime(fired.at), fired.labels.join(comma))}</span>}
      </>
    );
  }
  if (vote.source === "W3")
    return (
      <>
        {w3.known && <Progress w3={w3} />}
        {pulse.vote_hold && <span class="warn">{say.hold}</span>}
        {vote.degraded && <span class="warn">{say.degraded(vote.feeds_failed || 1)}</span>}
      </>
    );
  const day = w4.days?.[0];
  if (!day) return null;
  return (
    <>
      <span>{day.reason_zh}</span>
      {!day.final && <span class="warn">{say.retry}</span>}
    </>
  );
}

function Progress({ w3 }: { w3: NewsTotal }) {
  const { votes: say } = useNewsText();
  const rounds = w3.recent_runs.length;
  return (
    <>
      {!w3.current ? (
        <span>{say.notScored}</span>
      ) : (
        !w3.direction && <span>{say.short(Math.max(0, w3.to_threshold).toFixed(2))}</span>
      )}
      {w3.eroding && <span class="warn">{say.fading(score(w3.session_peak))}</span>}
      {rounds > 0 && <span>{say.momentum(rounds, score(w3.momentum))}</span>}
      {w3.partial.length > 0 && <span>{say.partial(w3.partial.length)}</span>}
    </>
  );
}

/** What is coming that bots may hold back for. */
export function Events({ events }: { events: Pulse["events"] }) {
  const { slots } = useText().session;
  const { events: say } = useNewsText();
  return (
    <div class="events">
      <h3>{say.title}</h3>
      {events.items.length > 0 ? (
        <ul>
          {events.items.map((event) => (
            <li key={event.date + event.name}>
              <span class="soft">
                {event.date.slice(5)} {event.sessions.map((slot) => slots[slot] ?? slot).join("/")}
              </span>{" "}
              {event.name}{" "}
              <small class={event.severity === "high" ? "warn" : undefined}>
                {say.impact(say.severities[event.severity] ?? event.severity)}
              </small>
            </li>
          ))}
        </ul>
      ) : (
        <p class="soft">{!events.configured ? say.notSet : events.error || say.none}</p>
      )}
    </div>
  );
}
