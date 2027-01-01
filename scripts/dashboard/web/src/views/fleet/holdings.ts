import type { RealBook, Trip } from "../../api";
import { int } from "../../app/format";
import type { Strings } from "../../i18n";

const clock = (at: string) => (at.length >= 16 ? at.slice(11, 16) : at);

/**
 * What the account holds and which sleeve it belongs to. The wording is the
 * same in both languages: each line says everything twice (#570).
 */
export function holdings({ open_sleeves: held, net_qty, avg_entry }: RealBook): string[] {
  const side = (long: boolean) => (long ? "多 long" : "空 short");
  const net = net_qty ?? 0;
  if (!held.length && !net) return ["無 none · 帳戶 Account: 空手 flat"];
  return [
    ...(held.length ? [] : ["無 none"]),
    ...held.map((h) => {
      const what = `${h.strategy || h.sleeve}  ${side(h.side !== "SHORT")} ${h.lots}`;
      return h.stale || h.entry_price === null || !h.entry_dt
        ? what
        : `${what}  自己進場 own entry ${clock(h.entry_dt)} @${int(h.entry_price)}`;
    }),
    net
      ? `帳戶 Account: ${side(net > 0)} ${Math.abs(net)} · 券商成本 broker cost @${avg_entry ? int(avg_entry) : "—"}`
      : "帳戶 Account: 空手 flat",
  ];
}

/**
 * Why this session's bridge is not zero, when the reason is known: the account
 * and a sleeve that is still open started from different prices.
 */
export function gapNote({ book: say }: Strings, book: RealBook): string {
  const held = book.open_sleeves;
  const net = book.net_qty ?? 0;
  if (!book.bridge.session?.bridge_net || !held.length) return "";
  const names = held.map((h) => h.strategy || h.sleeve).join(" · ");
  if (!net) return say.gapFlat(names);
  const own = held.flatMap((h) => h.entry_price ?? []);
  // Newest first. Only the order that made the present net explains it: a
  // range that leaves it out must not fall back to an older one.
  const latest = book.orders[0];
  if (!book.avg_entry || !own.length || latest?.net_to !== net || !latest.time) return "";
  const grew = Math.abs(net) > Math.abs(latest.net_from ?? 0);
  return (grew ? say.gap : say.gapReduced)(
    clock(latest.time),
    int(book.avg_entry),
    names,
    own.map(int).join(" / "),
  );
}

/** Adds up the trips that have a price. */
export function sumTrips(trips: Trip[]) {
  const counted = trips.filter((t) => t.gross_pnl !== null);
  const sum = (of: (trip: Trip) => number | null) => counted.reduce((n, t) => n + (of(t) ?? 0), 0);
  const count = (rows: Trip[], is: (trip: Trip) => boolean) => rows.filter(is).length;
  return {
    gross_pnl: sum((t) => t.gross_pnl),
    net_pnl: sum((t) => t.net_pnl),
    trades: counted.length,
    wins: count(counted, (t) => t.result === "win"),
    losses: count(counted, (t) => t.result === "loss"),
    missing: count(trips, (t) => t.missing),
    estimated: count(counted, (t) => t.estimated),
  };
}
