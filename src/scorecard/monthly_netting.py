"""Monthly netting report (每月抵銷報告), part 1: live-record sections.

Record-only. Reads coordinator logs and sleeve sessions; writes only
``scorecards/monthly/`` and ``scorecards/config_snapshots/``. Measure only.

JSON schema (stable for part 2 / #573)::

    schema_version, month, as_of, measure_only,
    headline {A, S, A_minus_S, buckets{a,b,c,d,e,f}},
    saved_sides {count, fee_tax, slippage_est, slippage_label, events[]},
    conflicts {episodes, bars, entries_per_sleeve, net_per_sleeve},
    bridge {days[], month_timing_gap, month_residual, last_flat, points[]},
    unattributed {count, sides[], causes[]},
    data_quality[], config {snapshots[], approximated_days[]}

S, A−S and buckets b–e stay ``pending replay (part 2)``.
Month = TAIFEX trading days via ``book.taifex_trading_date``.
Times come from records, never the wall clock.
"""
from __future__ import annotations

import os
import statistics
import threading
from datetime import datetime, timedelta

from src.portfolio.config_loader import load_portfolio_config
from src.scorecard import book
from src.scorecard.generate import resolve_runtime_paths, scorecards_dir
from src.scorecard.reconcile import _unattributed_sides
from src.utils import fileio
from version import APP_VERSION

SCHEMA_VERSION = 1
PENDING = "pending replay (part 2)"
TZ = book.TZ_TPE
_SECRET = ("login", "account", "token", "webhook", "channel", "hostname",
           "password", "secret", "user_id", "discord")


def _secret_key(name: str) -> bool:
    low = name.lower()
    return low == "ip" or low.endswith("_ip") or any(m in low for m in _SECRET)


def _when(text):
    return book._parse_when(text)


def _month(day: str) -> str:
    return str(day or "")[:7]


def side_fee_tax(point_value: int, price: float) -> float:
    return book.trade_cost(point_value, price, price, 1,
                           charge_entry=True, charge_exit=False)


def snapshot_dir(log_dir: str) -> str:
    return os.path.join(scorecards_dir(log_dir), "config_snapshots")


def monthly_paths(log_dir: str, month: str) -> tuple[str, str]:
    folder = os.path.join(scorecards_dir(log_dir), "monthly")
    return os.path.join(folder, f"{month}.json"), os.path.join(folder, f"{month}.md")


def snapshot_path(log_dir: str, trading_day: str) -> str:
    return os.path.join(snapshot_dir(log_dir), f"{trading_day}.json")


def record_clock(log_dir: str, state_dir: str) -> datetime | None:
    latest = None

    def take(stamp):
        nonlocal latest
        if stamp is not None and (latest is None or stamp > latest):
            latest = stamp

    for rec in book.read_orders(os.path.join(state_dir, book.ORDERS_NAME)):
        take(_when(rec.get("fill_time") or rec.get("ts")))
    _st, _p, state = book.find_state(log_dir)
    if state is None:
        return latest
    for sleeve_dir, _sid, _n in book._sleeve_dirs(log_dir, state):
        sess = book.read_session(sleeve_dir, fresh=True)
        broker = sess.get("broker") if isinstance(sess.get("broker"), dict) else {}
        take(_when(broker.get("_entry_dt")))
        for trade in broker.get("trades") or []:
            if isinstance(trade, dict):
                take(_when(trade.get("real_exit_dt") or trade.get("exit_dt")))
                take(_when(trade.get("real_entry_dt") or trade.get("entry_dt")))
        try:
            names = os.listdir(sleeve_dir)
        except OSError:
            names = []
        for name in names:
            if not book._BARS_RE.match(name):
                continue
            try:
                with fileio.open_shared_text(os.path.join(sleeve_dir, name)) as fh:
                    last = ""
                    for line in fh:
                        if line.strip():
                            last = line
            except OSError:
                continue
            take(_when(last.split(",", 1)[0] if last else ""))
    return latest


def trading_date_from_records(log_dir: str, state_dir: str) -> str:
    clock = record_clock(log_dir, state_dir)
    return book.taifex_trading_date(clock) if clock is not None else ""


