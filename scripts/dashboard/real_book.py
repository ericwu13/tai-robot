"""實單帳本: what the portfolio coordinator's ONE broker account did.

Since 2026-12-07 the live fleet is a PortfolioCoordinator: every sleeve
under ``data/live/TMF00_<sleeve>`` trades a virtual position and the
coordinator sends one net order for the whole book. The fleet table shows
sleeve trades, so a net order that closed one sleeve's position for
another sleeve's entry looks wrong there. This view shows the account side.

Sources (written by ``src/portfolio/coordinator.py``, read here only):

- ``portfolio_state.json`` (``persist_state``): ``current_real_net_qty``,
  ``avg_real_entry_price``, ``guard_halted`` / ``guard_paused`` /
  ``guard_reason``, ``broker_loss_today`` + ``broker_loss_day_key``,
  ``pending_target_net``, and the coordinator's startup
  ``app_version`` / ``git_commit`` / ``started_at`` and the login's
  ``capital_api_version`` (empty on an older file that lacks those
  keys). Located and read the way ``src.utils.sleeve_book``
  already does for the sleeve rows (same candidates, same stat-keyed
  cache, share-all open, closed before returning), so this view adds no
  open of that file. Zero or more than one state file: not available.
- ``net_orders.jsonl`` beside it (``_append_net_order_log``): one line per
  booking. A partial fill books twice under one ``seq_no``; an
  ``event: late_fill`` line carries the deal price for a booking first
  logged at an estimate. The whole file is read through
  ``fileio.open_shared`` and only when the file's size or mtime changed.
  A torn last line and malformed lines are skipped. Completed round-trip
  P&L is built from that full log plus pre-cutover real session trades
  (``real_trips``).

Each order joins to sleeve trades by seq: closed trades carry
``entry_order_seq`` / ``exit_order_seq`` (#432), the open position carries
``broker.entry_order_seq`` / ``pending_exit_order_seq``. Sessions come from
``snapshot.read_session`` (stat-cached), only for the sleeves the state
file lists. A leg is 對沖 (``hedge``) when its own action is the opposite
of what the order did to the account: a sleeve ENTRY on an order that
reduced |net|, or a sleeve EXIT on an order that increased it. An order
that flips the sign does both, so it is not flagged. Free text (``reason``,
``guard_reason``, seq) passes ``snapshot.redact_line``.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta

from scripts.dashboard import fileio, real_trips, snapshot
from src.live.trading_guard import trading_day_key
from src.utils.sleeve_book import BookCache, _qty, _shown_avg

STATE_NAME = "portfolio_state.json"      # coordinator.STATE_FILENAME
ORDERS_NAME = "net_orders.jsonl"         # coordinator.NET_ORDERS_FILENAME
_TEXT_CAP = 200
BOOK_RANGES = ("today", "7d", "30d", "all")
HTTP_DEFAULT_RANGE = "7d"
ALL_PAGE_LIMIT = 50

# path key -> (st_mtime_ns, st_size, parsed records, skipped lines)
_orders_cache: dict[str, tuple[int, int, list[dict], int]] = {}
# signature -> full unfiltered book (range slicing happens per request)
_full_book_cache: dict[tuple, dict] = {}
_FULL_BOOK_CACHE_CAP = 8


def _state_candidates(base_dir: str) -> list[str]:
    """Where ``sleeve_book`` looks from a sleeve dir under ``base_dir``."""
    live = os.path.abspath(os.path.normpath(base_dir))
    out = [os.path.join(live, STATE_NAME)]
    for root in (live, os.path.dirname(live)):
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for name in names:
            child = os.path.join(root, name)
            if os.path.isdir(child):
                out.append(os.path.join(child, STATE_NAME))
    seen, unique = set(), []
    for path in out:
        key = os.path.normcase(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def find_state(base_dir: str, book: BookCache | None = None) -> tuple[str, str, dict | None]:
    """``(status, path, data)``: ``ok``, ``missing`` or ``ambiguous``."""
    cache = book if isinstance(book, BookCache) else BookCache()
    found = []
    for path in _state_candidates(base_dir):
        data = cache.read(path)
        if (isinstance(data, dict) and isinstance(data.get("symbol"), str)
                and isinstance(data.get("sleeves"), list)):
            found.append((path, data))
    if not found:
        return "missing", "", None
    if len(found) > 1:
        return "ambiguous", "", None
    return "ok", found[0][0], found[0][1]


def _load_all(path: str) -> tuple[list[dict], int] | None:
    """Every JSON object in the log, plus a count of skipped lines.

    None when unreadable. A last line with no newline is still being
    appended and is dropped.
    """
    try:
        with fileio.open_shared(path) as f:
            raw = f.read()
    except OSError:
        return None
    if not raw:
        return [], 0
    lines = raw.split(b"\n")
    skipped = 0
    if not raw.endswith(b"\n"):
        lines.pop()
        skipped += 1
    out = []
    for line in lines:
        if not line.strip():
            continue
        try:
            rec = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            skipped += 1
            continue
        if isinstance(rec, dict):
            out.append(rec)
        else:
            skipped += 1
    return out, skipped


def read_orders(path: str) -> list[dict]:
    """Full ``net_orders.jsonl``, re-read only when its stat changed.

    The coordinator appends with a plain ``open(..., "a")``; a share-delete
    read never blocks it, and the stat check keeps quiet polls from
    opening the file at all.
    """
    key = os.path.normcase(os.path.abspath(path))
    try:
        st = os.stat(path)
    except OSError:
        _orders_cache.pop(key, None)
        return []
    hit = _orders_cache.get(key)
    if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    loaded = _load_all(path)
    if loaded is None:
        return hit[2] if hit else []
    recs, skipped = loaded
    _orders_cache[key] = (st.st_mtime_ns, st.st_size, recs, skipped)
    return recs


def skipped_order_lines(path: str) -> int:
    key = os.path.normcase(os.path.abspath(path))
    hit = _orders_cache.get(key)
    return hit[3] if hit else 0


def _int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return int(value)
        except (OverflowError, ValueError):
            return None
    return None


def _text(value) -> str:
    return snapshot.redact_line(str(value or ""))[:_TEXT_CAP]


def _when(rec: dict) -> str:
    """``YYYY-MM-DD HH:MM:SS`` TPE: the fill time, else the intent time."""
    for key in ("fill_time", "ts"):
        text = rec.get(key)
        if isinstance(text, str) and text.strip():
            return text.strip().replace("T", " ")[:19]
    return ""


def effect(net_from: int, net_to: int) -> str:
    """What the order did to the account: open, close, flip or ""."""
    if net_from == net_to:
        return ""
    if net_from == 0:
        return "open"
    if net_to == 0:
        return "close"
    if (net_from > 0) != (net_to > 0):
        return "flip"
    return "open" if abs(net_to) > abs(net_from) else "close"


def group_orders(records: list[dict]) -> list[dict]:
    """One row per broker order, oldest first.

    A partial fill's second booking (same seq, same from/to, order not yet
    filled) joins the first. A ``late_fill`` replaces the estimated price
    of its order; one whose order is not in the log is dropped.
    """
    orders: list[dict] = []
    by_seq: dict[str, dict] = {}
    for rec in records:
        seq = str(rec.get("seq_no") or "").strip()
        event = rec.get("event")
        if event == "late_fill":
            order = by_seq.get(seq) if seq else None
            price, qty = _int(rec.get("fill_price")), _int(rec.get("fill_qty"))
            if order is not None and price and price > 0 and qty and qty > 0:
                order["_late"].append((price, qty))
            continue
        if event:
            continue
        net_from = _int(rec.get("current_net_qty"))
        net_to = _int(rec.get("target_net_qty"))
        if net_from is None or net_to is None:
            continue
        price = _int(rec.get("fill_price")) or 0
        fill_qty = _int(rec.get("fill_qty")) or 0
        source = str(rec.get("price_source") or "")
        prev = by_seq.get(seq) if seq else None
        if (prev is not None and prev["net_from"] == net_from
                and prev["net_to"] == net_to and prev["filled"] < prev["qty"]):
            prev["_parts"].append((price, fill_qty, source))
            prev["filled"] += fill_qty
            continue
        side = str(rec.get("buy_sell") or "").upper()
        order = {
            "seq": seq,
            "time": _when(rec),
            "side": side if side in ("BUY", "SELL") else "",
            "qty": _int(rec.get("qty")) or abs(net_to - net_from),
            "filled": fill_qty,
            "net_from": net_from,
            "net_to": net_to,
            "effect": effect(net_from, net_to),
            "reason": _text(rec.get("reason")),
            "execution_mode": str(rec.get("execution_mode") or ""),
            "_parts": [(price, fill_qty, source)],
            "_late": [],
            "_contrib": real_trips.contrib_from_record(rec),
        }
        orders.append(order)
        if seq:
            by_seq[seq] = order
    for order in orders:
        _settle_price(order)
    return orders


def _settle_price(order: dict) -> None:
    parts = order.pop("_parts")
    late = order.pop("_late")
    if late:
        parts = [p for p in parts if p[2] != "estimate"] + [(p, q, "deal") for p, q in late]
    priced = [(p, q) for p, q, _s in parts if p > 0 and q > 0]
    qty = sum(q for _p, q in priced)
    # Keep the lot-weighted fill unrounded. P&L uses this value; the page
    # rounds only when it draws the price.
    if qty:
        avg = sum(p * q for p, q in priced) / qty
        order["price"] = int(avg) if avg == int(avg) else avg
    else:
        order["price"] = None
    sources = {s for p, q, s in parts if p > 0 and q > 0}
    if not sources:
        order["price_source"] = ""
    elif sources == {"deal"}:
        order["price_source"] = "deal"
    elif "paper" in sources and len(sources) == 1:
        order["price_source"] = "paper"
    else:
        order["price_source"] = "estimate"
    order["estimated"] = order["price_source"] == "estimate"


def _sleeve_dirs(base_dir: str, state: dict) -> list[tuple[str, str, str]]:
    """``(dir, sleeve_id, strategy)`` for every sleeve the book lists."""
    symbol = state.get("symbol", "").strip()
    if not symbol or "/" in symbol or "\\" in symbol:
        return []
    out = []
    for row in state.get("sleeves") or []:
        if not isinstance(row, dict) or not isinstance(row.get("sleeve_id"), str):
            continue
        sid = row["sleeve_id"].strip()
        if not sid or "/" in sid or "\\" in sid or sid in (".", ".."):
            continue
        path = os.path.join(base_dir, f"{symbol}_{sid}")
        if os.path.isdir(path):
            name = snapshot.redact_line(str(row.get("strategy_name") or "").strip())[:60]
            out.append((path, sid, name))
    return out


def _leg(bot_id, sid, strategy, action, side, real, sim, dt, *,
         estimated=False, open_=False) -> dict:
    real_i = _int(real)
    return {"bot_id": bot_id, "sleeve": sid, "strategy": strategy,
            "action": action, "side": str(side or "").upper(),
            "real_price": real_i if real_i and real_i > 0 else None,
            "sim_price": _int(sim) or 0, "dt": str(dt or "")[:19],
            "estimated": bool(estimated), "open": open_}


def leg_index(base_dir: str, state: dict) -> dict[str, list[dict]]:
    """seq -> sleeve legs stamped with it."""
    index: dict[str, list[dict]] = {}

    def add(seq, leg):
        key = str(seq or "").strip()
        if key:
            index.setdefault(key, []).append(leg)

    for path, sid, strategy in _sleeve_dirs(base_dir, state):
        bot_id = os.path.basename(path)
        sess = snapshot.read_session(path)
        # State can list a sleeve before its strategy_name is filled in.
        # The session is already read here (stat-cached), so use its label
        # rather than leaving the leg blank.
        if not strategy:
            strategy = snapshot.redact_line(snapshot._strategy_label(sess).strip())[:60]
        broker = sess.get("broker") if isinstance(sess.get("broker"), dict) else {}
        trades = broker.get("trades") if isinstance(broker.get("trades"), list) else []
        for t in trades:
            if not isinstance(t, dict):
                continue
            add(t.get("entry_order_seq"), _leg(
                bot_id, sid, strategy, "entry", t.get("side"),
                t.get("real_entry_price"), t.get("entry_price"), t.get("entry_dt")))
            add(t.get("exit_order_seq"), _leg(
                bot_id, sid, strategy, "exit", t.get("side"),
                t.get("real_exit_price"), t.get("exit_price"), t.get("exit_dt"),
                estimated=t.get("real_exit_estimated") is True))
        if (_int(broker.get("position_size")) or 0) > 0:
            side = broker.get("position_side")
            add(broker.get("entry_order_seq"), _leg(
                bot_id, sid, strategy, "entry", side, broker.get("real_entry_price"),
                broker.get("entry_price"), broker.get("_entry_dt"), open_=True))
            add(broker.get("pending_exit_order_seq"), _leg(
                bot_id, sid, strategy, "exit", side,
                broker.get("pending_real_exit_price"), 0,
                broker.get("pending_real_exit_dt"), open_=True))
    return index


def _hedge(order_effect: str, action: str) -> bool:
    return ((order_effect == "close" and action == "entry")
            or (order_effect == "open" and action == "exit"))


def _account(state: dict, now: datetime) -> dict:
    guard = state.get("trading_guard") if isinstance(state.get("trading_guard"), dict) else {}
    loss = _int(state.get("broker_loss_today"))
    day_key = str(state.get("broker_loss_day_key") or "")
    pending = _int(state.get("pending_target_net"))
    mode = state.get("execution_mode")
    return {
        "symbol": snapshot.redact_line(state.get("symbol", ""))[:16],
        "execution_mode": mode.strip().lower() if isinstance(mode, str) else "",
        "updated_at": str(state.get("updated_at") or "")[:19].replace("T", " "),
        "net_qty": _qty(state.get("current_real_net_qty")),
        "avg_entry": _shown_avg(state),
        "pending_target_net": pending,
        "guard": {"halted": state.get("guard_halted") is True,
                  "paused": state.get("guard_paused") is True,
                  "reason": _text(state.get("guard_reason")),
                  "fill_pending": guard.get("fill_pending") is True},
        "broker_loss_today": loss,
        "broker_loss_day_key": day_key,
        "broker_loss_current": loss is not None and day_key == trading_day_key(now),
        "app_version": _text(state.get("app_version")),
        "git_commit": _text(state.get("git_commit")),
        "started_at": _text(state.get("started_at")),
        "capital_api_version": _text(state.get("capital_api_version")),
    }


def _broker_period(book: dict, now: datetime, last_price=None) -> dict | None:
    """The broker's P&L over the page's own trading day so far.

    ``broker_loss_today`` covers whatever the broker has not cleared yet. Its
    morning reset drops the finished trading day and keeps the night after it
    (inferred: 2026-12-21 and 12-25), so before that reset, and all through a
    holiday, the previous day is still in it. No field says whether the reset
    ran, so take that day out only when doing so lands nearer the page's own
    total. A real mismatch still shows: it is far from both.
    """
    raw, own, day = book.get("broker_loss_today"), book.get("today") or {}, book.get("current_night") or ""
    if not book.get("broker_loss_current") or raw is None or not day:
        return None
    before = datetime.strptime(day + " 14:59", "%Y-%m-%d %H:%M").replace(tzinfo=snapshot.TZ_TPE)
    prev = next((d for d in book.get("days") or []
                 if d["trading_day"] == real_trips.taifex_trading_date(before)), None)
    removed = [0] if prev is None or prev["missing"] else [0, round(prev["net_pnl"])]
    expect, net, avg = own.get("net_pnl") or 0, book.get("net_qty") or 0, book.get("avg_entry")
    if net:
        if not avg or not last_price or not book.get("point_value"):
            return None                      # open P&L unknown: nothing to line up with
        expect += (last_price - avg) * net * book["point_value"]
    if raw == 0 and expect and now.astimezone(snapshot.TZ_TPE).hour == 5:
        return None                          # the reset itself reads zero for some minutes
    cut = min(removed, key=lambda r: abs(raw - r - expect))
    value = raw - cut
    diff = round(value - expect)
    # Not judged: open P&L moves between two reads, a trip has no price, or
    # the broker figure (polled every 30 s) may predate the last fill.
    last = max((snapshot.parse_tpe(o.get("time")) for o in (book.get("orders") or [])[:1]
                if snapshot.parse_tpe(o.get("time"))), default=None)
    judged = not net and not own.get("missing") and (last is None or now - last > timedelta(minutes=2))
    return {"value": value, "raw": raw, "removed": cut, "diff": diff, "open": bool(net),
            "agrees": abs(diff) <= 20 + 4 * (own.get("trades") or 0) if judged else None}


def _parse_int(raw, default: int) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def parse_portfolio_query(query: dict) -> tuple[str, int, int | None]:
    """``(range, offset, limit)`` for ``GET /api/portfolio``.

    Unknown ranges fall back to ``7d``. Negative or non-integer offset
    becomes 0. ``range=all`` defaults to 50 rows; a non-positive limit
    there also becomes 50. Other ranges leave ``limit`` unset unless the
    caller asked for a positive page size.
    """
    raw_range = (query.get("range") or [HTTP_DEFAULT_RANGE])[0]
    book_range = raw_range if raw_range in BOOK_RANGES else HTTP_DEFAULT_RANGE
    offset = _parse_int((query.get("offset") or ["0"])[0], 0)
    if offset < 0:
        offset = 0
    limit_vals = query.get("limit")
    if book_range == "all":
        if not limit_vals:
            limit = ALL_PAGE_LIMIT
        else:
            limit = _parse_int(limit_vals[0], ALL_PAGE_LIMIT)
            if limit <= 0:
                limit = ALL_PAGE_LIMIT
    elif not limit_vals:
        limit = None
    else:
        limit = _parse_int(limit_vals[0], 0)
        if limit <= 0:
            limit = None
    return book_range, offset, limit


def shift_iso_day(iso: str, delta: int) -> str:
    try:
        day = datetime.strptime(iso, "%Y-%m-%d")
    except ValueError:
        return ""
    return (day + timedelta(days=delta)).strftime("%Y-%m-%d")


def book_range_bounds(current: str, book_range: str) -> tuple[str, str] | None:
    """TAIFEX trading-day window matching the page's ``bookRangeBounds``."""
    if book_range == "all" or not current:
        return None
    if book_range == "today":
        return current, current
    start = shift_iso_day(current, -29 if book_range == "30d" else -6)
    return start, current


