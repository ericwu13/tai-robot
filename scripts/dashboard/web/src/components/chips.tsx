import type { Bot } from "../api";
import { isAlive, staleReason } from "../app/bots";
import { useText } from "../i18n";

export function StateChip({ state }: { state: string }) {
  const { states } = useText();
  const tone =
    state === "RUNNING" ? "ok" : state === "STOPPED" ? "off" : isAlive(state) ? "warn" : "bad";
  return (
    <span class="chip" data-tone={tone}>
      {states[state] ?? state}
    </span>
  );
}

/** session.json disagrees with the account book (#432). */
export function StaleChip({ bot }: { bot: Bot }) {
  const text = useText();
  const { sleeve } = bot;
  if (!bot.session_stale || !sleeve) return null;
  const { added_trades: added, added_session: placed, book_updated_at: at } = sleeve;
  return (
    <span
      class="chip"
      data-tone="warn"
      title={
        text.stale.tip(staleReason(text, bot), at || "—") +
        (added && !placed ? text.stale.missing(added) : "")
      }
    >
      {text.stale.label}
    </span>
  );
}

export function LossChip({ loss }: Pick<Bot, "loss">) {
  if (!loss?.paused) return null;
  return (
    <span class="chip" data-tone="bad" title={loss.title}>
      {loss.badge}
    </span>
  );
}

export function RegimeName({ regime }: { regime: string }) {
  const { names, unknown } = useText().regime;
  const tone = { "trending-up": "up", "trending-down": "down", transitional: "warn" }[regime];
  return <span class={tone}>{names[regime] ?? (regime || unknown)}</span>;
}
