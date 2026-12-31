"""Daily per-sleeve scorecard builder (flywheel Phase 1).

Reads recorded files only. Does not import ``scripts.dashboard``.
Unknown values are ``null``. A missing or malformed source marks the
day ``incomplete``; a quiet no-trade day with readable sources is
``complete``.

Metric definitions follow ``src.backtest.metrics.calculate_metrics``:
wins are trades with P&L > 0, win rate is wins / trades (``null`` when
there are no trades), and MDD is the peak-to-trough drop of the
cumulative net P&L of the day's closed trades in exit order, starting
from 0.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from src.regime.switch_logic import holiday_calendar_degraded
from src.scorecard import book
from src.scorecard.context import STATUS_ERROR, refresh_context, resolve_news_paths
from src.scorecard.events import dedupe_broker_fills
from src.scorecard.reconcile import (
    broker_new_close,
    reconcile_day,
    rights_close_window,
    unavailable_result,
)
from src.utils import fileio
from src.utils.sleeve_book import sleeve_view

SCHEMA_VERSION = 1
TZ_TPE = timezone(timedelta(hours=8))
DAY_CLOSE_HOUR = 13
DAY_CLOSE_MINUTE = 45

_EVENT_TIME_KEYS = (
    "recv_at", "read_at", "sent_at", "ack_at", "deal_ts", "fill_dt",
    "bar_dt", "intent_ts", "captured_at",
)


def _tpe(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(TZ_TPE)
    if now.tzinfo is None:
        return now.replace(tzinfo=TZ_TPE)
    return now.astimezone(TZ_TPE)


def _parse_when(text) -> datetime | None:
    if not isinstance(text, str) or not text.strip():
        return None
    raw = text.strip().replace("/", "-").replace("T", " ")
    if raw.endswith("+08:00"):
        raw = raw[:-6]
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16),
                   ("%Y%m%d %H:%M:%S", 17)):
        try:
            return datetime.strptime(raw[:n], fmt).replace(tzinfo=TZ_TPE)
        except ValueError:
            continue
    try:
        stamp = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    return _tpe(stamp)


def night_open_date(trading_day: str) -> str:
    """Open date of the night session that starts ``trading_day``."""
    when = _parse_when(trading_day + " 08:45")
    if when is None:
        return ""
    start = book.trading_day_start(when)
    return start.strftime("%Y-%m-%d") if start.hour == 15 else ""


def trade_exit_when(trade: dict) -> datetime | None:
    """Exit instant: ``real_exit_dt`` when present, else ``exit_dt``."""
    return _parse_when(trade.get("real_exit_dt")) or _parse_when(trade.get("exit_dt"))


def trade_on_day(trade: dict, trading_day: str) -> bool:
    when = trade_exit_when(trade)
    if when is None:
        return False
    return book.taifex_trading_date(when) == trading_day


def session_slot_of(when: datetime | None) -> str:
    """``DAY`` or ``NIGHT`` for a trade exit. Empty when unknown."""
    if when is None:
        return ""
    minutes = when.hour * 60 + when.minute
    if 8 * 60 + 45 <= minutes < 13 * 60 + 45:
        return "DAY"
    return "NIGHT"


def _lots(trade: dict) -> int:
    for key in ("real_lots", "qty"):
        value = trade.get(key)
        if value is None or value == "":
            continue
        try:
            qty = int(value)
        except (TypeError, ValueError):
            continue
        if qty > 0:
            return qty
    return 1


def _int_price(value) -> int:
    try:
        price = int(round(float(value)))
    except (TypeError, ValueError):
        return 0
    return price if price > 0 else 0


def _gross(side: str, entry: int, exit_: int, lots: int, point_value: int) -> int:
    sign = 1 if str(side).upper() == "LONG" else -1
    return (exit_ - entry) * sign * lots * point_value


def _empty_metrics() -> dict[str, Any]:
    return {
        "gross": 0,
        "cost": 0,
        "net": 0,
        "mdd": 0,
        "trades": 0,
        "wins": 0,
        "lots": 0,
        "win_rate": None,
    }


def _null_metrics() -> dict[str, Any]:
    return {key: None for key in _empty_metrics()}


def _metrics_from_nets(nets: list[int], lots: int, gross: float, cost: float) -> dict:
    trades = len(nets)
    wins = sum(1 for n in nets if n > 0)
    equity = 0
    peak = 0
    mdd = 0
    for net in nets:
        equity += net
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > mdd:
            mdd = dd
    return {
        "gross": int(gross) if gross == int(gross) else gross,
        "cost": int(cost) if cost == int(cost) else cost,
        "net": int(sum(nets)) if sum(nets) == int(sum(nets)) else sum(nets),
        "mdd": int(mdd),
        "trades": trades,
        "wins": wins,
        "lots": lots,
        "win_rate": (wins / trades) if trades else None,
    }


def _sim_row(trade: dict, point_value: int) -> dict | None:
    entry = _int_price(trade.get("entry_price"))
    exit_ = _int_price(trade.get("exit_price"))
    if not entry or not exit_:
        return None
    lots = _lots(trade)
    side = str(trade.get("side") or "")
    gross = _gross(side, entry, exit_, lots, point_value)
    charge_entry, charge_exit = book.handoff_charge_flags(trade)
    cost = book.trade_cost(
        point_value, entry, exit_, lots,
        charge_entry=charge_entry, charge_exit=charge_exit)
    # Live sessions leave cost_enabled off, so trade.pnl is gross.
    # When the session deducted cost, reconstruct gross as pnl + cost.
    recorded_cost = trade.get("cost") or 0
    try:
        recorded_cost = float(recorded_cost)
    except (TypeError, ValueError):
        recorded_cost = 0
    pnl = trade.get("pnl")
    try:
        pnl_n = float(pnl)
    except (TypeError, ValueError):
        pnl_n = float(gross)
    if recorded_cost:
        gross = pnl_n + recorded_cost
    elif pnl_n:
        gross = pnl_n
    net = gross - cost
    return {"gross": gross, "cost": cost, "net": net, "lots": lots, "side": side}


def _real_row(trade: dict, point_value: int) -> tuple[dict | None, dict]:
    classified = book.classify(trade, point_value)
    if classified.get("status") != "real":
        return None, classified
    entry = _int_price(trade.get("real_entry_price"))
    exit_ = _int_price(trade.get("real_exit_price"))
    lots = _lots(trade)
    side = str(trade.get("side") or "")
    gross = classified.get("real_pnl")
    if gross is None:
        gross = _gross(side, entry, exit_, lots, point_value)
    charge_entry, charge_exit = book.handoff_charge_flags(trade)
    cost = book.trade_cost(
        point_value, entry, exit_, lots,
        charge_entry=charge_entry, charge_exit=charge_exit)
    net = classified.get("real_net")
    if net is None:
        net = gross - cost
    return {"gross": gross, "cost": cost, "net": net, "lots": lots, "side": side}, classified


def _read_jsonl(path: str) -> tuple[list[dict] | None, int, str]:
    """``(rows, skipped, status)``. status is ok / missing / malformed."""
    if not os.path.isfile(path):
        return None, 0, "missing"
    try:
        with fileio.open_shared(path) as handle:
            raw = handle.read()
    except OSError:
        return None, 0, "malformed"
    if not raw:
        return [], 0, "ok"
    lines = raw.split(b"\n")
    skipped = 0
    if not raw.endswith(b"\n"):
        lines.pop()
        skipped += 1
    rows = []
    for line in lines:
        if not line.strip():
            continue
        try:
            rec = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            skipped += 1
            continue
        if isinstance(rec, dict):
            rows.append(rec)
        else:
            skipped += 1
    status = "malformed" if skipped else "ok"
    return rows, skipped, status


def _event_when(event: dict) -> datetime | None:
    for key in _EVENT_TIME_KEYS:
        when = _parse_when(event.get(key))
        if when is not None:
            return when
    context = event.get("context")
    if isinstance(context, dict):
        return _parse_when(context.get("captured_at"))
    return None


def _event_on_day(event: dict, trading_day: str) -> bool:
    when = _event_when(event)
    if when is None:
        return event.get("event") in ("run_start", "run_stop", "dropped")
    return book.taifex_trading_date(when) == trading_day


def rights_after_close(events: list[dict], trading_day: str) -> dict | None:
    """Master generation gate: last rights on ``trading_day`` at or after 13:45.

    Auto-write does not require the close-window eligibility used by
    reconciliation. A 15:00-or-later reading still counts, matching master.
    """
    found = None
    for event in events:
        if event.get("event") != "rights":
            continue
        when = _parse_when(event.get("read_at")) or _event_when(event)
        if when is None:
            continue
        if when.strftime("%Y-%m-%d") != trading_day:
            continue
        if (when.hour, when.minute) < (DAY_CLOSE_HOUR, DAY_CLOSE_MINUTE):
            continue
        found = event
    return found


def load_exec_events(state_dir: str) -> tuple[list[dict] | None, str, int]:
    """All exec-event rows under ``state_dir``. ``(rows, status, skipped)``."""
    folder = os.path.join(state_dir, "exec_events")
    if not os.path.isdir(folder):
        return None, "missing", 0
    rows: list[dict] = []
    skipped = 0
    status = "ok"
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return None, "malformed", 0
    jsonl = [n for n in names if n.endswith(".jsonl")]
    if not jsonl:
        return [], "ok", 0
    for name in jsonl:
        loaded, skip, st = _read_jsonl(os.path.join(folder, name))
        skipped += skip
        if loaded is None:
            return None, "malformed", skipped
        if st == "malformed":
            status = "malformed"
        rows.extend(loaded)
    return rows, status, skipped


def _load_settings_news(config_path: str) -> dict[str, str]:
    """News paths from ``settings.yaml`` beside the config or the install."""
    candidates = []
    config_dir = os.path.dirname(os.path.abspath(config_path)) if config_path else ""
    if config_dir:
        candidates.append(os.path.join(config_dir, "settings.yaml"))
    try:
        from src.paths import project_root
        candidates.append(os.path.join(project_root(), "settings.yaml"))
    except Exception:
        pass
    raw = {}
    settings_dir = ""
    for path in candidates:
        if not os.path.isfile(path):
            continue
        text = fileio.read_text(path)
        if not text:
            continue
        try:
            import yaml
            data = yaml.safe_load(text) or {}
        except Exception:
            return {"_error": "settings.yaml unreadable"}
        news = data.get("news") if isinstance(data, dict) else None
        if isinstance(news, dict):
            raw = {
                "news_regime_vote_path": str(news.get("regime_vote_path") or ""),
                "news_signal_path": str(news.get("signal_path") or ""),
                "news_events_path": str(news.get("events_path") or ""),
            }
            settings_dir = os.path.dirname(path)
            break
    if not raw:
        return {}

    def resolve(value: str) -> str:
        if not value:
            return ""
        if os.path.isabs(value):
            return value
        return os.path.join(settings_dir or config_dir, value)

    return resolve_news_paths(raw, resolve)


def _news_status(config_path: str, now: datetime) -> str:
    paths = _load_settings_news(config_path)
    if paths.get("_error"):
        return STATUS_ERROR
    if not paths:
        return "unconfigured"
    snap = refresh_context(paths, now=now)
    return str(snap.get("status") or STATUS_ERROR)


def _leg_side_is_buy(trade_side: str, action: str) -> bool:
    side = str(trade_side or "").upper()
    act = str(action or "").lower()
    if side == "LONG":
        return act == "entry"
    if side == "SHORT":
        return act == "exit"
    return act == "entry"


def _leg_slippage(sim: int, real: int, buy: bool) -> int:
    """Positive means worse than sim."""
    return (real - sim) if buy else (sim - real)


def _order_netted(order: dict, action: str) -> bool:
    try:
        net_from = int(order.get("net_from"))
        net_to = int(order.get("net_to"))
    except (TypeError, ValueError):
        return False
    act = str(action or "").lower()
    return ((act == "entry" and abs(net_to) < abs(net_from))
            or (act == "exit" and abs(net_to) > abs(net_from)))


def _count_events(events: list[dict], sleeve_id: str) -> dict[str, Any]:
    timeouts = rejects = declines = blocked = 0
    reasons: list[str] = []
    unexecuted: list[dict] = []
    for event in events:
        kind = event.get("event")
        legs = event.get("legs") if isinstance(event.get("legs"), list) else []
        sleeve_legs = [
            leg for leg in legs
            if isinstance(leg, dict) and str(leg.get("sleeve_id") or leg.get("sleeve") or "") == sleeve_id
        ]
        if kind == "timeout" and (sleeve_legs or not legs):
            timeouts += 1
            reason = str(event.get("reason") or "timeout")
            reasons.append(reason)
            for leg in sleeve_legs:
                unexecuted.append({"seq": event.get("seq"), "action": leg.get("action"),
                                   "reason": reason, "kind": "timeout"})
        elif kind == "reject" and (sleeve_legs or not legs):
            rejects += 1
            reason = str(event.get("reason") or "reject")
            reasons.append(reason)
            for leg in sleeve_legs:
                unexecuted.append({"seq": event.get("seq"), "action": leg.get("action"),
                                   "reason": reason, "kind": "reject"})
        elif kind == "send" and event.get("decline_key"):
            if sleeve_legs or not legs:
                declines += 1
                reason = str(event.get("decline_key") or "decline")
                reasons.append(reason)
                for leg in sleeve_legs:
                    unexecuted.append({"seq": event.get("seq"), "action": leg.get("action"),
                                       "reason": reason, "kind": "decline"})
        elif kind == "block":
            blocked += 1
            reasons.append(str(event.get("reason") or event.get("message") or "block"))
    # unique reasons, stable order
    seen = set()
    uniq = []
    for reason in reasons:
        if reason not in seen:
            seen.add(reason)
            uniq.append(reason)
    return {
        "timeouts": timeouts,
        "rejects": rejects,
        "declines": declines,
        "blocked": blocked,
        "failure_reasons": uniq,
        "unexecuted_legs": unexecuted,
    }


def _sleeve_mode(state: dict, sleeve_id: str, spec_mode: str) -> str:
    if str(state.get("execution_mode") or "").lower() == "paper":
        return "paper"
    for row in state.get("sleeves") or []:
        if isinstance(row, dict) and row.get("sleeve_id") == sleeve_id:
            mode = str(row.get("execution_mode") or spec_mode or "paper").lower()
            return mode if mode in ("paper", "real") else spec_mode
    return spec_mode or "paper"


def build_scorecard(
    *,
    trading_day: str,
    log_dir: str,
    state_dir: str,
    symbol: str,
    point_value: int,
    sleeves: list[dict],
    config_path: str = "",
    now: datetime | None = None,
    execution_mode: str = "",
) -> tuple[dict, list[dict]]:
    """Build one day's scorecard and fill rows. Never raises to the caller
    of ``generate``; this function itself may raise on programmer error.
    """
    moment = _tpe(now)
    reasons: list[str] = []
    sources: dict[str, Any] = {}

    def incomplete(reason: str) -> None:
        if reason not in reasons:
            reasons.append(reason)

    if holiday_calendar_degraded(moment):
        incomplete("holiday_calendar_degraded")

    news = _news_status(config_path, moment)
    sources["news"] = news
    if news == STATUS_ERROR:
        incomplete("news_read_error")

    state_path = os.path.join(state_dir, book.STATE_NAME)
    state = fileio.read_json(state_path)
    if not os.path.isfile(state_path):
        sources["portfolio_state"] = "missing"
        incomplete("missing_portfolio_state")
        state = {}
    elif not isinstance(state, dict):
        sources["portfolio_state"] = "malformed"
        incomplete("malformed_portfolio_state")
        state = {}
    else:
        sources["portfolio_state"] = "ok"

    orders_path = os.path.join(state_dir, book.ORDERS_NAME)
    order_rows, order_skipped, order_status = _read_jsonl(orders_path)
    sources["net_orders"] = order_status
    if order_status == "missing":
        if any(str(s.get("mode") or "") == "real" for s in sleeves) or str(
                state.get("execution_mode") or execution_mode).lower() == "auto":
            incomplete("missing_net_orders")
        order_rows = []
    elif order_status == "malformed":
        incomplete("malformed_net_orders")
        order_rows = order_rows or []
    grouped = book.group_orders(order_rows or [])
    orders_by_seq = {str(o.get("seq") or ""): o for o in grouped if o.get("seq")}

    events, event_status, event_skipped = load_exec_events(state_dir)
    sources["exec_events"] = event_status
    if event_status == "missing":
        incomplete("missing_events")
        events = []
    elif event_status == "malformed" or event_skipped:
        incomplete("malformed_events")
        events = events or []
    day_events = [e for e in events if _event_on_day(e, trading_day)]
    if any(e.get("event") == "dropped" for e in day_events):
        incomplete("dropped_events")
    fills_deduped = dedupe_broker_fills(
        [e for e in day_events if e.get("event") == "broker_fill"])

    net_qty = state.get("current_real_net_qty")
    try:
        net_n = int(net_qty) if net_qty is not None else 0
    except (TypeError, ValueError):
        net_n = 0
        incomplete("malformed_portfolio_state")
    guard = state.get("trading_guard") if isinstance(state.get("trading_guard"), dict) else {}
    pending = state.get("pending_target_net")
    if net_n != 0:
        incomplete("open_book")
    if state.get("guard_halted") is True:
        incomplete("halted_book")
    if pending not in (None, "", 0) or guard.get("fill_pending") is True:
        incomplete("pending_book")

    legs_index = book.leg_index(log_dir, state) if state else {}

    sleeve_rows = []
    fill_rows: list[dict] = []
    sources["sessions"] = {}

    for spec in sleeves:
        sid = str(spec.get("sleeve_id") or spec.get("id") or "")
        spec_mode = str(spec.get("mode") or spec.get("execution_mode") or "paper")
        mode = _sleeve_mode(state, sid, spec_mode)
        bot_dir = os.path.join(log_dir, f"{symbol}_{sid}")
        session_path = os.path.join(bot_dir, "session.json")
        if not os.path.isfile(session_path):
            sources["sessions"][sid] = "missing"
            incomplete(f"missing_session:{sid}")
            sleeve_rows.append(_incomplete_sleeve(sid, spec, mode))
            continue
        sess = book.read_session(bot_dir, fresh=True)
        if not isinstance(sess, dict) or not sess:
            sources["sessions"][sid] = "malformed"
            incomplete(f"malformed_session:{sid}")
            sleeve_rows.append(_incomplete_sleeve(sid, spec, mode))
            continue
        sources["sessions"][sid] = "ok"
        broker = sess.get("broker") if isinstance(sess.get("broker"), dict) else {}
        trades = broker.get("trades") if isinstance(broker.get("trades"), list) else None
        if trades is None:
            incomplete(f"malformed_session:{sid}")
            sleeve_rows.append(_incomplete_sleeve(sid, spec, mode))
            continue

        view = sleeve_view(
            bot_dir,
            session_side=broker.get("position_side"),
            session_size=broker.get("position_size"),
            session_saved_at=sess.get("saved_at"),
            session_trades=len(trades),
        )
        state_row = next((r for r in (state.get("sleeves") or [])
                          if isinstance(r, dict) and r.get("sleeve_id") == sid), None)
        if state_row is not None:
            try:
                book_trades = int(state_row.get("trades"))
            except (TypeError, ValueError):
                book_trades = None
            if book_trades is not None and book_trades != len(trades):
                incomplete(f"trade_count_mismatch:{sid}")
        if view is not None and "trades" in view.stale:
            incomplete(f"trade_count_mismatch:{sid}")

        day_trades = [t for t in trades if isinstance(t, dict) and trade_on_day(t, trading_day)]
        day_trades.sort(key=lambda t: (trade_exit_when(t) or moment, str(t.get("exit_dt") or "")))

        sim_nets: list[int] = []
        sim_gross = sim_cost = 0.0
        sim_lots = 0
        real_nets: list[int] = []
        real_gross = real_cost = 0.0
        real_lots = 0
        quality = {"real": 0, "estimated": 0, "unreliable": 0, "missing": 0, "paper": 0}
        real_unknown = False
        by_session = {"DAY": _empty_metrics(), "NIGHT": _empty_metrics()}
        session_nets = {"DAY": [], "NIGHT": []}
        session_acc = {
            "DAY": {"gross": 0.0, "cost": 0.0, "lots": 0},
            "NIGHT": {"gross": 0.0, "cost": 0.0, "lots": 0},
        }
        exit_mix: dict[str, int] = {}
        raw_exit_tags: list[str] = []
        slippages: list[int] = []

        for trade in day_trades:
            sim = _sim_row(trade, point_value)
            if sim is None:
                incomplete(f"malformed_trade:{sid}")
                continue
            sim_nets.append(int(round(sim["net"])))
            sim_gross += sim["gross"]
            sim_cost += sim["cost"]
            sim_lots += sim["lots"]
            slot = session_slot_of(trade_exit_when(trade)) or "DAY"
            session_nets[slot].append(int(round(sim["net"])))
            session_acc[slot]["gross"] += sim["gross"]
            session_acc[slot]["cost"] += sim["cost"]
            session_acc[slot]["lots"] += sim["lots"]

            tag = str(trade.get("exit_tag") or "")
            raw_exit_tags.append(tag)
            mix_key = tag or "unknown"
            exit_mix[mix_key] = exit_mix.get(mix_key, 0) + 1

            if not book.is_real_order(trade):
                quality["paper"] += 1
                continue
            real, classified = _real_row(trade, point_value)
            status = classified.get("status") or "missing"
            if status in quality:
                quality[status] += 1
            else:
                quality["missing"] += 1
            if status != "real":
                real_unknown = True
                incomplete(f"real_trade_not_real:{sid}")
                continue
            real_nets.append(int(round(real["net"])))
            real_gross += real["gross"]
            real_cost += real["cost"]
            real_lots += real["lots"]

            for action, sim_key, real_key, seq_key in (
                ("entry", "entry_price", "real_entry_price", "entry_order_seq"),
                ("exit", "exit_price", "real_exit_price", "exit_order_seq"),
            ):
                seq = str(trade.get(seq_key) or "").strip()
                sim_px = _int_price(trade.get(sim_key))
                real_px = _int_price(trade.get(real_key))
                if not seq or not sim_px or not real_px:
                    continue
                buy = _leg_side_is_buy(str(trade.get("side") or ""), action)
                slip = _leg_slippage(sim_px, real_px, buy)
                slippages.append(slip)
                matched = legs_index.get(seq) or []
                shared = len({str(leg.get("sleeve") or "") for leg in matched}) > 1
                order = orders_by_seq.get(seq) or {}
                new_close = None
                effect = ""
                if order:
                    try:
                        new_close = broker_new_close(
                            int(order.get("net_from")), int(order.get("net_to")))
                    except (TypeError, ValueError):
                        new_close = None
                    effect = str(order.get("effect") or "")
                fill_rows.append({
                    "trading_day": trading_day,
                    "sleeve": sid,
                    "seq": seq,
                    "action": action,
                    "side": str(trade.get("side") or ""),
                    "lots": real["lots"],
                    "sim_price": sim_px,
                    "real_price": real_px,
                    "slippage": slip,
                    "shared": shared,
                    "netted": _order_netted(order, action) if order else False,
                    "sNewClose": new_close,
                    "broker_new_close": (
                        "new" if new_close == 0 else
                        "close" if new_close == 1 else
                        "auto" if new_close == 2 else ""
                    ),
                    "effect": effect,
                })

        sim_metrics = _metrics_from_nets(sim_nets, sim_lots, sim_gross, sim_cost) if day_trades else _empty_metrics()
        if mode == "real":
            if real_unknown:
                real_metrics = _null_metrics()
            elif day_trades:
                real_metrics = _metrics_from_nets(real_nets, real_lots, real_gross, real_cost)
            else:
                real_metrics = _empty_metrics()
        else:
            real_metrics = _empty_metrics() if not any(
                book.is_real_order(t) for t in day_trades) else (
                _null_metrics() if real_unknown else _metrics_from_nets(
                    real_nets, real_lots, real_gross, real_cost))

        for slot in ("DAY", "NIGHT"):
            nets = session_nets[slot]
            acc = session_acc[slot]
            by_session[slot] = (
                _metrics_from_nets(nets, acc["lots"], acc["gross"], acc["cost"])
                if nets else _empty_metrics()
            )

        events_for_sleeve = _count_events(day_events, sid)
        primary = "real" if mode == "real" else "sim"
        slip_summary = {
            "pairs": len(slippages),
            "sum": sum(slippages) if slippages else (0 if not day_trades or mode != "real" else None),
            "mean": (sum(slippages) / len(slippages)) if slippages else None,
        }
        if mode == "real" and real_unknown:
            slip_summary = {"pairs": None, "sum": None, "mean": None}

        sleeve_rows.append({
            "sleeve_id": sid,
            "strategy": str(spec.get("strategy") or spec.get("strategy_name")
                            or sess.get("strategy") or ""),
            "mode": mode,
            "primary": primary,
            "sim": sim_metrics,
            "real": real_metrics,
            "by_session": by_session,
            "timeouts": events_for_sleeve["timeouts"],
            "rejects": events_for_sleeve["rejects"],
            "declines": events_for_sleeve["declines"],
            "blocked": events_for_sleeve["blocked"],
            "failure_reasons": events_for_sleeve["failure_reasons"],
            "slippage": slip_summary,
            "real_quality": quality,
            "unexecuted_legs": events_for_sleeve["unexecuted_legs"],
            "exit_mix": exit_mix,
            "raw_exit_tags": raw_exit_tags,
        })

    rights = rights_close_window(events, trading_day)
    sources["rights"] = "ok" if rights is not None else "missing"

    account = {
        "symbol": str(state.get("symbol") or symbol),
        "execution_mode": str(state.get("execution_mode") or execution_mode or ""),
        "net_qty": state.get("current_real_net_qty") if state else None,
        "guard_halted": state.get("guard_halted") if state else None,
        "guard_paused": state.get("guard_paused") if state else None,
        "pending_target_net": state.get("pending_target_net") if state else None,
        "fill_pending": guard.get("fill_pending") if state else None,
        "broker_fills": len(fills_deduped),
        "rights": {
            "realized_pnl": rights.get("realized_pnl") if rights else None,
            "fee": rights.get("fee") if rights else None,
            "tax": rights.get("tax") if rights else None,
            "equity": rights.get("equity") if rights else None,
            "oi_net": rights.get("oi_net") if rights else None,
            "read_at": rights.get("read_at") if rights else None,
        },
    }

    status = "incomplete" if reasons else "complete"
    doc = {
        "schema_version": SCHEMA_VERSION,
        "trading_day": trading_day,
        "night_open_date": night_open_date(trading_day),
        "provenance": {
            "generated_at": moment.isoformat(timespec="seconds"),
            "generator": "src.scorecard.build",
            "config": os.path.basename(config_path) if config_path else "",
        },
        "status": status,
        "sources": sources,
        "incomplete_reasons": reasons,
        "sleeves": sleeve_rows,
        "account": account,
        "reconciliation": unavailable_result(reasons=["not_run"]),
    }
    try:
        doc["reconciliation"] = reconcile_day(
            trading_day=trading_day,
            log_dir=log_dir,
            state_dir=state_dir,
            symbol=symbol,
            state=state if isinstance(state, dict) else {},
            orders=grouped,
            events=events,
            event_status=event_status,
            event_skipped=event_skipped,
            now=moment,
        )
    except Exception:
        doc["reconciliation"] = unavailable_result(reasons=["reconcile_error"])
    return doc, fill_rows


def _incomplete_sleeve(sid: str, spec: dict, mode: str) -> dict:
    return {
        "sleeve_id": sid,
        "strategy": str(spec.get("strategy") or spec.get("strategy_name") or ""),
        "mode": mode,
        "primary": "real" if mode == "real" else "sim",
        "sim": _null_metrics(),
        "real": _null_metrics(),
        "by_session": {"DAY": _null_metrics(), "NIGHT": _null_metrics()},
        "timeouts": None,
        "rejects": None,
        "declines": None,
        "blocked": None,
        "failure_reasons": None,
        "slippage": {"pairs": None, "sum": None, "mean": None},
        "real_quality": None,
        "unexecuted_legs": None,
        "exit_mix": None,
        "raw_exit_tags": None,
    }
