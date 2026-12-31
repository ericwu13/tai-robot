"""Broker reconciliation for one TAIFEX day's scorecard.

Read-only over recorded files. Match identity is the 13-digit order
seq the coordinator books (``SendFutureOrderCLR`` / ``net_orders.jsonl``
``seq_no``). Deal notices carry that seq on field [47]; field [0] is
empty on type-D rows, and ``parse_new_data`` already stores [47] as
``seq``. Product codes on the notice (near-month ``TM2701``) are not
the match key — orders are sent as the continuous symbol (``TM0000``).

Login-replayed fills drop on the existing deal identity
(``events.deal_identity``). Missing capture, a rights reading that is
not in the closed window 13:45–15:00 TPE after the last fill with a
flat book, or an unreadable money input is ``unavailable``, never a pass.
"""

from __future__ import annotations

import os
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from src.live.loss_baseline import _net_of
from src.scorecard import book
from src.scorecard.events import dedupe_broker_fills

BAND_TWD = 20
TZ_TPE = timezone(timedelta(hours=8))
DAY_CLOSE_HOUR = 13
DAY_CLOSE_MINUTE = 45
# Closed afternoon window: 13:45 <= read_at < 15:00 TPE.
# note_rights latches on trading_day_key, which rolls at 15:00, so the
# recorder writes a second snapshot the same calendar evening. That
# night-session reading belongs to the next TAIFEX day.
RIGHTS_WINDOW_END_HOUR = 15
RIGHTS_WINDOW_END_MINUTE = 0

_UNAVAILABLE = "unavailable"
_OK = "ok"
_MISMATCH = "mismatch"


def unavailable_result(*, reasons: list[str] | None = None) -> dict[str, Any]:
    return {
        "status": _UNAVAILABLE,
        "band_twd": BAND_TWD,
        "checked": {},
        "mismatches": [],
        "fills": [],
        "bridge": None,
        "unavailable_reasons": list(reasons or []),
    }


def broker_new_close(current_net_qty: int, target_net_qty: int) -> int:
    """sNewClose for one net order. Same rule as the live order path.

    Copied here because the scorecard cannot import ``scripts``.
    """
    current = int(current_net_qty)
    target = int(target_net_qty)
    if target == 0:
        return 1
    if current == 0:
        return 0
    if (current > 0) == (target > 0):
        return 0 if abs(target) > abs(current) else 1
    return 2


def _new_close_label(code: int | None) -> str:
    if code == 0:
        return "new"
    if code == 1:
        return "close"
    if code == 2:
        return "auto"
    return ""


def _as_int(value, default: int | None = None) -> int | None:
    if isinstance(value, bool) or value is None or value == "":
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _parse_when(text) -> datetime | None:
    if not isinstance(text, str) or not text.strip():
        return None
    raw = text.strip().replace("/", "-").replace("T", " ")
    if raw.endswith("+08:00"):
        raw = raw[:-6]
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16),
                   ("%Y%m%d %H:%M:%S", 17), ("%Y%m%d %H:%M", 14)):
        try:
            return datetime.strptime(raw[:n], fmt).replace(tzinfo=TZ_TPE)
        except ValueError:
            continue
    try:
        stamp = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=TZ_TPE)
    return stamp.astimezone(TZ_TPE)


def _on_trading_day(when: datetime | None, trading_day: str) -> bool:
    if when is None:
        return False
    return book.taifex_trading_date(when) == trading_day


def _mismatch(layer: str, key: str, expected, actual) -> dict[str, Any]:
    delta = None
    exp_n, act_n = _as_int(expected), _as_int(actual)
    if exp_n is not None and act_n is not None:
        delta = act_n - exp_n
    return {
        "layer": layer,
        "key": key,
        "expected": expected,
        "actual": actual,
        "delta": delta,
    }


def _rights_for_net(event: dict) -> dict[str, Any]:
    """Map a recorded ``rights`` event onto ``parse_future_rights`` keys."""
    return {
        "realized_pnl": event.get("realized_pnl"),
        "realized_cost": event.get("fee", event.get("realized_cost")),
        "tax": event.get("tax"),
        "float_pnl": event.get("float_pnl"),
        "valid": event.get("valid", True),
    }