def _day_in_bounds(day: str, bounds: tuple[str, str] | None) -> bool:
    if bounds is None:
        return True
    start, end = bounds
    return bool(day) and start <= day <= end


def _order_trading_day(row: dict) -> str:
    when = snapshot.parse_tpe(row.get("time"))
    return real_trips.taifex_trading_date(when) if when is not None else ""


def _file_stat(path: str) -> tuple[int, int]:
    try:
        st = os.stat(path)
        return st.st_mtime_ns, st.st_size
    except OSError:
        return 0, 0


def _portfolio_yaml_stat(base_dir: str) -> tuple[int, int]:
    install = os.path.dirname(os.path.dirname(os.path.abspath(base_dir)))
    return _file_stat(os.path.join(install, "portfolio.yaml"))


def _book_revision(orders_path: str, trips_total: int) -> tuple[str, int]:
    """Pagination token: ``net_orders.jsonl`` stat plus all-time trip count.

    Heartbeats rewrite ``session.json`` and ``portfolio_state.json`` without
    changing completed trips, so those files must not move this token.
    """
    orders_mtime, orders_size = _file_stat(orders_path)
    digest = hashlib.sha256()
    digest.update(f"{orders_mtime}:{orders_size}:{int(trips_total)}".encode())
    return digest.hexdigest()[:16], orders_mtime


