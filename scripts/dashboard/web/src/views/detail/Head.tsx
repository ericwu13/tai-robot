import type { Bot, Fleet } from "../../api";
import { isReal } from "../../app/bots";
import { ago } from "../../app/format";
import { LossChip, StaleChip, StateChip } from "../../components/chips";
import { Controls } from "../../control/Controls";
import { isChecking, isRecent } from "../../control/rules";
import type { Answer } from "../../control/send";
import { useText } from "../../i18n";
import { useDetailText } from "../../i18n/detail";

interface Props {
  bot: Bot;
  fleet: Fleet | null;
  onAnswer: (answer: Answer) => void;
}

/** Who this is, how it is doing, and what it has been asked to do. */
export function Head({ bot, fleet, onAnswer }: Props) {
  const text = useText();
  const say = useDetailText();
  const beat = bot.heartbeat_age_s === null ? "—" : ago(text, bot.heartbeat_age_s);
  return (
    <div class="detail-head">
      <div>
        <div class="who">
          <h2>{bot.bot_name}</h2>
          <span class="soft">{bot.symbol}</span>
          <span title={beat}>
            <StateChip state={bot.state} />
          </span>
          {bot.state !== "RUNNING" && <small>{beat}</small>}
          <span class="chip" data-tone={isReal(bot.trading_mode) ? "real" : undefined}>
            {text.modes[bot.trading_mode] ?? (bot.trading_mode || "—")}
          </span>
          <StaleChip bot={bot} />
          <LossChip loss={bot.loss} />
          <Pending bot={bot} />
        </div>
        <p class="notes">
          <span>
            {bot.strategy}
            {bot.interval_s > 0 && `, ${say.timeframe(bot.interval_s / 60)}`}
          </span>
          {bot.loss?.text && <span>{bot.loss.text}</span>}
          {bot.inflight_call && <span>{text.bots.waiting(bot.inflight_call)}</span>}
        </p>
      </div>
      {fleet && <Controls bot={bot} fleet={fleet} onAnswer={onAnswer} />}
    </div>
  );
}

/** What was asked of the bot, until it has done it, and how it answered. */
function Pending({ bot }: { bot: Bot }) {
  const text = useText();
  const { request: say } = useDetailText();
  const { stop, mode, request, result } = bot.pending ?? {};
  const name = (to: string) => text.modes[to] ?? to;
  return (
    <>
      {stop ? (
        <span class="warn">{text.bots.stopping}</span>
      ) : (
        mode && <span class="warn">{text.bots.queued(name(mode))}</span>
      )}
      {request ? (
        <span class="warn">{say.sent(name(request))}</span>
      ) : (
        result &&
        isRecent(result) &&
        (result.status === "checking" ? (
          <span class="warn">
            {(isChecking(result) ? say.checking : say.noReply)(name(result.mode))}
          </span>
        ) : result.status === "accepted" ? (
          // A later downgrade, such as a fill timeout, puts the bot back in paper.
          bot.trading_mode === result.mode && (
            <span class="chip" data-tone="ok">
              {say.switched(name(result.mode))}
            </span>
          )
        ) : (
          <span class="bad">{say.refused(name(result.mode), result.reason)}</span>
        ))
      )}
    </>
  );
}