def _order_netted(order: dict, action: str) -> bool:
    try:
        net_from = int(order.get("net_from"))
        net_to = int(order.get("net_to"))
    except (TypeError, ValueError):
        return False
    act = str(action or "").lower()
    return ((act == "entry" and abs(net_to) < abs(net_from))
            or (act == "exit" and abs(net_to) > abs(net_from)))


def _price_counter_from_fills(fills: list[dict], booked_qty: int) -> Counter:
    counts: Counter = Counter()
    for event in fills:
        price = _as_int(event.get("price"), 0) or 0
        qty = _fill_qty(event, booked_qty or 1)
        if price > 0 and qty > 0:
            counts[price] += qty
    return counts


def _booked_price_counter(order: dict) -> Counter | None:
    """Lot-expanded fill prices for one booking. None when qty cannot be split."""
    filled = int(order.get("filled") or order.get("qty") or 0)
    prices = []
    for part in order.get("_fill_prices") or []:
        px = _as_int(part)
        if px:
            prices.append(px)
    if not prices:
        px = _as_int(order.get("price"))
        if px and filled > 0:
            return Counter({px: filled})
        return Counter()
    if filled > 0 and len(prices) == filled:
        return Counter(prices)
    if filled > 0 and len(set(prices)) == 1:
        return Counter({prices[0]: filled})
    if filled > 0 and len(prices) != filled:
        return None
    return Counter(prices)


