import type { WorkflowsStrings } from "../../i18n/workflows.en";

/** When a run is due, and how long that is from the server's `now`. */
export function nextDue({ due }: WorkflowsStrings, at: string | null, now: string): string {
  const minutes = Math.round((Date.parse(at ?? "") - Date.parse(now)) / 60_000);
  if (!at || Number.isNaN(minutes)) return "—";
  const clock = at.slice(11, 16);
  if (minutes <= 0) return due.soon(clock);
  if (minutes < 60) return due.minutes(clock, minutes);
  return minutes < 1440 ? due.hours(clock, Math.floor(minutes / 60)) : due.tomorrow(clock);
}
