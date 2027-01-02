import type { Book, Fleet } from "../api";
import type { Strings } from "../i18n";

function versionLabel(version: string | undefined, commit: string | undefined): string {
  const number = (version ?? "").trim().replace(/^v/i, "");
  if (!number) return "";
  return /^[0-9a-f]{4,40}$/i.test(commit ?? "") ? `v${number} · ${commit}` : `v${number}`;
}

/** Which versions are running: the dashboard, the portfolio, the broker API. */
export function runtimeText(text: Strings, fleet: Fleet, book: Book | null): string {
  const { runtime: say } = text;
  const { version, commit, started_at } = fleet.dashboard;
  const programs: string[] = [];
  const dashboard = versionLabel(version, commit);
  if (dashboard) programs.push(say.dashboard(dashboard));
  if (dashboard && started_at) programs.push(say.started(started_at.replace("T", " ").slice(5, 16)));
  const portfolio = book?.available ? versionLabel(book.app_version, book.git_commit) : "";
  if (portfolio) programs.push(say.portfolio(portfolio));
  // Kept apart, so the broker's number is never read as one of ours (#489).
  const api = book?.available ? (book.capital_api_version ?? "").trim().replaceAll("_", " ") : "";
  return [programs.join(" · "), api && say.api(api)].filter(Boolean).join(" ｜ ");
}

/** True only when both versions are known and are not the same build. */
export function versionsDiffer(fleet: Fleet, book: Book | null): boolean {
  const { version, commit } = fleet.dashboard;
  if (!version || !book?.available || !book.app_version) return false;
  return version !== book.app_version || !!(commit && book.git_commit && commit !== book.git_commit);
}