def _close_net_from_orders(orders: list[dict], trading_day: str,
                          live_net: int | None = None) -> int | None:
    """Coordinator net at day close from recorded bookings, not live state.

    No booking at or before the close is unknown when the live net is
    not flat: that live figure may be a later night entry. A quiet flat
    book with an empty ledger is 0.
    """
    try:
        close = datetime.strptime(trading_day + " 13:45:00", "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=TZ_TPE)
    except ValueError:
        return None
    last = None
    last_when = None
    for order in orders:
        if book._is_paper(order):
            continue
        when = _parse_when(order.get("time"))
        if when is None or when > close:
            continue
        if last_when is None or when >= last_when:
            last = order
            last_when = when
    if last is None:
        if live_net not in (0,):
            return None
        return 0
    net_to = last.get("net_to")
    if net_to is None or net_to == "":
        return None
    try:
        return int(net_to)
    except (TypeError, ValueError):
        return None


def _fill_qty(event: dict, booked_qty: int) -> int:
    qty = _as_int(event.get("qty"), 0) or 0
    # fill_report books a qty-0 deal row as the 1-lot fill.
    if qty <= 0 and booked_qty == 1:
        return 1
    return qty


def _day_orders(orders: list[dict], trading_day: str) -> list[dict]:
    out = []
    for order in orders:
        if book._is_paper(order):
            continue
        when = _parse_when(order.get("time"))
        if _on_trading_day(when, trading_day):
            out.append(order)
    return out


def _day_fills(events: list[dict], trading_day: str) -> list[dict]:
    fills = []
    for event in events:
        if event.get("event") != "broker_fill":
            continue
        when = _parse_when(event.get("deal_ts")) or _parse_when(event.get("recv_at"))
        if _on_trading_day(when, trading_day):
            fills.append(event)
    return dedupe_broker_fills(fills)


def _last_fill_when(fills: list[dict], orders: list[dict]) -> datetime | None:
    latest = None
    for event in fills:
        when = _parse_when(event.get("deal_ts")) or _parse_when(event.get("recv_at"))
        if when is not None and (latest is None or when > latest):
            latest = when
    for order in orders:
        when = _parse_when(order.get("time"))
        if when is not None and (latest is None or when > latest):
            latest = when
    return latest


def rights_close_window(events: list[dict], trading_day: str) -> dict | None:
    """Last ``rights`` reading with ``13:45 <= read_at < 15:00`` TPE.

    No flat-book or after-last-fill filter. Those checks belong to
    reconciliation only. Night snapshots at or after 15:00 are ignored.
    """
    found = None
    for event in events or []:
        if event.get("event") != "rights":
            continue
        when = _parse_when(event.get("read_at"))
        if when is None:
            continue
        if when.strftime("%Y-%m-%d") != trading_day:
            continue
        clock = (when.hour, when.minute, when.second)
        if clock < (DAY_CLOSE_HOUR, DAY_CLOSE_MINUTE, 0):
            continue
        if clock >= (RIGHTS_WINDOW_END_HOUR, RIGHTS_WINDOW_END_MINUTE, 0):
            continue
        found = event
    return found


def _capture_reasons(
    events: list[dict] | None,
    event_status: str,
    event_skipped: int,
    trading_day: str,
) -> list[str]:
    reasons = []
    if events is None or event_status == "missing":
        reasons.append("missing_events")
        return reasons
    if event_status == "malformed" or event_skipped:
        reasons.append("malformed_events")
    day_events = []
    for event in events:
        kind = event.get("event")
        if kind in ("run_start", "run_stop", "dropped"):
            when = _parse_when(event.get("recv_at") or event.get("read_at"))
            # Untimestamped lifecycle rows count as coverage, matching
            # the builder's ``_event_on_day``.
            if when is None or _on_trading_day(when, trading_day):
                day_events.append(event)
            continue
        when = None
        for key in ("deal_ts", "recv_at", "read_at", "fill_dt", "sent_at"):
            when = _parse_when(event.get(key))
            if when is not None:
                break
        if _on_trading_day(when, trading_day):
            day_events.append(event)
    if any(e.get("event") == "dropped" for e in day_events):
        reasons.append("dropped_events")
    if not day_events:
        reasons.append("incomplete_recorder_day")
    return reasons


def _sleeve_lots_by_seq(log_dir: str, state: dict) -> dict[str, int]:
    """Lots attributed to each order seq.

    Opposite-side legs can share one net fill (a short exit and a long
    entry on the same seq). Summing those lots would double-count the
    broker qty, so the seq's attributed lots are the larger of the
    entry-leg total and the exit-leg total.
    """
    entry_lots: dict[str, int] = {}
    exit_lots: dict[str, int] = {}

    def add(bucket, seq, qty):
        key = str(seq or "").strip()
        if not key:
            return
        n = _as_int(qty, 0) or 0
        if n <= 0:
            n = 1
        bucket[key] = bucket.get(key, 0) + n

    symbol = str(state.get("symbol") or "").strip()
    if not symbol:
        return {}
    for row in state.get("sleeves") or []:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("sleeve_id") or "").strip()
        if not sid:
            continue
        sess = book.read_session(os.path.join(log_dir, f"{symbol}_{sid}"), fresh=True)
        broker = sess.get("broker") if isinstance(sess.get("broker"), dict) else {}
        trades = broker.get("trades") if isinstance(broker.get("trades"), list) else []
        for trade in trades:
            if not isinstance(trade, dict) or not book.is_real_order(trade):
                continue
            qty = trade.get("real_lots")
            if qty in (None, ""):
                qty = trade.get("qty") or 1
            add(entry_lots, trade.get("entry_order_seq"), qty)
            add(exit_lots, trade.get("exit_order_seq"), qty)
        if (_as_int(broker.get("position_size"), 0) or 0) > 0:
            qty = broker.get("real_lots") or broker.get("position_size") or 1
            add(entry_lots, broker.get("entry_order_seq"), qty)
            add(exit_lots, broker.get("pending_exit_order_seq"), qty)
    keys = set(entry_lots) | set(exit_lots)
    return {key: max(entry_lots.get(key, 0), exit_lots.get(key, 0)) for key in keys}


