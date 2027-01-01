import type { DetailStrings } from "../i18n/detail";
import type { ControlRequest } from "./rules";

export interface Answer {
  ok: boolean;
  message: string;
}

/** The one place that asks the server to do something to a bot. */
export async function sendControl(
  request: ControlRequest,
  lang: string,
  say: DetailStrings["toast"],
): Promise<Answer> {
  try {
    const reply = await fetch("/api/control", {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json", "X-Dashboard-Control": "1" },
      body: JSON.stringify({ ...request, lang }),
    });
    const answer = await reply.json().catch(() => ({ ok: false, message: say.unreadable }));
    return { ok: !!answer.ok, message: answer.message || (answer.ok ? say.sent : say.failed) };
  } catch {
    return { ok: false, message: say.offline };
  }
}