def _clean_params(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, value in raw.items():
        if _secret_key(str(key)):
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            out[str(key)] = value
        elif isinstance(value, dict):
            out[str(key)] = _clean_params(value)
    return out


def build_config_snapshot(config_path: str) -> dict:
    risk, specs, _r, _o = load_portfolio_config(config_path)
    return {
        "schema_version": SCHEMA_VERSION,
        "sleeves": [{
            "sleeve_id": s.sleeve_id, "strategy": s.strategy_name,
            "mode": s.execution_mode, "params": _clean_params(s.strategy_kwargs),
        } for s in specs],
        "caps": {
            "max_net": risk.max_net_lots,
            "max_gross": risk.max_gross_lots,
            # Same default as load_portfolio_config (config_loader.py:51).
            "max_same_strategy_lots": risk.max_same_strategy_lots,
        },
        "app_version": APP_VERSION,
    }


def write_config_snapshot(config_path: str, log_dir: str, trading_day: str) -> str | None:
    if not trading_day:
        return None
    path = snapshot_path(log_dir, trading_day)
    if os.path.isfile(path):
        return path
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fileio.atomic_write_json(path, build_config_snapshot(config_path))
    return path


def _signed(side, lots) -> int:
    n = abs(int(lots or 0)) or 1
    return n if str(side).upper() == "LONG" else -n


def _real_ids(state: dict) -> set[str]:
    return {str(r.get("sleeve_id") or "").strip()
            for r in (state.get("sleeves") or [])
            if isinstance(r, dict) and str(r.get("execution_mode") or "") == "real"
            and str(r.get("sleeve_id") or "").strip()}


def _sessions(log_dir: str, state: dict) -> dict[str, dict]:
    return {sid: book.read_session(path, fresh=True)
            for path, sid, _n in book._sleeve_dirs(log_dir, state)}


def _sleeve_events(sessions: dict, real_ids: set[str]) -> list[dict]:
    events = []
    for sid, sess in sessions.items():
        if sid not in real_ids:
            continue
        broker = sess.get("broker") if isinstance(sess.get("broker"), dict) else {}
        for trade in broker.get("trades") or []:
            if not isinstance(trade, dict) or not book.is_real_order(trade):
                continue
            lots, side = book._sleeve_lots(trade), str(trade.get("side") or "").upper()
            for kind, seq_k, ho_k, px_k, dt_k, rdt_k in (
                ("entry", "entry_order_seq", "entry_handoff", "entry_handoff_price",
                 "entry_dt", "real_entry_dt"),
                ("exit", "exit_order_seq", "exit_handoff", "exit_handoff_price",
                 "exit_dt", "real_exit_dt"),
            ):
                stamp = _when(trade.get(rdt_k) or trade.get(dt_k))
                if stamp is None:
                    continue
                events.append({
                    "t": stamp, "sid": sid, "kind": kind, "side": side, "lots": lots,
                    "seq": str(trade.get(seq_k) or "").strip(),
                    "handoff": str(trade.get(ho_k) or "") == "handoff",
                    "price": trade.get(px_k) or trade.get(
                        "real_entry_price" if kind == "entry" else "real_exit_price")
                    or trade.get("entry_price" if kind == "entry" else "exit_price"),
                })
        size = book._book_int(broker.get("position_size")) or 0
        entry = _when(broker.get("_entry_dt") or broker.get("real_entry_dt"))
        if size > 0 and entry is not None:
            events.append({
                "t": entry, "sid": sid, "kind": "entry",
                "side": str(broker.get("position_side") or "").upper(),
                "lots": size, "seq": str(broker.get("entry_order_seq") or "").strip(),
                "handoff": str(broker.get("entry_handoff") or "") == "handoff",
                "price": broker.get("real_entry_price") or broker.get("entry_price"),
            })
    events.sort(key=lambda e: (e["t"], e["sid"], e["kind"]))
    return events


def _pos_at(events, sid, when) -> int:
    pos = 0
    for ev in events:
        if ev["sid"] != sid or ev["t"] > when:
            continue
        signed = _signed(ev["side"], ev["lots"])
        pos += signed if ev["kind"] == "entry" else -signed
    return pos


def saved_side_events(orders, sleeve_events, point_value, month, as_of=None):
    by_seq: dict[str, list] = {}
    for ev in sleeve_events:
        if ev.get("seq"):
            by_seq.setdefault(ev["seq"], []).append(ev)
    rows, used = [], set()
    for order in orders:
        stamp = _when(order.get("time"))
        if stamp is None or _month(book.taifex_trading_date(stamp)) != month:
            continue
        if as_of is not None and stamp > as_of:
            continue
        seq = str(order.get("seq") or "")
        sleeve_n = sum(int(e["lots"] or 1) for e in by_seq.get(seq, []))
        filled = int(order.get("filled") or order.get("qty") or 0)
        saved, price = sleeve_n - filled, order.get("price") or 0
        rows.append({
            "time": order.get("time"), "kind": "order", "seq": seq,
            "reason": order.get("reason") or "", "sleeve_sides": sleeve_n,
            "broker_sides": filled, "saved": saved, "price": price,
            "fee_tax": round(max(saved, 0) * side_fee_tax(point_value, price), 2) if price else 0,
        })
    handoffs = [e for e in sleeve_events if e.get("handoff") and not e.get("seq")]
    for ev in handoffs:
        key = (ev["t"], ev["sid"], ev["kind"])
        if key in used or _month(book.taifex_trading_date(ev["t"])) != month:
            continue
        if as_of is not None and ev["t"] > as_of:
            continue
        partner = next((o for o in handoffs if o is not ev and o["t"] == ev["t"]
                        and o["sid"] != ev["sid"]
                        and {ev["kind"], o["kind"]} == {"entry", "exit"}
                        and (o["t"], o["sid"], o["kind"]) not in used), None)
        if partner is None:
            continue
        used.add(key)
        used.add((partner["t"], partner["sid"], partner["kind"]))
        saved, price = 2 * int(ev["lots"] or 1), ev.get("price") or partner.get("price") or 0
        rows.append({
            "time": ev["t"].strftime("%Y-%m-%d %H:%M:%S"), "kind": "handoff",
            "seq": "", "reason": "same-side handoff, no order",
            "sleeve_sides": saved, "broker_sides": 0, "saved": saved, "price": price,
            "fee_tax": round(saved * side_fee_tax(point_value, float(price or 0)), 2) if price else 0,
        })
    rows.sort(key=lambda r: r.get("time") or "")
    return rows


def month_slippage(records, month):
    samples = []
    for rec in records:
        if rec.get("event"):
            continue
        stamp = _when(rec.get("fill_time") or rec.get("ts"))
        if stamp is None or _month(book.taifex_trading_date(stamp)) != month:
            continue
        try:
            fill_n, hint_n = float(rec.get("fill_price")), float(rec.get("price_hint"))
        except (TypeError, ValueError):
            continue
        if fill_n <= 0 or hint_n <= 0:
            continue
        side = str(rec.get("buy_sell") or "").upper()
        samples.append((fill_n - hint_n) if side == "BUY" else (hint_n - fill_n))
    return float(statistics.median(samples)) if samples else None


def _floor_minute(stamp: datetime) -> datetime:
    return stamp.replace(second=0, microsecond=0)


def _month_open(month: str) -> datetime:
    """Night-session open of the first TAIFEX trading day in ``month``."""
    from src.regime.switch_logic import _is_closed_day
    year, mon = int(month[:4]), int(month[5:7])
    day = datetime(year, mon, 1).date()
    for _ in range(20):
        if day.month != mon:
            break
        if not _is_closed_day(day):
            noon = datetime(day.year, day.month, day.day, 10, 0, tzinfo=TZ)
            return book.trading_day_start(noon)
        day = day + timedelta(days=1)
    return datetime(year, mon, 1, 0, 0, tzinfo=TZ)


def _next_month(month: str) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    if mon == 12:
        return f"{year + 1}-01"
    return f"{year}-{mon + 1:02d}"


def _apply_event(pos: dict, ev: dict) -> None:
    signed = _signed(ev["side"], ev["lots"])
    pos[ev["sid"]] = pos.get(ev["sid"], 0) + (signed if ev["kind"] == "entry" else -signed)


def _in_conflict(pos: dict, sids: list[str]) -> bool:
    vals = [pos[sid] for sid in sids]
    return any(v > 0 for v in vals) and any(v < 0 for v in vals)


def conflict_report(sleeve_events, real_ids, as_of, month, sleeve_trips):
    """Opposite-direction conflicts inside ``month``, from one event sweep.

    The walk starts at the month's first session. Positions already open
    then are carried in from earlier events. Between events the sleeve
    positions stay put, so conflict bars are the minutes in that span
    rather than a rescan of every event on every minute.
    """
    empty = {"episodes": 0, "bars": 0, "entries_per_sleeve": {}, "net_per_sleeve": {}}
    events = [e for e in sleeve_events if e["sid"] in real_ids]
    if not events:
        return empty
    events.sort(key=lambda e: (e["t"], e["sid"], e["kind"]))
    sids = sorted(real_ids)
    start = _floor_minute(_month_open(month))
    end = _floor_minute(as_of)
    month_end = _floor_minute(_month_open(_next_month(month))) - timedelta(minutes=1)
    if month_end < end:
        end = month_end
    if start > end:
        return empty

    pos = {sid: 0 for sid in sids}
    idx = 0
    # Position at the minute before ``start``, same rule as ``_pos_at``:
    # an event counts once its timestamp is <= that minute.
    before = start - timedelta(minutes=1)
    while idx < len(events) and events[idx]["t"] <= before:
        _apply_event(pos, events[idx])
        idx += 1
    prev = dict(pos)

    episodes = bars = 0
    run = False
    entries = {sid: 0 for sid in sids}
    nets = {sid: 0.0 for sid in sids}
    minute = start
    while minute <= end:
        while idx < len(events) and events[idx]["t"] <= minute:
            _apply_event(pos, events[idx])
            idx += 1
        flag = _in_conflict(pos, sids)
        # Next minute whose position can change: the first minute that
        # includes the next event (an event at HH:MM:SS counts from the
        # following minute when SS != 0, matching ``ev.t <= minute``).
        if idx < len(events):
            nxt = _floor_minute(events[idx]["t"])
            if events[idx]["t"] != nxt:
                nxt = nxt + timedelta(minutes=1)
        else:
            nxt = end + timedelta(minutes=1)
        span_end = end if nxt > end else nxt - timedelta(minutes=1)
        if span_end < minute:
            span_end = minute
        span = int((span_end - minute).total_seconds() // 60) + 1
        if flag:
            bars += span
            if not run:
                episodes += 1
            run = True
        else:
            run = False
        if _month(book.taifex_trading_date(minute)) == month:
            for sid in sids:
                now_pos, was = pos[sid], prev.get(sid, 0)
                others = [pos[o] for o in sids if o != sid]
                if was == 0 and now_pos != 0 and (
                        (now_pos > 0 and any(v < 0 for v in others))
                        or (now_pos < 0 and any(v > 0 for v in others))):
                    entries[sid] += 1
                    key = minute.strftime("%Y-%m-%d %H:%M")
                    for trip in sleeve_trips:
                        if str(trip.get("entry_time") or "")[:16] == key and trip.get("net_pnl") is not None:
                            nets[sid] += float(trip["net_pnl"])
        prev = dict(pos)
        minute = span_end + timedelta(minutes=1)
    return {"episodes": episodes, "bars": bars,
            "entries_per_sleeve": {k: v for k, v in entries.items() if v},
            "net_per_sleeve": {k: round(v, 2) for k, v in nets.items() if entries.get(k)}}


def _account_net_at(orders, when, parsed=None) -> int:
    net, started = 0, False
    for i, order in enumerate(orders):
        stamp = parsed[i] if parsed is not None else _when(order.get("time"))
        if stamp is None or stamp > when:
            continue
        if not started and isinstance(order.get("net_from"), int):
            net, started = order["net_from"], True
        if isinstance(order.get("net_to"), int):
            net = order["net_to"]
    return net


def flat_points(orders, sleeve_events, real_ids, sessions, as_of, clock):
    """All-flat moments from order ``target_net_qty`` and sleeve entry/exit times.

    ``session.json`` ``broker.position_size`` is consulted only when ``as_of``
    is the current record clock.
    """
    parsed = [_when(order.get("time")) for order in orders]
    stamps = {as_of}
    for stamp in parsed:
        if stamp is not None and stamp <= as_of:
            stamps.add(stamp)
    for ev in sleeve_events:
        if ev["t"] <= as_of:
            stamps.add(ev["t"])
    events = sorted(
        (ev for ev in sleeve_events if ev["sid"] in real_ids),
        key=lambda e: e["t"])
    pos = {sid: 0 for sid in real_ids}
    idx = 0
    points = []
    as_now = clock is not None and as_of >= clock
    for stamp in sorted(stamps):
        while idx < len(events) and events[idx]["t"] <= stamp:
            _apply_event(pos, events[idx])
            idx += 1
        if _account_net_at(orders, stamp, parsed) != 0:
            continue
        flat = True
        for sid in real_ids:
            held = pos.get(sid, 0)
            if held == 0 and as_now and stamp == as_of:
                broker = (sessions.get(sid) or {}).get("broker") or {}
                size = book._book_int(broker.get("position_size")) or 0
                if size:
                    held = _signed(broker.get("position_side"), size)
            if held != 0:
                flat = False
                break
        if flat:
            points.append(stamp)
    return points


def _trips_as_of(trips, when):
    return [r for r in trips if (_when(r.get("exit_time")) or when) <= when
            and _when(r.get("exit_time")) is not None]


def bridge_as_of(account_trips, sleeve_trips, when):
    return book._bridge_bucket(_trips_as_of(account_trips, when),
                               _trips_as_of(sleeve_trips, when))


def _in_month(row, month) -> bool:
    day = str(row.get("trading_day") or "")
    if day:
        return _month(day) == month
    stamp = _when(row.get("exit_time"))
    return stamp is not None and _month(book.taifex_trading_date(stamp)) == month


def build_report(runtime: dict, month: str, *, as_of: datetime | None = None) -> dict:
    log_dir, state_dir = runtime["log_dir"], runtime["state_dir"]
    clock = record_clock(log_dir, state_dir)
    if as_of is None:
        if clock is None:
            raise ValueError("no record clock")
        as_of = clock
    as_of = book._as_tpe(as_of)
    status, state_path, state = book.find_state(log_dir)
    if state is None:
        raise ValueError(f"portfolio state {status}")
    raw = book.read_orders(os.path.join(os.path.dirname(state_path), book.ORDERS_NAME))
    grouped = book.group_orders(raw)
    legs = book.leg_index(log_dir, state)
    pv = int(runtime.get("point_value") or 10)
    cost = book.cost_per_rt_twd(log_dir)
    names = {sid: name for _p, sid, name in book._sleeve_dirs(log_dir, state)}
    built = book.build_trips(log_dir, grouped, legs, symbol=runtime["symbol"],
                             now=as_of, sleeve_strategies=names)
    settled = [book.settle_order_price(
        o, legs.get(o.get("seq") or "", []) if o.get("seq") else []) for o in grouped]
    coord, _open = book.pair_coordinator_trips(
        settled, point_value=pv, cost_rt=cost, legs=legs, sleeve_strategies=names)
    month_coord = [r for r in coord if _in_month(r, month)
                   and _when(r.get("exit_time")) and _when(r["exit_time"]) <= as_of]
    sessions, real_ids = _sessions(log_dir, state), _real_ids(state)
    sleeve_ev = _sleeve_events(sessions, real_ids)
    saved_rows = saved_side_events(grouped, sleeve_ev, pv, month, as_of=as_of)
    saved_n = sum(max(int(r["saved"]), 0) for r in saved_rows)
    fee_tax = round(sum(float(r.get("fee_tax") or 0) for r in saved_rows), 2)
    slip = month_slippage(raw, month)
    flats = flat_points(grouped, sleeve_ev, real_ids, sessions, as_of, clock)
    residual_at = flats[-1] if flats else None
    residual = (bridge_as_of(built["trips"], built["sleeve_trips"], residual_at)["bridge_net"]
                if residual_at is not None else 0.0)
    now_bridge = bridge_as_of(built["trips"], built["sleeve_trips"], as_of)
    timing = round(now_bridge["bridge_net"] - residual, 2)

    days, quality, unattr = [], [], []
    day_keys = sorted({str(r.get("trading_day") or "")
                       for r in list(built["trips"]) + list(built["sleeve_trips"])
                       if _month(str(r.get("trading_day") or "")) == month})
    for day in day_keys:
        if not day:
            continue
        bucket = book._bridge_bucket(
            [r for r in built["trips"] if r.get("trading_day") == day
             and _when(r.get("exit_time")) and _when(r["exit_time"]) <= as_of],
            [r for r in built["sleeve_trips"] if r.get("trading_day") == day
             and _when(r.get("exit_time")) and _when(r["exit_time"]) <= as_of])
        bucket["trading_day"] = day
        days.append(bucket)
        sides = _unattributed_sides(log_dir, state, day)
        rows = [r for r in built["sleeve_trips"]
                if r.get("trading_day") == day and r.get("unattributed")]
        for side in sides:
            if side.get("handoff") and not rows:
                continue
            unattr.append({**side, "trading_day": day,
                           "cause": "#555 handoff" if side.get("handoff") else "unmatched fill",
                           "bridge": bucket["bridge_net"]})
        for row in rows:
            unattr.append({"sleeve": row.get("strategy"), "action": "row",
                           "trading_day": day, "cause": "unattributed row",
                           "bridge": bucket["bridge_net"]})
        if rows or any(s.get("trading_day") == day for s in unattr):
            quality.append({"day": day, "check": "unattributed", "bridge": bucket["bridge_net"]})
        close = datetime.strptime(day + " 13:45", "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        if as_of >= close and bucket["bridge_net"] != 0:
            quality.append({"day": day, "check": "bridge_not_zero_at_day_end",
                            "bridge": bucket["bridge_net"]})

    folder = snapshot_dir(log_dir)
    snaps = sorted(n[:-5] for n in os.listdir(folder) if n.endswith(".json")) if os.path.isdir(folder) else []
    points = []
    for stamp in (datetime(as_of.year, as_of.month, as_of.day, 18, 30, tzinfo=TZ), as_of):
        if stamp > as_of:
            continue
        b = bridge_as_of(built["trips"], built["sleeve_trips"], stamp)
        last = next((fp for fp in reversed(flats) if fp <= stamp), None)
        res = (bridge_as_of(built["trips"], built["sleeve_trips"], last)["bridge_net"]
               if last is not None else 0.0)
        points.append({"at": stamp.strftime("%Y-%m-%d %H:%M"), "bridge": b["bridge_net"],
                       "residual": res, "timing_gap": round(b["bridge_net"] - res, 2)})

    return {
        "schema_version": SCHEMA_VERSION, "month": month,
        "as_of": as_of.strftime("%Y-%m-%d %H:%M:%S"), "measure_only": True,
        "headline": {"A": book._counted_net(month_coord), "S": PENDING,
                     "A_minus_S": PENDING,
                     "buckets": {"a": timing, "b": PENDING, "c": PENDING,
                                 "d": PENDING, "e": PENDING, "f": 0}},
        "saved_sides": {"count": saved_n, "fee_tax": fee_tax, "slippage_est": slip,
                        "slippage_ntd": None if slip is None else round(slip * pv * saved_n, 2),
                        "slippage_label": "estimated", "events": saved_rows},
        "conflicts": conflict_report(sleeve_ev, real_ids, as_of, month, built["sleeve_trips"]),
        "bridge": {"days": days, "month_timing_gap": timing, "month_residual": residual,
                   "as_of_bridge": now_bridge["bridge_net"],
                   "last_flat": residual_at.strftime("%Y-%m-%d %H:%M:%S") if residual_at else "",
                   "points": points},
        "unattributed": {"count": len(unattr), "sides": unattr,
                         "causes": sorted({s.get("cause") for s in unattr})},
        "data_quality": quality,
        "config": {"snapshots": snaps,
                   "approximated_days": [d for d in day_keys if d and d not in snaps]},
    }


def render_markdown(doc: dict) -> str:
    h, s, c, b, u = doc["headline"], doc["saved_sides"], doc["conflicts"], doc["bridge"], doc["unattributed"]
    a = h["A"]
    a_txt = f"{a:+,}" if isinstance(a, (int, float)) else str(a)
    lines = [
        f"每月抵銷報告 Monthly netting report {doc['month']}",
        f"實際帳戶淨額 Actual account net A        {a_txt}",
        f"各自獨立合計 Standalone sum S            {h['S']}",
        f"內部交叉/轉倉 Saved sides {s['count']} · fee+tax {s['fee_tax']} · slippage est. {s['slippage_est']}",
        f"衝突 Conflict episodes {c['episodes']} · conflicting entries per sleeve {c['entries_per_sleeve']} · net per sleeve {c['net_per_sleeve']}",
        f"橋接 Bridge: per-day table · month timing gap {b['month_timing_gap']} / residual {b['month_residual']}",
        f"未歸屬 Unattributed rows {u['count']} ({', '.join(u['causes']) or 'none'})",
        "Measure only. No strategy recommendation.",
    ]
    for day in b["days"]:
        lines.append(f"  {day['trading_day']} account {day['account_net']} "
                     f"strategy {day['strategy_net']} bridge {day['bridge_net']}")
    return "\n".join(lines) + "\n"


def write_report(runtime: dict, doc: dict) -> tuple[str, str]:
    json_path, md_path = monthly_paths(runtime["log_dir"], doc["month"])
    os.makedirs(os.path.dirname(json_path), exist_ok=True)
    fileio.atomic_write_json(json_path, doc)
    fileio.atomic_write_text(md_path, render_markdown(doc))
    return json_path, md_path


def posted_marker(log_dir: str, month: str) -> str:
    return os.path.join(os.path.dirname(monthly_paths(log_dir, month)[0]), f"{month}.posted")


def _previous_trading_day(day: str) -> str:
    from src.regime.switch_logic import _is_closed_day
    try:
        cursor = datetime.strptime(day, "%Y-%m-%d").date()
    except ValueError:
        return ""
    for _ in range(15):
        cursor = cursor - timedelta(days=1)
        if not _is_closed_day(cursor):
            return cursor.isoformat()
    return ""


def maybe_write_daily_snapshot(runtime: dict, *, now: datetime, log=None) -> str | None:
    """Write the config snapshot for ``now``'s TAIFEX date. Never raises.

    Existence is checked before any config read. This path does not open
    session.json, net_orders, or bars.
    """
    emit = log or (lambda msg: None)
    try:
        config = str(runtime.get("config_path") or "")
        if not config or now is None:
            return None
        day = book.taifex_trading_date(book._as_tpe(now))
        path = snapshot_path(runtime["log_dir"], day)
        if os.path.isfile(path):
            return path
        return write_config_snapshot(config, runtime["log_dir"], day)
    except Exception as exc:
        try:
            emit(f"[SCORECARD] snapshot failed: [{type(exc).__name__}] {exc}")
        except Exception:
            pass
        return None


def _attempt_latch(log_dir: str, month: str, day: str) -> str:
    folder = os.path.dirname(monthly_paths(log_dir, month)[0])
    return os.path.join(folder, f"{month}.attempt-{day}")


def maybe_post_finished_month(runtime: dict, *, now: datetime, log=None) -> bool:
    """Post the previous month on the first TAIFEX trading day of a new month.

    The rollover gate uses ``now`` only. Record files are read only after
    the gate, the posted marker, and the day's attempt latch all pass.
    Never raises.
    """
    emit = log or (lambda msg: None)
    try:
        if now is None:
            return False
        day = book.taifex_trading_date(book._as_tpe(now))
        prev = _previous_trading_day(day)
        if not prev or prev[:7] == day[:7]:
            return False
        log_dir = runtime["log_dir"]
        month = prev[:7]
        marker = posted_marker(log_dir, month)
        if os.path.isfile(marker):
            return False
        latch = _attempt_latch(log_dir, month, day)
        if os.path.isfile(latch):
            return False
        os.makedirs(os.path.dirname(latch), exist_ok=True)
        fileio.atomic_write_text(latch, day + "\n")
        clock = record_clock(log_dir, runtime["state_dir"])
        doc = build_report(runtime, month, as_of=clock or book._as_tpe(now))
        write_report(runtime, doc)
        config = str(runtime.get("config_path") or "")
        settings = os.path.join(os.path.dirname(os.path.abspath(config)), "settings.yaml") if config else ""
        outcome = post_summary(doc, settings)
        if outcome == "fail":
            emit(f"[MONTHLY] post failed for {month}; will retry next trading day")
            return False
        fileio.atomic_write_text(marker, month + "\n")
        if outcome == "unknown":
            emit(f"[MONTHLY] delivery unconfirmed for {month}; marker written to avoid a duplicate")
            return True
        emit(f"[MONTHLY] posted {month}")
        return True
    except Exception as exc:
        try:
            emit(f"[MONTHLY] post failed: [{type(exc).__name__}] {exc}")
        except Exception:
            pass
        return False


def post_summary(doc: dict, settings_path: str) -> str:
    """``ok``, ``fail``, or ``unknown``. Uses ``_deliver`` so the result is the POST."""
    if not settings_path or not os.path.isfile(settings_path):
        return "fail"
    try:
        import yaml
        raw = yaml.safe_load(fileio.open_shared_text(settings_path).read()) or {}
    except Exception:
        return "fail"
    note = raw.get("notifications") if isinstance(raw, dict) else {}
    if not isinstance(note, dict):
        return "fail"
    token = str(note.get("discord_bot_token") or "").strip()
    channel = str(note.get("discord_channel_id") or "").strip()
    daily = str(note.get("discord_daily_report_channel_id") or "").strip()
    if not token or not (daily or channel):
        return "fail"
    from src.live.discord_notify import DiscordNotifier
    notifier = DiscordNotifier(token, channel or daily, daily_report_channel_id=daily)
    target = daily or channel
    text = render_markdown(doc).strip()
    box = {"outcome": "unknown"}

    def _run():
        try:
            box["outcome"] = "ok" if notifier._deliver(text, target) else "fail"
        except Exception:
            box["outcome"] = "fail"

    worker = threading.Thread(target=_run, name="monthly-discord", daemon=True)
    worker.start()
    worker.join(10.0)
    if worker.is_alive():
        return "unknown"
    return box["outcome"]


def cli_main(args) -> int:
    config = str(getattr(args, "config", "") or "")
    month = str(getattr(args, "month", "") or "")
    as_of_txt = str(getattr(args, "as_of", "") or "")
    if not config or not os.path.isfile(config):
        print("error: --config is required and must exist", flush=True)
        return 1
    runtime = resolve_runtime_paths(config)
    clock = record_clock(runtime["log_dir"], runtime["state_dir"])
    if clock is None:
        print("error: no record clock in logs", flush=True)
        return 1
    as_of = clock
    if as_of_txt:
        parsed = _when(as_of_txt.replace("T", " "))
        if parsed is None:
            print(f"error: --as-of must be a record-style time, got {as_of_txt!r}", flush=True)
            return 1
        as_of = parsed
    if not month:
        month = _month(book.taifex_trading_date(as_of))
    write_config_snapshot(config, runtime["log_dir"],
                          trading_date_from_records(runtime["log_dir"], runtime["state_dir"]))
    doc = build_report(runtime, month, as_of=as_of)
    json_path, md_path = write_report(runtime, doc)
    print(f"wrote {json_path}")
    print(f"wrote {md_path}")
    if getattr(args, "post", False):
        settings = str(getattr(args, "settings", "") or "") or os.path.join(
            os.path.dirname(os.path.abspath(config)), "settings.yaml")
        outcome = post_summary(doc, settings)
        if outcome != "ok":
            print(f"post {outcome}", flush=True)
    return 0