def _unattributed_by_day(log_dir: str, state: dict) -> dict[str, list[dict]]:
    """Closed real sleeve sides with no seq or no matched fill price, by the
    TAIFEX trading day of the exit. Reads each sleeve's session once.

    A side with a seq is attributed when its recorded ``real_*`` price
    is > 0, same as master. A side with no seq is attributed only when
    ``book.side_price`` reports source ``handoff`` and a handoff price
    > 0. An unmarked empty seq stays unattributed even if ``real_*``
    is > 0.
    """
    out: dict[str, list[dict]] = {}
    symbol = str(state.get("symbol") or "").strip()
    if not symbol:
        return out
    for row in state.get("sleeves") or []:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("sleeve_id") or "").strip()
        if not sid:
            continue
        sess = book.read_session(os.path.join(log_dir, f"{symbol}_{sid}"), fresh=True)
        broker = sess.get("broker") if isinstance(sess.get("broker"), dict) else {}
        trades = broker.get("trades") if isinstance(broker.get("trades"), list) else []
        for trade in trades:
            if not isinstance(trade, dict) or not book.is_real_order(trade):
                continue
            exit_when = (_parse_when(trade.get("real_exit_dt"))
                         or _parse_when(trade.get("exit_dt")))
            if exit_when is None:
                continue
            day = book.taifex_trading_date(exit_when)
            for action, seq_key, px_key in (
                ("entry", "entry_order_seq", "real_entry_price"),
                ("exit", "exit_order_seq", "real_exit_price"),
            ):
                seq = str(trade.get(seq_key) or "").strip()
                price = _as_int(trade.get(px_key), 0) or 0
                if seq and price > 0:
                    continue
                handoff_price, source = book.side_price(trade, action)
                if not seq and source == "handoff" and handoff_price > 0:
                    continue
                # Same-side handoff (#555) with no marker, or a marker
                # whose price is missing or 0: still report the side.
                out.setdefault(day, []).append({
                    "sleeve": sid,
                    "action": action,
                    "seq": seq,
                    "price": price,
                    "handoff": not seq,
                })
    return out


def _unattributed_sides(log_dir: str, state: dict, trading_day: str) -> list[dict]:
    """``_unattributed_by_day`` for one trading day."""
    return _unattributed_by_day(log_dir, state).get(trading_day, [])


def _account_day_money(trips: list[dict], trading_day: str) -> tuple[int | None, int | None, bool]:
    """``(cost, net, missing)`` for account trips that exit on ``trading_day``."""
    cost = 0.0
    net = 0.0
    missing = False
    saw = False
    for row in trips:
        if row.get("trading_day") != trading_day:
            continue
        saw = True
        if row.get("missing") or row.get("gross_pnl") is None or row.get("net_pnl") is None:
            missing = True
            continue
        gross = float(row["gross_pnl"])
        net_pnl = float(row["net_pnl"])
        cost += gross - net_pnl
        net += net_pnl
    if missing:
        return None, None, True
    if not saw:
        return 0, 0, False
    return int(round(cost)), int(round(net)), False


def _day_bridge(bridge: dict, trading_day: str) -> dict | None:
    if not isinstance(bridge, dict):
        return None
    for row in bridge.get("days") or []:
        if isinstance(row, dict) and row.get("trading_day") == trading_day:
            return row
    trading = bridge.get("trading_day")
    if isinstance(trading, dict) and trading.get("trading_day") == trading_day:
        return trading
    return None


def _fill_rows(
    fills: list[dict],
    orders_by_seq: dict[str, dict],
    legs_index: dict[str, list[dict]],
) -> list[dict]:
    rows = []
    for event in fills:
        seq = str(event.get("seq") or "").strip()
        order = orders_by_seq.get(seq) or {}
        legs = []
        netted = False
        for leg in legs_index.get(seq) or []:
            action = str(leg.get("action") or "")
            item = {
                "sleeve": str(leg.get("sleeve") or ""),
                "action": action,
                "side": str(leg.get("side") or ""),
                "lots": 1,
            }
            legs.append(item)
            if order and _order_netted(order, action):
                netted = True
        code = None
        effect = ""
        if order:
            try:
                code = broker_new_close(int(order.get("net_from")), int(order.get("net_to")))
            except (TypeError, ValueError):
                code = None
            effect = str(order.get("effect") or "")
        rows.append({
            "seq": seq,
            "qty": _as_int(event.get("qty"), 0) or 0,
            "price": _as_int(event.get("price"), 0) or 0,
            "deal_no": str(event.get("deal_no") or ""),
            "deal_ts": str(event.get("deal_ts") or ""),
            "product": str(event.get("product") or ""),
            "sNewClose": code,
            "broker_new_close": _new_close_label(code),
            "effect": effect,
            "legs": legs,
            "netted": netted,
        })
    return rows


