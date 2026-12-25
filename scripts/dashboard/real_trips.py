"""Completed real round trips for 實單帳本.

Coordinator era: replay the full ``net_orders.jsonl`` (already grouped
into one row per broker order) on the account net. A trip runs from flat
until the net returns to flat, or through a flip (the flip closes one
trip and opens the next). Scale-in and partial exits stay inside the
open episode; lot-weighted prices are shown only once it closes. An
episode that is still open has no row, and any partial realized P&L on
that episode is omitted until the net is flat again.

Pre-cutover: closed trades in per-bot ``session.json`` files, classified
only by ``real_pnl.classify`` / ``is_real_order``. The cutover instant is
the first coordinator booking in the log, not a hardcoded date. Sleeve
session trades at or after that instant are virtual legs, not account
trades. Duplicate session copies (archives) count once.

Gross P&L is ``(exit - entry) * side * lots * point_value``, with the
point value from ``SYMBOL_CONFIG``. Net subtracts ``real_pnl.trade_cost``:
the account's own fee plus the tax on TMF, the configured
``cost_per_rt_twd`` per lot on a product whose fee was never observed. A missing price is never guessed: the trip shows no P&L.
A matched sleeve leg may supply a deal price only when every priced
matching leg agrees. Estimated or untrusted prices, including pre-#92
ones from ``real_pnl``, are marked estimated.

Each completed trip carries ``strategy``: the sleeve strategy names that
opened, added to, or closed that episode, deduplicated in first-seen
order. Pre-cutover rows use the session (or trade) strategy label. A
missing name is ``""``; the page renders that as ``—``.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta

from scripts.dashboard import real_pnl, snapshot
from scripts.monitor.common import TZ_TPE
from src.market_data.kline_config import SYMBOL_CONFIG
from src.portfolio.models import PortfolioRiskConfig

_COST_RE = re.compile(
    r"(?m)^\s*cost_per_rt_twd\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*(?:#.*)?$")
_WALK_CAP = 4000
_STRATEGY_CAP = 60
_STRATEGY_JOIN_CAP = 200
_CONTRIB_LIST_KEYS = ("contributions", "contributors", "sleeves", "legs")
_LOOKAHEAD_DAYS = 14
_trading_date_memo: dict[tuple, str] = {}
# (base_dir, boundary, point_value, cost_rt, session stats) -> (trips, meta)
_pre_cutover_cache: dict[tuple, tuple[tuple[dict, ...], dict]] = {}
_PRE_CUTOVER_CACHE_CAP = 32


def point_value_for(symbol: str) -> int | None:
    cfg = SYMBOL_CONFIG.get(str(symbol or "").strip())
    if not isinstance(cfg, dict):
        return None
    pv = cfg.get("pv")
    return int(pv) if isinstance(pv, int) and pv > 0 else None


def cost_per_rt_twd(base_dir: str) -> float:
    """Configured round-trip cost from the install's ``portfolio.yaml``.

    Missing or unreadable file: the same default ``PortfolioRiskConfig``
    uses. Dashboard stays stdlib-friendly: one key, no YAML import here
    (``server`` already loads settings.yaml with PyYAML when present).
    """
    install = os.path.dirname(os.path.dirname(os.path.abspath(base_dir)))
    path = os.path.join(install, "portfolio.yaml")
    try:
        from scripts.dashboard import fileio
        text = fileio.read_text(path)
    except OSError:
        text = None
    if text:
        try:
            import yaml
            data = yaml.safe_load(text)
        except Exception:  # noqa: BLE001 — fall back to the key scan
            data = None
        if isinstance(data, dict):
            risk = data.get("risk") if isinstance(data.get("risk"), dict) else {}
            raw = risk.get("cost_per_rt_twd")
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw >= 0:
                return float(raw)
        hit = _COST_RE.search(text)
        if hit:
            try:
                value = float(hit.group(1))
            except ValueError:
                value = -1.0
            if value >= 0:
                return value
    return float(PortfolioRiskConfig.cost_per_rt_twd)


def _parse_when(text) -> datetime | None:
    if not isinstance(text, str) or not text.strip():
        return None
    raw = text.strip().replace("/", "-").replace("T", " ")
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16)):
        try:
            return datetime.strptime(raw[:n], fmt).replace(tzinfo=TZ_TPE)
        except ValueError:
            continue
    return snapshot.parse_tpe(text)


def _as_tpe(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_TPE)
    return dt.astimezone(TZ_TPE)


def _first_open_after(night_open, is_closed) -> str | None:
    for ahead in range(1, _LOOKAHEAD_DAYS + 1):
        day = night_open + timedelta(days=ahead)
        if not is_closed(day):
            return day.isoformat()
    return None


def _weekend_closed(day) -> bool:
    return day.weekday() >= 5


def _fallback_trading_date(dt: datetime) -> str:
    """Weekend-only TAIFEX date when the session calendar cannot be read."""
    anchor = dt.date() if dt.hour >= 15 else dt.date() - timedelta(days=1)
    found = _first_open_after(anchor, _weekend_closed)
    return found if found is not None else (anchor + timedelta(days=1)).isoformat()


def taifex_trading_date(dt: datetime) -> str:
    """TAIFEX trading date (``YYYY-MM-DD``) for a TPE datetime.

    A night session belongs to the next open day, so Friday night and the
    following Monday day session share Monday's label. Uses
    ``snapshot.trading_day_start`` (TAIFEX-holiday-aware via
    ``latest_night_session``) and ``_is_closed_day``. Memoized by
    ``(date, hour >= 15)``. If the calendar is unavailable, the first
    non-weekend date strictly after the 15:00 open-date arithmetic.
    """
    dt = _as_tpe(dt)
    key = (dt.date(), dt.hour >= 15)
    cached = _trading_date_memo.get(key)
    if cached is not None:
        return cached
    try:
        start = snapshot.trading_day_start(dt)
        if start.hour != 15:
            raise RuntimeError("session calendar unavailable")
        from src.regime.switch_logic import _is_closed_day
        found = _first_open_after(start.date(), _is_closed_day)
        if found is None:
            raise RuntimeError("no open day in lookahead")
        result = found
    except Exception:  # noqa: BLE001 — a broken calendar must not break the page
        result = _fallback_trading_date(dt)
    _trading_date_memo[key] = result
    return result


def _day_key(text: str) -> str:
    when = _parse_when(text)
    return taifex_trading_date(when) if when is not None else ""


def _weighted(notional: float, qty: int) -> float | None:
    if qty <= 0:
        return None
    avg = notional / qty
    return int(avg) if avg == int(avg) else avg


def _as_pnl(value: float) -> int | float:
    return int(value) if value == int(value) else value


def _leg_price(legs: list[dict], effect: str) -> tuple[int | None, bool]:
    """Unambiguous matched-leg deal price, or ``(None, False)``.

    Entry legs price an open, exit legs a close. A flip uses every
    priced leg. One distinct real price is required.
    """
    want = "entry" if effect == "open" else "exit" if effect == "close" else ""
    prices = []
    estimated = False
    for leg in legs:
        if want and leg.get("action") != want:
            continue
        price = leg.get("real_price")
        if not isinstance(price, int) or price <= 0:
            continue
        prices.append(price)
        estimated = estimated or leg.get("estimated") is True
    uniq = set(prices)
    if len(uniq) != 1:
        return None, False
    return prices[0], estimated


def settle_order_price(order: dict, legs: list[dict]) -> dict:
    """Copy of ``order`` with a P&L price. Log price wins; else one leg price."""
    out = dict(order)
    price = order.get("price")
    if isinstance(price, (int, float)) and not isinstance(price, bool) and price > 0:
        out["pnl_price"] = price
        out["pnl_estimated"] = order.get("estimated") is True
        out["pnl_price_source"] = order.get("price_source") or ""
        return out
    recovered, est = _leg_price(legs, order.get("effect") or "")
    if recovered:
        out["pnl_price"] = recovered
        out["pnl_estimated"] = est
        out["pnl_price_source"] = "leg"
        return out
    out["pnl_price"] = None
    out["pnl_estimated"] = False
    out["pnl_price_source"] = ""
    return out


def _moved_qty(order: dict) -> int:
    filled = order.get("filled") or 0
    if isinstance(filled, int) and filled > 0:
        return filled
    qty = order.get("qty") or 0
    return qty if isinstance(qty, int) and qty > 0 else 0


def _is_paper(order: dict) -> bool:
    mode = str(order.get("execution_mode") or "").strip().lower()
    source = str(order.get("price_source") or "").strip().lower()
    return mode == "paper" or source == "paper"


def clean_strategy(value) -> str:
    """Redacted strategy label, or "" when missing. Never a filename."""
    if value is None or isinstance(value, bool):
        return ""
    text = snapshot.redact_line(str(value).strip())[:_STRATEGY_CAP]
    if not text or text.lower() in ("null", "undefined", "none"):
        return ""
    if text.endswith(".json") or "/" in text or "\\" in text:
        return ""
    return text


def join_strategies(names: list[str]) -> str:
    seen: list[str] = []
    for name in names:
        label = clean_strategy(name)
        if label and label not in seen:
            seen.append(label)
    return ", ".join(seen)[:_STRATEGY_JOIN_CAP]


def _contrib_row_active(row: dict) -> bool:
    mode = str(row.get("execution_mode") or "").strip().lower()
    if mode == "paper" or row.get("session_gated") is True:
        return False
    raw = row.get("raw_position")
    weight = row.get("effective_weight")
    if raw in (0, 0.0) and weight in (None, 0, 0.0):
        return False
    return True


def _contrib_item(strategy, sleeve) -> dict | None:
    name = str(strategy or "").strip()
    sid = str(sleeve or "").strip()
    if not name and not sid:
        return None
    return {"strategy": name, "sleeve": sid}


def contrib_from_record(rec: dict) -> list[dict]:
    """Strategy/sleeve names stamped on a ``net_orders.jsonl`` record.

    Live coordinator logs currently omit these fields; ``plan_summary`` is
    kept on the intent and not written. When a record does carry
    ``contributions`` / ``contributors`` / sleeve rows, those names are the
    fallback if no sleeve leg matched the order seq.
    """
    if not isinstance(rec, dict):
        return []
    out: list[dict] = []

    def add(strategy, sleeve, row=None):
        if isinstance(row, dict) and not _contrib_row_active(row):
            return
        item = _contrib_item(strategy, sleeve)
        if item is not None:
            out.append(item)

    add(rec.get("strategy_name") or rec.get("strategy"),
        rec.get("sleeve_id") or rec.get("sleeve"))
    blobs = [rec]
    plan = rec.get("plan_summary")
    if isinstance(plan, dict):
        blobs.append(plan)
    for blob in blobs:
        for key in _CONTRIB_LIST_KEYS:
            rows = blob.get(key)
            if isinstance(rows, dict):
                converted = []
                for sid, value in rows.items():
                    if isinstance(value, dict):
                        converted.append(dict(value, sleeve_id=value.get("sleeve_id") or sid))
                    else:
                        converted.append({"sleeve_id": sid, "strategy_name": value})
                rows = converted
            if not isinstance(rows, list):
                continue
            for row in rows:
                if isinstance(row, str):
                    add(row, "")
                elif isinstance(row, dict):
                    add(row.get("strategy_name") or row.get("strategy"),
                        row.get("sleeve_id") or row.get("sleeve"), row)
    return out


def _leg_strategy_names(legs: list[dict], actions: set[str] | None = None) -> list[str]:
    names = []
    for leg in legs:
        if actions and leg.get("action") not in actions:
            continue
        name = clean_strategy(leg.get("strategy"))
        if name:
            names.append(name)
    return names


def order_strategy_names(
    order: dict,
    legs: dict[str, list[dict]],
    sleeve_strategies: dict[str, str] | None = None,
    *,
    actions: set[str] | None = None,
) -> list[str]:
    """Names that triggered this order: matched legs, else log contributors."""
    seq = str(order.get("seq") or "").strip()
    matched = legs.get(seq, []) if seq else []
    names = _leg_strategy_names(matched, actions)
    if names:
        return names
    mapping = sleeve_strategies or {}
    for item in order.get("_contrib") or []:
        if not isinstance(item, dict):
            continue
        name = clean_strategy(item.get("strategy"))
        if not name:
            name = clean_strategy(mapping.get(str(item.get("sleeve") or "").strip()))
        if name:
            names.append(name)
    return names


class _Episode:
    def __init__(self, side: int):
        self.side = side
        self.strategies: list[str] = []
        self.entry_time = ""
        self.exit_time = ""
        self.entry_qty = 0
        self.exit_qty = 0
        self.entry_notional = 0.0
        self.exit_notional = 0.0
        self.entry_missing = False
        self.exit_missing = False
        self.estimated = False
        self.partial_exit = False

    def add_strategies(self, names: list[str]) -> None:
        for name in names:
            label = clean_strategy(name)
            if label and label not in self.strategies:
                self.strategies.append(label)

    def add_entry(self, qty: int, price: float | None, estimated: bool, when: str) -> None:
        if not self.entry_time:
            self.entry_time = when
        self.entry_qty += qty
        if price is None or price <= 0:
            self.entry_missing = True
        else:
            self.entry_notional += price * qty
        self.estimated = self.estimated or estimated

    def add_exit(self, qty: int, price: float | None, estimated: bool, when: str) -> None:
        self.exit_time = when
        self.exit_qty += qty
        if price is None or price <= 0:
            self.exit_missing = True
        else:
            self.exit_notional += price * qty
        self.estimated = self.estimated or estimated
        self.partial_exit = True


def _close_row(ep: _Episode, point_value: int | None, cost_rt: float) -> dict:
    lots = ep.exit_qty if ep.exit_qty else ep.entry_qty
    missing = (ep.entry_missing or ep.exit_missing or ep.entry_qty <= 0
               or ep.exit_qty <= 0 or ep.entry_qty != ep.exit_qty
               or point_value is None)
    entry = None if ep.entry_missing else _weighted(ep.entry_notional, ep.entry_qty)
    exit_ = None if ep.exit_missing else _weighted(ep.exit_notional, ep.exit_qty)
    if entry is None or exit_ is None:
        missing = True
    gross = None
    net = None
    if (not missing and point_value is not None
            and ep.entry_qty > 0 and ep.exit_qty > 0):
        # Unrounded notionals: rounding the averages first turns
        # 1@39000 + 1@39001 closed at 39010 into +200 instead of +190.
        # lots == entry_qty == exit_qty, so this is the unrounded average
        # difference times lots, without dividing first.
        gross = _as_pnl((ep.exit_notional - ep.entry_notional) * ep.side * point_value)
        net = gross - real_pnl.trade_cost(point_value, entry, exit_, lots, cost_rt)
    result = ""
    if gross is not None:
        result = "win" if gross > 0 else "loss" if gross < 0 else "flat"
    side = "LONG" if ep.side > 0 else "SHORT"
    return {
        "entry_time": ep.entry_time,
        "exit_time": ep.exit_time,
        "entry_price": entry,
        "exit_price": exit_,
        "side": side,
        "lots": lots,
        "gross_pnl": gross,
        "net_pnl": None if net is None else round(net, 2),
        "result": result,
        "estimated": bool(ep.estimated) and not missing,
        "missing": missing,
        "strategy": join_strategies(ep.strategies),
        "trading_day": _day_key(ep.exit_time),
        "era": "coordinator",
    }


def pair_coordinator_trips(
    orders: list[dict],
    *,
    point_value: int | None,
    cost_rt: float,
    legs: dict[str, list[dict]] | None = None,
    sleeve_strategies: dict[str, str] | None = None,
) -> tuple[list[dict], dict | None]:
    """``(completed trips oldest first, open episode or None)``."""
    trips: list[dict] = []
    pos = 0
    started = False
    ep: _Episode | None = None
    leg_map = legs or {}
    names_for = sleeve_strategies or {}
    for order in orders:
        if _is_paper(order):
            continue
        side_txt = order.get("side")
        if side_txt not in ("BUY", "SELL"):
            continue
        qty = _moved_qty(order)
        if qty <= 0:
            continue
        net_from = order.get("net_from")
        if not started:
            started = True
            if isinstance(net_from, int) and net_from != 0:
                pos = net_from
                ep = _Episode(1 if pos > 0 else -1)
                ep.add_entry(abs(pos), None, False, "")
        elif isinstance(net_from, int) and net_from != pos:
            # A skipped booking: trust the log's before-net. Unknown lots
            # are missing entries, never a zero price.
            if pos == 0 and net_from != 0:
                pos = net_from
                ep = _Episode(1 if pos > 0 else -1)
                ep.add_entry(abs(pos), None, False, "")
            elif pos != 0 and net_from == 0:
                pos = 0
                ep = None
            else:
                pos = net_from
                if ep is None and pos != 0:
                    ep = _Episode(1 if pos > 0 else -1)
                    ep.add_entry(abs(pos), None, False, "")
        delta = qty if side_txt == "BUY" else -qty
        price = order.get("pnl_price")
        estimated = order.get("pnl_estimated") is True
        when = str(order.get("time") or "")
        remaining = delta
        opened_by_flip = False
        while remaining != 0:
            if pos == 0:
                ep = _Episode(1 if remaining > 0 else -1)
                take = abs(remaining)
                ep.add_entry(take, price, estimated, when)
                ep.add_strategies(order_strategy_names(
                    order, leg_map, names_for,
                    actions={"entry"} if opened_by_flip else None))
                pos += take if remaining > 0 else -take
                remaining = 0
                continue
            same = (pos > 0 and remaining > 0) or (pos < 0 and remaining < 0)
            if same:
                if ep is None:
                    ep = _Episode(1 if pos > 0 else -1)
                    ep.add_entry(abs(pos), None, False, "")
                take = abs(remaining)
                ep.add_entry(take, price, estimated, when)
                ep.add_strategies(order_strategy_names(order, leg_map, names_for))
                pos += take if remaining > 0 else -take
                remaining = 0
                continue
            # Reducing or flipping.
            if ep is None:
                ep = _Episode(1 if pos > 0 else -1)
                ep.add_entry(abs(pos), None, False, "")
            close_qty = min(abs(pos), abs(remaining))
            flipping = abs(remaining) > abs(pos)
            ep.add_strategies(order_strategy_names(
                order, leg_map, names_for,
                actions={"exit"} if flipping else None))
            ep.add_exit(close_qty, price, estimated, when)
            pos += close_qty if remaining > 0 else -close_qty
            remaining += close_qty if remaining < 0 else -close_qty
            if pos == 0:
                trips.append(_close_row(ep, point_value, cost_rt))
                ep = None
                opened_by_flip = remaining != 0
    open_ep = None
    if ep is not None and pos != 0:
        open_ep = {
            "side": "LONG" if ep.side > 0 else "SHORT",
            "lots": abs(pos),
            "partial_exit": ep.partial_exit,
            "entry_time": ep.entry_time,
        }
    return trips, open_ep


def coordinator_boundary(orders: list[dict]) -> datetime | None:
    times = []
    for order in orders:
        if _is_paper(order):
            continue
        when = _parse_when(order.get("time"))
        if when is not None:
            times.append(when)
    return min(times) if times else None


def _session_fingerprint(bot_name: str, strategy: str, trade: dict) -> tuple:
    return (
        str(bot_name or ""),
        str(strategy or ""),
        str(trade.get("side") or "").upper(),
        str(trade.get("qty") or 1),
        str(trade.get("entry_dt") or "")[:16],
        str(trade.get("exit_dt") or "")[:16],
        str(trade.get("entry_price") or ""),
        str(trade.get("exit_price") or ""),
        str(trade.get("real_entry_price") or ""),
        str(trade.get("real_exit_price") or ""),
        str(trade.get("entry_order_seq") or ""),
        str(trade.get("exit_order_seq") or ""),
    )


def _session_dirs(base_dir: str) -> list[str]:
    """Bot dirs under ``data/live`` and sibling folders of ``data/``."""
    live = os.path.abspath(os.path.normpath(base_dir))
    roots = [live]
    data_root = os.path.dirname(live)
    if os.path.isdir(data_root):
        roots.append(data_root)
    found: list[str] = []
    seen = set()
    walked = 0
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            walked += 1
            if walked > _WALK_CAP:
                dirnames[:] = []
                break
            dirnames[:] = [n for n in dirnames
                           if n not in (".git", "__pycache__", "portfolio_state")]
            if "session.json" not in filenames:
                continue
            key = os.path.normcase(os.path.abspath(dirpath))
            if key in seen:
                continue
            seen.add(key)
            found.append(dirpath)
    found.sort()
    return found


def _seq_set(orders: list[dict]) -> set[str]:
    return {str(o.get("seq") or "").strip() for o in orders if str(o.get("seq") or "").strip()}


def session_stat_signature(base_dir: str) -> tuple[tuple[str, int, int], ...]:
    """``(path, mtime_ns, size)`` for every discovered ``session.json``."""
    rows = []
    for dirpath in _session_dirs(base_dir):
        path = os.path.join(dirpath, "session.json")
        try:
            st = os.stat(path)
            rows.append((path, st.st_mtime_ns, st.st_size))
        except OSError:
            rows.append((path, -1, -1))
    return tuple(rows)


def _copy_pre_cutover(trips, meta) -> tuple[list[dict], dict]:
    return [dict(row) for row in trips], dict(meta)


def pre_cutover_trips(
    base_dir: str,
    orders: list[dict],
    *,
    point_value: int | None,
    cost_rt: float,
    boundary: datetime | None,
) -> tuple[list[dict], dict]:
    """Real closed session trades that ended before the coordinator log."""
    key = (
        os.path.abspath(os.path.normpath(base_dir)),
        boundary,
        point_value,
        cost_rt,
        session_stat_signature(base_dir),
    )
    hit = _pre_cutover_cache.get(key)
    if hit is not None:
        return _copy_pre_cutover(*hit)
    trips, meta = _build_pre_cutover_trips(
        base_dir, orders, point_value=point_value, cost_rt=cost_rt,
        boundary=boundary)
    if len(_pre_cutover_cache) >= _PRE_CUTOVER_CACHE_CAP:
        _pre_cutover_cache.clear()
    _pre_cutover_cache[key] = (tuple(dict(row) for row in trips), dict(meta))
    return _copy_pre_cutover(trips, meta)


def _build_pre_cutover_trips(
    base_dir: str,
    orders: list[dict],
    *,
    point_value: int | None,
    cost_rt: float,
    boundary: datetime | None,
) -> tuple[list[dict], dict]:
    seqs = _seq_set(orders)
    dirs = _session_dirs(base_dir)
    trips: list[dict] = []
    seen_fp: set[tuple] = set()
    dupes = 0
    scanned = 0
    skipped_after = 0
    for path in dirs:
        sess = snapshot.read_session(path)
        if not sess:
            continue
        scanned += 1
        broker = sess.get("broker") if isinstance(sess.get("broker"), dict) else {}
        trades = broker.get("trades") if isinstance(broker.get("trades"), list) else []
        bot_name = str(sess.get("bot_name") or os.path.basename(path))
        strategy = str(sess.get("strategy") or "")
        label = clean_strategy(snapshot._strategy_label(sess) or strategy)
        for trade in trades:
            if not isinstance(trade, dict):
                continue
            classified = real_pnl.classify(trade, point_value or 0)
            status = classified.get("status") or ""
            if not status:
                continue
            exit_dt = _parse_when(trade.get("exit_dt"))
            entry_seq = str(trade.get("entry_order_seq") or "").strip()
            exit_seq = str(trade.get("exit_order_seq") or "").strip()
            if (entry_seq and entry_seq in seqs) or (exit_seq and exit_seq in seqs):
                skipped_after += 1
                continue
            if boundary is not None and (exit_dt is None or exit_dt >= boundary):
                skipped_after += 1
                continue
            fp = _session_fingerprint(bot_name, strategy, trade)
            if fp in seen_fp:
                dupes += 1
                continue
            seen_fp.add(fp)
            own = clean_strategy(trade.get("strategy"))
            trips.append(_session_row(
                trade, classified, own or label, point_value, cost_rt))
    trips.sort(key=lambda r: (r.get("exit_time") or "", r.get("entry_time") or ""))
    meta = {
        "sessions_scanned": scanned,
        "duplicates_dropped": dupes,
        "session_trades_after_cutover_skipped": skipped_after,
        "pre_cutover_trips": len(trips),
    }
    return trips, meta


def _effective_session_prices(trade: dict) -> tuple[int | None, int | None]:
    """The prices ``real_pnl.classify`` uses for P&L.

    Confirmed pre-#92 real prices are replaced, then a missing side falls
    back to the simulated price. Display must match that, or a row can
    show 41 → 133 while gross P&L was computed from the sim fills.
    """
    sim_entry = real_pnl._int(trade.get("entry_price"))
    sim_exit = real_pnl._int(trade.get("exit_price"))
    real_entry = real_pnl._int(trade.get("real_entry_price"))
    real_exit = real_pnl._int(trade.get("real_exit_price"))
    confirmed = str(trade.get("source") or "") == "real"
    if real_entry:
        why = real_pnl._price_check(
            real_entry, sim_entry,
            real_pnl._parse(trade.get("real_entry_dt")) or real_pnl._parse(trade.get("entry_dt")))
        if why == real_pnl.PRE_92 and confirmed:
            real_entry = 0
    if real_exit:
        why = real_pnl._price_check(
            real_exit, sim_exit,
            real_pnl._parse(trade.get("real_exit_dt")) or real_pnl._parse(trade.get("exit_dt")))
        if why == real_pnl.PRE_92 and confirmed:
            real_exit = 0
    entry = real_entry or sim_entry or None
    exit_ = real_exit or sim_exit or None
    return entry, exit_


def _session_row(trade: dict, classified: dict, strategy: str,
                 point_value: int | None, cost_rt: float) -> dict:
    status = classified.get("status") or ""
    side = str(trade.get("side") or "").upper()
    if side not in ("LONG", "SHORT"):
        side = ""
    qty = trade.get("qty")
    try:
        lots = int(qty) if qty not in (None, "") else 1
    except (TypeError, ValueError):
        lots = 1
    if lots <= 0:
        lots = 1
    real_entry = real_pnl._int(trade.get("real_entry_price"))
    real_exit = real_pnl._int(trade.get("real_exit_price"))
    sim_entry = real_pnl._int(trade.get("entry_price"))
    sim_exit = real_pnl._int(trade.get("exit_price"))
    missing = status in ("missing", "unreliable") or classified.get("real_pnl") is None
    estimated = status == "estimated"
    entry = exit_ = None
    if status in ("real", "estimated"):
        entry, exit_ = _effective_session_prices(trade)
        if status == "estimated" and (not real_entry or not real_exit):
            estimated = True
    gross = classified.get("real_pnl") if not missing else None
    if gross is not None and point_value is None:
        gross = None
        missing = True
    net = None if gross is None else round(
        gross - real_pnl.trade_cost(point_value, entry, exit_, lots, cost_rt), 2)
    result = ""
    if gross is not None:
        result = "win" if gross > 0 else "loss" if gross < 0 else "flat"
    exit_time = str(trade.get("exit_dt") or "")[:19]
    return {
        "entry_time": str(trade.get("entry_dt") or "")[:19],
        "exit_time": exit_time,
        "entry_price": entry,
        "exit_price": exit_,
        "side": side,
        "lots": lots,
        "gross_pnl": gross,
        "net_pnl": net,
        "result": result,
        "estimated": estimated and not missing,
        "missing": missing,
        "strategy": clean_strategy(strategy),
        "trading_day": _day_key(exit_time),
        "era": "pre_cutover",
        "price_status": status,
    }


def _bucket(rows: list[dict]) -> dict:
    counted = [r for r in rows if r.get("gross_pnl") is not None]
    return {
        "gross_pnl": sum(r["gross_pnl"] for r in counted),
        "net_pnl": round(sum(r["net_pnl"] or 0 for r in counted), 2),
        "trades": len(counted),
        "wins": sum(1 for r in counted if r.get("result") == "win"),
        "losses": sum(1 for r in counted if r.get("result") == "loss"),
        "missing": sum(1 for r in rows if r.get("missing")),
        "estimated": sum(1 for r in counted if r.get("estimated")),
        "trips": len(rows),
    }


def _night_of(day: str) -> str:
    """Open date of the night session that starts trading date ``day``."""
    when = _parse_when(day + " 08:45")
    if when is None:
        return ""
    start = snapshot.trading_day_start(when)
    return start.strftime("%Y-%m-%d") if start.hour == 15 else ""


def summarize_trips(trips: list[dict], now: datetime) -> dict:
    """Totals per trading day, for the whole history, and for the one
    session the page leads with (``snapshot.session_start``)."""
    today_key = taifex_trading_date(now)
    by_day: dict[str, list[dict]] = {}
    for row in trips:
        key = row.get("trading_day") or ""
        by_day.setdefault(key, []).append(row)
    days = []
    for key in sorted(by_day, reverse=True):
        bucket = _bucket(by_day[key])
        bucket["trading_day"] = key
        bucket["today"] = key == today_key
        bucket["night"] = _night_of(key)
        days.append(bucket)
    today_rows = by_day.get(today_key, [])
    today = _bucket(today_rows)
    today["trading_day"] = today_key
    period = _bucket(trips)
    start = snapshot.session_start(now)
    session = _bucket([r for r in trips if (at := _parse_when(r.get("exit_time"))) is not None
                       and _as_tpe(at) >= start])
    return {"today": today, "session": session, "current_night": _night_of(today_key),
            "days": days, "period": period,
            "trading_day_key": today_key,
            "current_trading_day": today_key}


def build_trips(
    base_dir: str,
    orders: list[dict],
    legs: dict[str, list[dict]],
    *,
    symbol: str,
    now: datetime,
    sleeve_strategies: dict[str, str] | None = None,
) -> dict:
    pv = point_value_for(symbol)
    cost = cost_per_rt_twd(base_dir)
    settled = []
    for order in orders:
        matched = legs.get(order.get("seq") or "", []) if order.get("seq") else []
        settled.append(settle_order_price(order, matched))
    coord, open_ep = pair_coordinator_trips(
        settled, point_value=pv, cost_rt=cost, legs=legs,
        sleeve_strategies=sleeve_strategies)
    boundary = coordinator_boundary(orders)
    pre, pre_meta = pre_cutover_trips(
        base_dir, orders, point_value=pv, cost_rt=cost, boundary=boundary)
    trips = pre + coord
    trips.sort(key=lambda r: (r.get("exit_time") or "", r.get("entry_time") or ""))
    summary = summarize_trips(trips, now)
    notes = ["open_episode_omitted", "pre_cutover_sessions_only"]
    if pre_meta["pre_cutover_trips"] == 0:
        notes.append("no_pre_cutover_recovered")
    if any(t.get("missing") for t in trips):
        notes.append("missing_excluded")
    history = {
        "coordinator_from": (boundary.strftime("%Y-%m-%d %H:%M:%S")
                             if boundary is not None else ""),
        "coordinator_trips": len(coord),
        "notes": notes,
        **pre_meta,
    }
    return {
        "trips": list(reversed(trips)),
        "open_episode": open_ep,
        "point_value": pv,
        "cost_per_rt_twd": cost,
        "pnl_basis": "gross",
        **summary,
        "history": history,
        "_settled_orders": settled,
    }
