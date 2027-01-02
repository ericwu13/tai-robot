import type { Bot, Fleet, RequestResult } from "../api";

export type Action = "stop" | "paper" | "auto";

/** As control.MODE_CHECKING_STALE_S: the bot died or never wrote its answer. */
const CHECKING_STALE_S = 120;
const ANSWER_SHOWN_S = 900;

/** Seconds since the bot answered; its clock may be a minute ahead. */
const age = ({ at }: RequestResult) =>
  (Date.now() - Date.parse(`${at.replace(" ", "T")}+08:00`)) / 1000;
const within = (result: RequestResult, limit: number) =>
  !!result.at && age(result) >= -60 && age(result) < limit;

export const isChecking = (result?: RequestResult | null) =>
  result?.status === "checking" && within(result, CHECKING_STALE_S);
export const isRecent = (result: RequestResult) => within(result, ANSWER_SHOWN_S);

export const canControl = (fleet: Fleet, bot: Bot) =>
  fleet.control_enabled && ["RUNNING", "LAGGING", "HUNG", "NO_HEARTBEAT"].includes(bot.state);

/** The buttons a bot gets. The server checks every request again. */
export function buttons(bot: Bot): { action: Action; disabled: boolean }[] {
  const { trading_mode: mode, pending } = bot;
  const busy =
    !!(pending?.stop || pending?.mode || pending?.request) || isChecking(pending?.result);
  const shown: { action: Action; disabled: boolean }[] = [];
  if (mode !== "paper") shown.push({ action: "paper", disabled: !bot.headless || busy });
  // Real money only through the bot's live channel, which checks the account.
  if (mode !== "auto" && bot.supports_mode_request)
    shown.push({ action: "auto", disabled: !bot.headless || busy || !!bot.position });
  shown.push({ action: "stop", disabled: !bot.headless || !!pending?.stop });
  return shown;
}

/** What was typed into the dialog, without spaces around it. */
export interface Typed {
  name: string;
  ack: string;
  limit: string;
}

/** The characters to type before a bot may trade real money, in any language. */
const REAL_ACK = "實單";

/** Whether the dialog's button may be pressed. */
export function isConfirmed(action: Action, bot: Bot, typed: Typed): boolean {
  if (action === "paper") return true;
  if (typed.name !== bot.bot_name) return false;
  return (
    action === "stop" ||
    (typed.ack === REAL_ACK && /^[0-9]+$/.test(typed.limit) && Number(typed.limit) >= 1)
  );
}

export interface ControlRequest {
  id: string;
  action: Action;
  confirm: string;
  /** The position the dialog warned about; the server refuses if it changed. */
  position_ack: string;
  loss_limit?: number;
  real_ack?: string;
}

export function requestFor(action: Action, bot: Bot, typed: Typed): ControlRequest {
  const { position } = bot;
  return {
    id: bot.id,
    action,
    confirm: action === "paper" ? "paper" : typed.name,
    position_ack: position ? `${position.side}:${position.size}` : "flat",
    ...(action === "auto" && { loss_limit: Number(typed.limit), real_ack: typed.ack }),
  };
}