def _deepcopy_jsonish(value):
    if isinstance(value, dict):
        return {k: _deepcopy_jsonish(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deepcopy_jsonish(v) for v in value]
    return value


def _copy_book(payload: dict) -> dict:
    return _deepcopy_jsonish(payload)


def _page_trips(trips: list[dict], offset: int, limit: int | None) -> tuple[list[dict], bool]:
    if offset < 0:
        offset = 0
    if limit is None:
        return trips[offset:], False
    page = trips[offset:offset + limit]
    return page, offset + len(page) < len(trips)


def apply_book_range(payload: dict, *, book_range: str, offset: int = 0,
                     limit: int | None = None) -> dict:
    """Filter trips/days/orders; keep all-time ``period`` and ``today``."""
    out = _copy_book(payload)
    current = str(out.get("current_trading_day") or out.get("trading_day_key") or "")
    bounds = book_range_bounds(current, book_range)
    trips = [row for row in (out.get("trips") or [])
             if _day_in_bounds(str(row.get("trading_day") or ""), bounds)]
    days = [row for row in (out.get("days") or [])
            if _day_in_bounds(str(row.get("trading_day") or ""), bounds)]
    orders = [row for row in (out.get("orders") or [])
              if _day_in_bounds(_order_trading_day(row), bounds)]
    trips_total = len(trips)
    page, has_more = _page_trips(trips, offset, limit)
    out["trips"] = page
    out["days"] = days
    out["orders"] = orders
    out["range"] = book_range
    out["offset"] = offset
    out["limit"] = limit if limit is not None else trips_total
    out["trips_total"] = trips_total
    out["has_more"] = has_more
    return out


def real_book(now: datetime, base_dir: str, *, book: BookCache | None = None,
              book_range: str | None = None, offset: int = 0,
              limit: int | None = None) -> dict:
    """The 實單帳本 payload. ``available`` is False on a per-bot install.

    ``book_range`` omitted keeps the full history (direct callers / tests).
    The HTTP handler always passes a range; ``7d`` is the page default.
    """
    status, path, state = find_state(base_dir, book)
    if state is None:
        return {"available": False, "status": status}
    orders_path = os.path.join(os.path.dirname(path), ORDERS_NAME)
    sessions = real_trips.session_stat_signature(base_dir)
    day_start = snapshot.trading_day_start(now)
    cache_key = (
        os.path.abspath(os.path.normpath(base_dir)),
        trading_day_key(now),
        real_trips.taifex_trading_date(now),
        day_start.strftime("%Y-%m-%d %H:%M"),
        snapshot.session_start(now).strftime("%Y-%m-%d %H:%M"),
        path,
        _file_stat(path),
        orders_path,
        _file_stat(orders_path),
        sessions,
        _portfolio_yaml_stat(base_dir),
    )
    cached = _full_book_cache.get(cache_key)
    if cached is None:
        cached = _build_full_book(
            now, base_dir, status, path, state, orders_path, day_start, sessions)
        if len(_full_book_cache) >= _FULL_BOOK_CACHE_CAP:
            _full_book_cache.clear()
        _full_book_cache[cache_key] = cached
    payload = _copy_book(cached)
    last_price = None
    if payload.get("net_qty"):
        closes = [snapshot.last_bar(d) for d, _sid, _name in _sleeve_dirs(base_dir, state)]
        last_price = max((c for c in closes if c[0]), default=(None, None), key=lambda c: c[0])[1]
    payload["broker_period"] = _broker_period(payload, now, last_price)
    if book_range is None:
        return payload
    effective = book_range if book_range in BOOK_RANGES else HTTP_DEFAULT_RANGE
    try:
        offset_n = int(offset or 0)
    except (TypeError, ValueError):
        offset_n = 0
    if offset_n < 0:
        offset_n = 0
    if effective == "all" and limit is None:
        limit = ALL_PAGE_LIMIT
    elif limit is not None:
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = ALL_PAGE_LIMIT if effective == "all" else None
        if limit is not None and limit <= 0:
            limit = ALL_PAGE_LIMIT if effective == "all" else None
    return apply_book_range(
        payload, book_range=effective, offset=offset_n, limit=limit)


def _build_full_book(now, base_dir, status, path, state, orders_path, day_start,
                     sessions) -> dict:
    has_log = os.path.isfile(orders_path)
    orders = group_orders(read_orders(orders_path)) if has_log else []
    skipped = skipped_order_lines(orders_path) if has_log else 0
    legs = leg_index(base_dir, state) if (orders or state.get("sleeves")) else {}
    symbol = str(state.get("symbol") or "")
    sleeve_strategies = {}
    for sleeve_path, sid, strategy in _sleeve_dirs(base_dir, state):
        if not strategy:
            sess = snapshot.read_session(sleeve_path)
            strategy = snapshot.redact_line(
                snapshot._strategy_label(sess).strip())[:60]
        sleeve_strategies[sid] = strategy
    built = real_trips.build_trips(
        base_dir, orders, legs, symbol=symbol, now=now,
        sleeve_strategies=sleeve_strategies)
    settled = {id(src): row for src, row in zip(orders, built.pop("_settled_orders"))}
    rows = []
    for order in reversed(orders):
        matched = [dict(leg, hedge=_hedge(order["effect"], leg["action"]))
                   for leg in legs.get(order["seq"], [])] if order["seq"] else []
        when = snapshot.parse_tpe(order["time"])
        extra = settled.get(id(order), {})
        public = {k: v for k, v in order.items() if not str(k).startswith("_")}
        rows.append({**public, "seq": _text(order["seq"])[:32], "legs": matched,
                     "matched": bool(matched),
                     "hedge": any(leg["hedge"] for leg in matched),
                     "today": when is not None and when >= day_start,
                     "pnl_price": extra.get("pnl_price"),
                     "pnl_price_source": extra.get("pnl_price_source") or "",
                     "pnl_estimated": extra.get("pnl_estimated") is True})
    history = dict(built["history"])
    history["skipped_log_lines"] = skipped
    if skipped:
        history["notes"] = list(history.get("notes") or []) + ["skipped_log_lines"]
    if not has_log:
        history["notes"] = list(history.get("notes") or []) + ["coordinator_log_missing"]
    revision, mtime_ns = _book_revision(orders_path, len(built["trips"]))
    return {"available": True, "status": status, **_account(state, now),
            "orders_file": has_log, "orders": rows,
            "orders_today": sum(1 for r in rows if r["today"]),
            "trading_day_start": day_start.strftime("%Y-%m-%d %H:%M"),
            "trips": built["trips"],
            "open_episode": built["open_episode"],
            "point_value": built["point_value"],
            "cost_per_rt_twd": built["cost_per_rt_twd"],
            "pnl_basis": "gross",
            "today": built["today"],
            "session": built["session"],
            "days": built["days"],
            "period": built["period"],
            "trading_day_key": built["trading_day_key"],
            "current_trading_day": built["current_trading_day"],
            "current_night": built["current_night"],
            "history": history,
            "revision": revision,
            "mtime_ns": mtime_ns}