def reconcile_day(
    *,
    trading_day: str,
    log_dir: str,
    state_dir: str,
    symbol: str,
    state: dict,
    orders: list[dict],
    events: list[dict] | None,
    event_status: str = "ok",
    event_skipped: int = 0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Reconcile one day. Never raises."""
    try:
        return _reconcile_day(
            trading_day=trading_day,
            log_dir=log_dir,
            state_dir=state_dir,
            symbol=symbol,
            state=state if isinstance(state, dict) else {},
            orders=list(orders or []),
            events=events,
            event_status=event_status,
            event_skipped=event_skipped,
            now=now,
        )
    except Exception:
        return unavailable_result(reasons=["reconcile_error"])


def _reconcile_day(
    *,
    trading_day: str,
    log_dir: str,
    state_dir: str,
    symbol: str,
    state: dict,
    orders: list[dict],
    events: list[dict] | None,
    event_status: str,
    event_skipped: int,
    now: datetime | None,
) -> dict[str, Any]:
    del state_dir  # orders and events are already loaded by the builder
    reasons = _capture_reasons(events, event_status, event_skipped, trading_day)
    events = list(events or [])
    grouped = orders if orders and "seq" in (orders[0] or {}) else book.group_orders(orders)
    # Builder passes grouped orders; accept raw jsonl rows too.
    if grouped and "seq_no" in grouped[0] and "seq" not in grouped[0]:
        grouped = book.group_orders(grouped)
    day_orders = _day_orders(grouped, trading_day)
    day_fills = _day_fills(events, trading_day)
    orders_by_seq = {str(o.get("seq") or ""): o for o in day_orders if o.get("seq")}
    legs_index = book.leg_index(log_dir, state) if state else {}
    fill_rows = _fill_rows(day_fills, orders_by_seq, legs_index)

    mismatches: list[dict] = []
    fills_by_seq: dict[str, list[dict]] = {}
    for event in day_fills:
        seq = str(event.get("seq") or "").strip()
        fills_by_seq.setdefault(seq, []).append(event)

    for seq, seq_fills in fills_by_seq.items():
        order = orders_by_seq.get(seq)
        booked_qty = int(order.get("filled") or order.get("qty") or 0) if order else 0
        broker_qty = sum(_fill_qty(f, booked_qty or 1) for f in seq_fills)
        if order is None:
            mismatches.append(_mismatch("fill", seq or "(no-seq)", "booking", "foreign"))
            continue
        if broker_qty != booked_qty:
            mismatches.append(_mismatch("fill", seq, booked_qty, broker_qty))
        booked_prices = _booked_price_counter(order)
        broker_prices = _price_counter_from_fills(seq_fills, booked_qty)
        if booked_prices is None:
            mismatches.append(_mismatch(
                "fill", f"{seq}:price", "booked fills", dict(broker_prices)))
        elif booked_prices != broker_prices:
            mismatches.append(_mismatch(
                "fill", f"{seq}:price",
                dict(sorted(booked_prices.items())),
                dict(sorted(broker_prices.items())),
            ))

    for seq, order in orders_by_seq.items():
        if seq not in fills_by_seq:
            booked_qty = int(order.get("filled") or order.get("qty") or 0)
            mismatches.append(_mismatch("fill", seq, booked_qty, 0))

    lots_by_seq = _sleeve_lots_by_seq(log_dir, state)
    for seq, order in orders_by_seq.items():
        booked_qty = int(order.get("filled") or order.get("qty") or 0)
        attributed = lots_by_seq.get(seq, 0)
        if attributed != booked_qty:
            mismatches.append(_mismatch("lots", seq, booked_qty, attributed))
        if not (legs_index.get(seq) or []):
            mismatches.append(_mismatch("attribution", seq, "sleeve", "none"))

    for side in _unattributed_sides(log_dir, state, trading_day):
        key = f"{side['sleeve']}:{side['action']}"
        mismatches.append(_mismatch(
            "attribution", key, "attributed",
            "unattributed" if not side["seq"] or side["price"] <= 0 else "unpriced",
        ))

    moment = now or datetime.strptime(trading_day + " 14:00", "%Y-%m-%d %H:%M").replace(tzinfo=TZ_TPE)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=TZ_TPE)
    try:
        built = book.build_trips(
            log_dir, grouped, legs_index, symbol=symbol, now=moment)
        trips = list(built.get("trips") or [])
        sleeve_trips = list(built.get("sleeve_trips") or [])
        bridge = _day_bridge(built.get("bridge") or {}, trading_day)
    except Exception:
        trips, sleeve_trips, bridge = [], [], None
        reasons.append("bridge_unreadable")

    for row in sleeve_trips:
        if row.get("trading_day") != trading_day:
            continue
        if row.get("unattributed") or row.get("missing"):
            key = f"{row.get('strategy') or 'sleeve'}:{row.get('exit_time') or ''}"
            mismatches.append(_mismatch("attribution", key, "attributed", "unattributed"))

    rights = rights_close_window(events, trading_day)
    close_net = _close_net_from_orders(
        grouped, trading_day,
        live_net=_as_int(state.get("current_real_net_qty"), None))
    oi_net = _as_int(rights.get("oi_net"), None) if rights else None
    last_fill = _last_fill_when(day_fills, day_orders)
    rights_when = _parse_when(rights.get("read_at")) if rights else None

    if rights is None:
        reasons.append("missing_rights")
    else:
        if rights_when is None:
            reasons.append("missing_rights")
        elif last_fill is not None and rights_when <= last_fill:
            reasons.append("rights_before_last_fill")
        if close_net is None:
            reasons.append("close_net_unknown")
        elif close_net != 0 or (oi_net is not None and oi_net != 0):
            reasons.append("open_book")
        if oi_net is None:
            reasons.append("missing_oi_net")

    if oi_net is not None and close_net is not None and oi_net != close_net:
        mismatches.append(_mismatch("position", "eod_net", close_net, oi_net))

    score_cost, score_net, money_missing = _account_day_money(trips, trading_day)
    rights_fee = rights_tax = rights_net = None
    if rights is not None:
        rights_fee = _as_int(rights.get("fee", rights.get("realized_cost")))
        rights_tax = _as_int(rights.get("tax"))
        rights_net = _net_of(_rights_for_net(rights))
        if rights_fee is None or rights_tax is None or rights_net is None:
            reasons.append("unreadable_rights")
        if money_missing or score_cost is None or score_net is None:
            reasons.append("unreadable_scorecard_money")

    checked = {
        "fills": len(day_fills),
        "bookings": len(day_orders),
        "position": {"broker": oi_net, "coordinator": close_net},
        "bridge": bridge,
    }

    money_ready = (
        rights is not None
        and rights_fee is not None
        and rights_tax is not None
        and rights_net is not None
        and score_cost is not None
        and score_net is not None
        and "rights_before_last_fill" not in reasons
        and "open_book" not in reasons
        and "missing_rights" not in reasons
        and "missing_oi_net" not in reasons
        and "close_net_unknown" not in reasons
    )
    if money_ready:
        rights_cost = int(rights_fee) + int(rights_tax)
        cost_delta = rights_cost - int(score_cost)
        net_delta = int(rights_net) - int(score_net)
        checked["fees_tax"] = {
            "rights": rights_cost,
            "scorecard": int(score_cost),
            "delta": cost_delta,
        }
        checked["net_pnl"] = {
            "rights": int(rights_net),
            "scorecard": int(score_net),
            "delta": net_delta,
        }
        if abs(cost_delta) > BAND_TWD:
            mismatches.append(_mismatch("fees_tax", "day", int(score_cost), rights_cost))
        if abs(net_delta) > BAND_TWD:
            mismatches.append(_mismatch("net_pnl", "day", int(score_net), rights_net))

    # Deduplicate identical mismatch rows (unattributed reported from
    # both the sleeve-side scan and sleeve_trips).
    uniq = []
    seen = set()
    for row in mismatches:
        stamp = (row["layer"], row["key"], str(row["expected"]), str(row["actual"]))
        if stamp in seen:
            continue
        seen.add(stamp)
        uniq.append(row)

    if reasons:
        status = _UNAVAILABLE
    elif uniq:
        status = _MISMATCH
    else:
        status = _OK
    return {
        "status": status,
        "band_twd": BAND_TWD,
        "checked": checked,
        "mismatches": uniq,
        "fills": fill_rows,
        "bridge": bridge,
        "unavailable_reasons": reasons,
    }
