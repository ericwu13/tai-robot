"""Shared real-order account-book logic for the dashboard and the scorecard.

Cost model, trade classification, TAIFEX trading date, order grouping, leg
index, trip pairing and day summaries. ``scripts.dashboard`` re-exports
these names so existing callers stay unchanged. This module imports only
``src`` (and the stdlib): the frozen EXE does not bundle ``scripts``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone

from src.live.trading_guard import trading_day_key
from src.market_data.kline_config import SYMBOL_CONFIG
from src.portfolio.models import PortfolioRiskConfig
from src.utils import fileio
from src.utils.log_redact import scrub_ids
from src.utils.sleeve_book import BookCache, _qty, _shown_avg, sleeve_view

# Same fixed offset as the rest of the live stack (not zoneinfo).
TZ_TPE = timezone(timedelta(hours=8))

# Copied from scripts/monitor and scripts/dashboard on purpose: src cannot
# import scripts in the EXE. Patterns match snapshot.redact_line exactly.
_RE_WEBHOOK = re.compile(
    r"https://(?:discord|discordapp)\.com/api/webhooks/\S+", re.IGNORECASE)
_RE_KEY = re.compile(r"\b(?:sk-ant-|AIza)\S+")
_RE_TOKEN = re.compile(r"[A-Za-z0-9._-]{50,}")
_RE_SNOWFLAKE = re.compile(r"(?<!\d)\d{17,20}(?!\d)")
_RE_TW_ID = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][12]\d{8}(?!\d)")
_BARS_RE = re.compile(r"^bars_1m_(\d{8})\.csv$")

_stat_cache: dict[str, tuple[int, int, object]] = {}


def _monitor_redact(text) -> str:
    if text is None:
        return ""
    out = _RE_WEBHOOK.sub("<webhook>", str(text))
    out = _RE_KEY.sub("<key>", out)
    out = _RE_TOKEN.sub("<token>", out)
    return out


def redact_line(text: str) -> str:
    """Monitor redaction + Capital account/order ids + snowflakes + TW ids."""
    out = scrub_ids(_monitor_redact(text))
    out = _RE_SNOWFLAKE.sub("<id>", out)
    return _RE_TW_ID.sub("<id>", out)


def parse_tpe(text) -> datetime | None:
    """``YYYY-MM-DD HH:MM[:SS]`` or ``YYYY/MM/DD HH:MM`` as TPE wall time."""
    if not isinstance(text, str):
        return None
    head = text.strip().replace("/", "-").replace("T", " ")[:16]
    try:
        return datetime.strptime(head, "%Y-%m-%d %H:%M").replace(tzinfo=TZ_TPE)
    except ValueError:
        return None


def _to_int(value, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _newest(bot_dir: str, pattern: re.Pattern) -> list[tuple[str, str]]:
    out = []
    try:
        names = os.listdir(bot_dir)
    except OSError:
        return out
    for name in names:
        m = pattern.match(name)
        if m:
            out.append((m.group(1), os.path.join(bot_dir, name)))
    out.sort(reverse=True)
    return out


def _strategy_label(sess: dict) -> str:
    if sess.get("regime_mode"):
        return (f"Regime L={sess.get('long_strategy', '')} "
                f"S={sess.get('short_strategy', '')}")
    return str(sess.get("strategy") or "")


def last_bar(bot_dir: str) -> tuple[datetime | None, int | None]:
    """Newest 1-min bar's ``(open time, close)`` from the newest bars file."""
    for _day, path in _newest(bot_dir, _BARS_RE)[:2]:
        for line in reversed(fileio.tail_lines(path, 5, max_bytes=4096)):
            parts = line.split(",")
            if len(parts) < 5:
                continue
            dt = parse_tpe(parts[0])
            close = _to_int(parts[4], 0)
            if dt and close:
                return dt, close
    return None, None


def _read_if_changed(path: str, load, valid):
    try:
        st = os.stat(path)
    except OSError:
        _stat_cache.pop(path, None)
        return None
    hit = _stat_cache.get(path)
    if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    data = load(path)
    if not valid(data):
        return hit[2] if hit else None
    _stat_cache[path] = (st.st_mtime_ns, st.st_size, data)
    return data


def read_session(bot_dir: str, *, fresh: bool = False) -> dict:
    """session.json, re-read only when it changed."""
    path = os.path.join(bot_dir, "session.json")
    if fresh:
        data = fileio.read_json(path)
        if not isinstance(data, dict):
            _stat_cache.pop(path, None)
            return {}
        try:
            st = os.stat(path)
        except OSError:
            _stat_cache.pop(path, None)
        else:
            _stat_cache[path] = (st.st_mtime_ns, st.st_size, data)
        return data
    data = _read_if_changed(path, fileio.read_json, lambda d: isinstance(d, dict))
    return data if isinstance(data, dict) else {}


def trading_day_start(now: datetime) -> datetime:
    """Start of the TAIFEX trading day containing ``now``: the most recent
    night-session open (15:00 TPE of the previous business day). Falls
    back to TPE midnight when the session calendar is unavailable."""
    try:
        from src.regime.switch_logic import latest_night_session
        night = latest_night_session(now)
        if night is not None:
            return night.open_dt.astimezone(TZ_TPE)
    except Exception:  # noqa: BLE001 — a broken calendar must not break the page
        pass
    return now.astimezone(TZ_TPE).replace(hour=0, minute=0, second=0, microsecond=0)


def shown_session(now: datetime):
    """The session in progress, else the last one that closed."""
    try:
        from src.regime.switch_logic import current_session, last_completed_session
        return current_session(now) or last_completed_session(now)
    except Exception:  # noqa: BLE001 — a broken calendar must not break the page
        return None


def session_start(now: datetime) -> datetime:
    """Open of ``shown_session`` (``trading_day_start`` without a calendar)."""
    sess = shown_session(now)
    return sess.open_dt.astimezone(TZ_TPE) if sess is not None else trading_day_start(now)


def _hook_get(hooks, name, default):
    if isinstance(hooks, dict) and hooks.get(name) is not None:
        return hooks[name]
    return default


def _hook_redact(hooks):
    return _hook_get(hooks, "redact_line", redact_line)


def _hook_read_session(hooks):
    return _hook_get(hooks, "read_session", read_session)


def _hook_strategy_label(hooks):
    return _hook_get(hooks, "strategy_label", _strategy_label)


def _hook_trading_day_start(hooks):
    return _hook_get(hooks, "trading_day_start", trading_day_start)


def _hook_session_start(hooks):
    return _hook_get(hooks, "session_start", session_start)


def _hook_parse_tpe(hooks):
    return _hook_get(hooks, "parse_tpe", parse_tpe)


def _hook_last_bar(hooks):
    return _hook_get(hooks, "last_bar", last_bar)


def _hook_open_shared(hooks):
    return _hook_get(hooks, "open_shared", fileio.open_shared)


def _hook_read_text(hooks):
    return _hook_get(hooks, "read_text", fileio.read_text)


def _hook_fees(hooks):
    return _hook_get(hooks, "fee_per_side", None)



# ── real-order P&L ──────────────────────────────────────────────────

# #92 (OnNewData deal rows as the per-fill price source) shipped in v2.17.8.
REAL_PRICES_TRUSTED_FROM = datetime(2026, 7, 26, tzinfo=TZ_TPE)
IMPLAUSIBLE_FRACTION = 0.02          # ~900 points on TMF at 45,000

COUNTED = ("real", "estimated")

# Round-trip cost. The futures transaction tax is 0.002% of the contract value
# per side, rounded to the dollar per contract. The TMF fee is the account's
# own rate: broker rows show 105 over 7 sides, and 9,370 gross for 9,186 net
# over 4 round trips on 2026-12-21. Other products have no observed fee, so
# they use the per-lot costs in portfolio.example.yaml.
TAX_RATE = 0.00002
FEE_PER_SIDE = {10: 15}                 # by point value
CONFIGURED_COST = {50: 175, 200: 350}


def trade_cost(point_value: int, entry: float, exit_: float, lots: int,
               default: float | None = None, *, fee_per_side=None,
               charge_entry: bool = True, charge_exit: bool = True) -> float:
    """Fee and tax for ``lots`` round trips, in NTD (0 when nothing is known).

    A handoff side is not a broker trade (#555): pass ``charge_entry`` or
    ``charge_exit`` False to leave that side out. Both True is the
    round-trip cost every other caller already uses.
    """
    table = FEE_PER_SIDE if fee_per_side is None else fee_per_side
    fee = table.get(point_value)
    sides = []
    if charge_entry:
        sides.append(entry)
    if charge_exit:
        sides.append(exit_)
    if not sides:
        return 0.0
    if fee is None:
        per_lot = default if default is not None else CONFIGURED_COST.get(point_value, 0)
        return per_lot * lots * len(sides) / 2
    return lots * sum(fee + int(price * point_value * TAX_RATE + 0.5) for price in sides)


def _int(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _parse(text) -> datetime | None:
    if not isinstance(text, str) or not text.strip():
        return None
    head = text.strip().replace("/", "-").replace("T", " ")[:16]
    try:
        return datetime.strptime(head, "%Y-%m-%d %H:%M").replace(tzinfo=TZ_TPE)
    except ValueError:
        return None


PRE_92 = "recorded before #92 (2026-07-26)"


def _price_check(real: int, sim: int, when: datetime | None) -> str:
    """"" when the recorded real price is trustworthy, else the reason."""
    if when is None or when < REAL_PRICES_TRUSTED_FROM:
        return PRE_92
    if sim > 0 and abs(real - sim) > sim * IMPLAUSIBLE_FRACTION:
        return f"implausible fill price {real} (sim {sim})"
    return ""


def _handoff_marked(value) -> bool:
    return str(value or "").strip() == "handoff"


def _real_lots_unset(trade: dict) -> bool:
    """True when ``real_lots`` is missing or JSON/Python null."""
    return "real_lots" not in trade or trade.get("real_lots") is None


def _recorded_real_fill(trade: dict) -> bool:
    """True when a recorded real entry or exit price is > 0.

    Handoff prices are not recorded broker fills; ``side_price`` reads
    those separately and ``is_real_order`` does not treat them as proof.
    """
    return (_int(trade.get("real_entry_price")) > 0
            or _int(trade.get("real_exit_price")) > 0)


def is_real_order(trade: dict) -> bool:
    """``source == "real"``, a recorded order seq, or (legacy rows only)
    any recorded real fill price.

    The broker relabels a trade "paper" when no real ENTRY fill was
    confirmed, which also happens when the order did reach the account
    but its confirmation was lost (a dropped race, an OpenInterest error,
    a missed deal row).

    A paper row with no ``real_lots`` (missing or null) counts as real
    only when it has a recorded real fill price > 0. A capped paper leg
    that kept the shared order seqs and recorded prices 0 stays out
    (#587). Rows with ``real_lots`` set, non-paper rows, paper rows with
    a real price, and rows marked ``handoff`` keep the previous rule.

    Otherwise a non-empty ``entry_order_seq`` or ``exit_order_seq`` (the
    SendFutureOrderCLR seq, written when the order is accepted) is proof
    on any row. That includes a position restored from an older file:
    ``seq_tracked`` stays False, but ``note_real_order_sent`` can still
    stamp the exit seq, and a lost fill leaves ``source != "real"`` with
    no price. ``seq_tracked`` decides only an empty seq. True means the
    position was opened by seq-stamping code, so a stray price is not
    proof. Older trades keep the marker False and the seqs empty (a save
    by the new build writes the seq keys as ""), so for them a recorded
    real price is still the evidence. Pre-#92 paper rows can also carry a
    day-average exit price planted from GetFulfillReport;
    ``docs/real_order_signature.md`` is the log audit that clears those.
    """
    lots = trade.get("real_lots")
    if lots is not None and lots != "":
        try:
            if int(lots) <= 0:
                return False
        except (TypeError, ValueError):
            pass
    if (str(trade.get("source") or "") == "paper"
            and _real_lots_unset(trade)
            and not _recorded_real_fill(trade)
            and not (_handoff_marked(trade.get("entry_handoff"))
                     or _handoff_marked(trade.get("exit_handoff")))):
        return False
    if str(trade.get("source") or "") == "real":
        return True
    if (str(trade.get("entry_order_seq") or "").strip()
            or str(trade.get("exit_order_seq") or "").strip()):
        return True
    if trade.get("seq_tracked") is True:
        return False
    return bool(_int(trade.get("real_entry_price")) or _int(trade.get("real_exit_price")))


def handoff_charge_flags(trade: dict) -> tuple[bool, bool]:
    """``(charge_entry, charge_exit)`` for one sleeve trade.

    A side carries no fee when its persisted marker is ``handoff`` and
    its order seq is empty — the sleeve-ledger rule. A marker with a
    seq, or an empty seq with no marker, is still charged.
    """
    charge_entry = not (
        _handoff_marked(trade.get("entry_handoff"))
        and not str(trade.get("entry_order_seq") or "").strip())
    charge_exit = not (
        _handoff_marked(trade.get("exit_handoff"))
        and not str(trade.get("exit_order_seq") or "").strip())
    return charge_entry, charge_exit


def _classify_side_price(trade: dict, real_key: str, seq_key: str,
                         marker_key: str, handoff_key: str) -> tuple[int, str]:
    """``(price, source)`` for one sleeve side.

    ``source`` is ``"handoff"`` only when the side has no order seq, the
    persisted marker is ``handoff``, and the handoff price is > 0. Every
    other side returns master's recorded ``real_*`` price with source
    ``"real"``, including a seq-tracked side whose seq is empty. A
    marker with a missing or 0 handoff price returns ``(0, "real")``,
    matching master's classify price of 0 on that side.
    """
    seq = str(trade.get(seq_key) or "").strip()
    if not seq and _handoff_marked(trade.get(marker_key)):
        price = _int(trade.get(handoff_key))
        if price > 0:
            return price, "handoff"
        return 0, "real"
    return _int(trade.get(real_key)), "real"


def side_price(trade: dict, action: str) -> tuple[int, str]:
    """Public ``(price, source)`` for one closed sleeve side.

    Shared by ``classify`` and scorecard reconcile so the handoff rule
    exists once. ``action`` is ``"entry"`` or ``"exit"``.
    """
    act = str(action or "").strip().lower()
    if act == "entry":
        return _classify_side_price(
            trade, "real_entry_price", "entry_order_seq",
            "entry_handoff", "entry_handoff_price")
    if act == "exit":
        return _classify_side_price(
            trade, "real_exit_price", "exit_order_seq",
            "exit_handoff", "exit_handoff_price")
    return 0, "real"


def classify(trade: dict, point_value: int) -> dict:
    """``{"status", "real_pnl", "slippage", "reason"}`` for one trade."""
    out = {"status": "", "real_pnl": None, "real_net": None, "slippage": None, "reason": ""}
    if not is_real_order(trade):
        return out
    sim_entry, sim_exit = _int(trade.get("entry_price")), _int(trade.get("exit_price"))
    real_entry, _entry_source = side_price(trade, "entry")
    real_exit, _exit_source = side_price(trade, "exit")
    if not real_entry and not real_exit:
        out.update(status="missing", reason="no recorded fill price")
        return out
    problems, replaced = [], []
    confirmed = str(trade.get("source") or "") == "real"
    side = str(trade.get("side") or "").upper()
    if side not in ("LONG", "SHORT"):
        problems.append(f"unknown side {side or '(none)'}")
    if real_entry:
        why = _price_check(real_entry, sim_entry,
                           _parse(trade.get("real_entry_dt")) or _parse(trade.get("entry_dt")))
        if why == PRE_92 and confirmed:
            real_entry = 0
            replaced.append("entry")
        elif why:
            problems.append(f"entry: {why}")
    if real_exit:
        why = _price_check(real_exit, sim_exit,
                           _parse(trade.get("real_exit_dt")) or _parse(trade.get("exit_dt")))
        if why == PRE_92 and confirmed:
            real_exit = 0
            replaced.append("exit")
        elif why:
            problems.append(f"exit: {why}")
    if problems:
        out.update(status="unreliable", reason="; ".join(problems))
        return out
    entry = real_entry or sim_entry
    exit_ = real_exit or sim_exit
    sign = 1 if side == "LONG" else -1
    lots = trade.get("real_lots")
    if lots is not None and lots != "":
        qty = _int(lots)
        if qty <= 0:
            return out
    else:
        qty = _int(trade.get("qty")) or 1
    real_pnl = (exit_ - entry) * sign * qty * point_value
    charge_entry = not _handoff_marked(trade.get("entry_handoff"))
    charge_exit = not _handoff_marked(trade.get("exit_handoff"))
    out.update(status="real" if real_entry and real_exit else "estimated",
               real_pnl=real_pnl,
               real_net=real_pnl - trade_cost(
                   point_value, entry, exit_, qty,
                   charge_entry=charge_entry, charge_exit=charge_exit),
               slippage=real_pnl - _int(trade.get("pnl")))
    if replaced:
        out["reason"] = (f"{' and '.join(replaced)} price recorded before #92 "
                         "(2026-07-26); sim price used")
    elif out["status"] == "estimated":
        if not real_exit and trade.get("real_exit_estimated"):
            out["reason"] = ("exit fill not captured; sim price kept (est.)")
        else:
            out["reason"] = ("exit fill not recorded (the position may still be open); sim price used"
                             if not real_exit else "entry fill not recorded; sim price used")
    return out


def summarize(trades: list[dict], point_value: int, day_start: datetime,
              session_start: datetime | None = None) -> dict | None:
    """Per-bot totals, or None when the bot never placed a real order.

    ``*_today`` covers the trading day from ``day_start``; ``*_session``
    the one session from ``session_start`` (default: the same window).
    """
    session_start = session_start or day_start
    rows = [(t, classify(t, point_value)) for t in trades]
    rows = [(t, c) for t, c in rows if c["status"]]
    if not rows:
        return None
    counted = [(t, c) for t, c in rows if c["status"] in COUNTED]
    def since(start):
        return [(t, c) for t, c in counted
                if (dt := _parse(t.get("exit_dt"))) is not None and dt >= start]
    today, session = since(day_start), since(session_start)
    # Today's figure is also published real-ONLY. "estimated" substitutes the
    # simulated price for the side that was never recorded, which is fine in a
    # running total but misreads as "what the account made today" on a day
    # whose handful of trades are mostly estimates.
    today_real = [(t, c) for t, c in today if c["status"] == "real"]
    session_real = [(t, c) for t, c in session if c["status"] == "real"]
    return {
        "pnl_total": sum(c["real_net"] for _, c in counted),
        # Split of pnl_total for the 實單累計 sub-line. The tile keeps
        # pnl_total (real + estimated). Unreliable and missing stay out
        # of all three, same as COUNTED.
        "pnl_real_only": sum(c["real_net"] for _, c in counted
                             if c["status"] == "real"),
        "pnl_estimated": sum(c["real_net"] for _, c in counted
                             if c["status"] == "estimated"),
        "pnl_today": sum(c["real_net"] for _, c in today),
        "pnl_today_real": sum(c["real_net"] for _, c in today_real),
        "trades_today_real": len(today_real),
        "pnl_session": sum(c["real_net"] for _, c in session),
        "trades_session": len(session),
        "pnl_session_real": sum(c["real_net"] for _, c in session_real),
        "trades_session_real": len(session_real),
        "sim_pnl_same_trades": sum(_int(t.get("pnl")) for t, _ in counted),
        "slippage_total": sum(c["slippage"] for _, c in counted),
        "trades": len(counted),
        "trades_today": len(today),
        "estimated": sum(1 for _, c in counted if c["status"] == "estimated"),
        "unreliable": sum(1 for _, c in rows if c["status"] == "unreliable"),
        "missing": sum(1 for _, c in rows if c["status"] == "missing"),
        "trusted_from": REAL_PRICES_TRUSTED_FROM.strftime("%Y-%m-%d"),
    }


# ── completed real round trips ──────────────────────────────────────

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


def cost_per_rt_twd(base_dir: str, *, hooks=None) -> float:
    """Configured round-trip cost from the install's ``portfolio.yaml``.

    Missing or unreadable file: the same default ``PortfolioRiskConfig``
    uses. Dashboard stays stdlib-friendly: one key, no YAML import here
    (``server`` already loads settings.yaml with PyYAML when present).
    """
    install = os.path.dirname(os.path.dirname(os.path.abspath(base_dir)))
    path = os.path.join(install, "portfolio.yaml")
    try:
        text = _hook_read_text(hooks)(path)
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


def _parse_when(text, *, hooks=None) -> datetime | None:
    if not isinstance(text, str) or not text.strip():
        return None
    raw = text.strip().replace("/", "-").replace("T", " ")
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16)):
        try:
            return datetime.strptime(raw[:n], fmt).replace(tzinfo=TZ_TPE)
        except ValueError:
            continue
    return _hook_parse_tpe(hooks)(text)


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


def taifex_trading_date(dt: datetime, *, hooks=None) -> str:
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
        start = _hook_trading_day_start(hooks)(dt)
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


def _day_key(text: str, *, hooks=None) -> str:
    when = _parse_when(text, hooks=hooks)
    return taifex_trading_date(when, hooks=hooks) if when is not None else ""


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


def clean_strategy(value, *, hooks=None) -> str:
    """Redacted strategy label, or "" when missing. Never a filename."""
    if value is None or isinstance(value, bool):
        return ""
    text = _hook_redact(hooks)(str(value).strip())[:_STRATEGY_CAP]
    if not text or text.lower() in ("null", "undefined", "none"):
        return ""
    if text.endswith(".json") or "/" in text or "\\" in text:
        return ""
    return text


def join_strategies(names: list[str], *, hooks=None) -> str:
    seen: list[str] = []
    for name in names:
        label = clean_strategy(name, hooks=hooks)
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


def _leg_strategy_names(legs: list[dict], actions: set[str] | None = None, *, hooks=None) -> list[str]:
    names = []
    for leg in legs:
        if actions and leg.get("action") not in actions:
            continue
        name = clean_strategy(leg.get("strategy"), hooks=hooks)
        if name:
            names.append(name)
    return names


def order_strategy_names(
    order: dict,
    legs: dict[str, list[dict]],
    sleeve_strategies: dict[str, str] | None = None,
    *,
    actions: set[str] | None = None,
    hooks=None,
) -> list[str]:
    """Names that triggered this order: matched legs, else log contributors."""
    seq = str(order.get("seq") or "").strip()
    matched = legs.get(seq, []) if seq else []
    names = _leg_strategy_names(matched, actions, hooks=hooks)
    if names:
        return names
    mapping = sleeve_strategies or {}
    for item in order.get("_contrib") or []:
        if not isinstance(item, dict):
            continue
        name = clean_strategy(item.get("strategy"), hooks=hooks)
        if not name:
            name = clean_strategy(mapping.get(str(item.get("sleeve") or "").strip()), hooks=hooks)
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

    def add_strategies(self, names: list[str], *, hooks=None) -> None:
        for name in names:
            label = clean_strategy(name, hooks=hooks)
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


def _close_row(ep: _Episode, point_value: int | None, cost_rt: float, *, hooks=None) -> dict:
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
        net = gross - trade_cost(point_value, entry, exit_, lots, cost_rt,
                                fee_per_side=_hook_fees(hooks))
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
        "strategy": join_strategies(ep.strategies, hooks=hooks),
        "trading_day": _day_key(ep.exit_time, hooks=hooks),
        "era": "coordinator",
    }


def pair_coordinator_trips(
    orders: list[dict],
    *,
    point_value: int | None,
    cost_rt: float,
    legs: dict[str, list[dict]] | None = None,
    sleeve_strategies: dict[str, str] | None = None,
    hooks=None,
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
                    actions={"entry"} if opened_by_flip else None, hooks=hooks), hooks=hooks)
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
                ep.add_strategies(order_strategy_names(order, leg_map, names_for, hooks=hooks), hooks=hooks)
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
                actions={"exit"} if flipping else None, hooks=hooks), hooks=hooks)
            ep.add_exit(close_qty, price, estimated, when)
            pos += close_qty if remaining > 0 else -close_qty
            remaining += close_qty if remaining < 0 else -close_qty
            if pos == 0:
                trips.append(_close_row(ep, point_value, cost_rt, hooks=hooks))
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


def coordinator_boundary(orders: list[dict], *, hooks=None) -> datetime | None:
    times = []
    for order in orders:
        if _is_paper(order):
            continue
        when = _parse_when(order.get("time"), hooks=hooks)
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
    hooks=None,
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
        boundary=boundary, hooks=hooks)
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
    hooks=None,
) -> tuple[list[dict], dict]:
    seqs = _seq_set(orders)
    dirs = _session_dirs(base_dir)
    trips: list[dict] = []
    seen_fp: set[tuple] = set()
    dupes = 0
    scanned = 0
    skipped_after = 0
    for path in dirs:
        sess = _hook_read_session(hooks)(path)
        if not sess:
            continue
        scanned += 1
        broker = sess.get("broker") if isinstance(sess.get("broker"), dict) else {}
        trades = broker.get("trades") if isinstance(broker.get("trades"), list) else []
        bot_name = str(sess.get("bot_name") or os.path.basename(path))
        strategy = str(sess.get("strategy") or "")
        label = clean_strategy(_hook_strategy_label(hooks)(sess) or strategy, hooks=hooks)
        for trade in trades:
            if not isinstance(trade, dict):
                continue
            classified = classify(trade, point_value or 0)
            status = classified.get("status") or ""
            if not status:
                continue
            exit_dt = _parse_when(trade.get("exit_dt"), hooks=hooks)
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
            own = clean_strategy(trade.get("strategy"), hooks=hooks)
            trips.append(_session_row(
                trade, classified, own or label, point_value, cost_rt, hooks=hooks))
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
    sim_entry = _int(trade.get("entry_price"))
    sim_exit = _int(trade.get("exit_price"))
    real_entry = _int(trade.get("real_entry_price"))
    real_exit = _int(trade.get("real_exit_price"))
    confirmed = str(trade.get("source") or "") == "real"
    if real_entry:
        why = _price_check(
            real_entry, sim_entry,
            _parse(trade.get("real_entry_dt")) or _parse(trade.get("entry_dt")))
        if why == PRE_92 and confirmed:
            real_entry = 0
    if real_exit:
        why = _price_check(
            real_exit, sim_exit,
            _parse(trade.get("real_exit_dt")) or _parse(trade.get("exit_dt")))
        if why == PRE_92 and confirmed:
            real_exit = 0
    entry = real_entry or sim_entry or None
    exit_ = real_exit or sim_exit or None
    return entry, exit_


def _session_row(trade: dict, classified: dict, strategy: str,
                 point_value: int | None, cost_rt: float, *, hooks=None) -> dict:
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
    real_entry = _int(trade.get("real_entry_price"))
    real_exit = _int(trade.get("real_exit_price"))
    sim_entry = _int(trade.get("entry_price"))
    sim_exit = _int(trade.get("exit_price"))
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
        gross - trade_cost(point_value, entry, exit_, lots, cost_rt,
                           fee_per_side=_hook_fees(hooks)), 2)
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
        "strategy": clean_strategy(strategy, hooks=hooks),
        "trading_day": _day_key(exit_time, hooks=hooks),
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


def _night_of(day: str, *, hooks=None) -> str:
    """Open date of the night session that starts trading date ``day``."""
    when = _parse_when(day + " 08:45", hooks=hooks)
    if when is None:
        return ""
    start = _hook_trading_day_start(hooks)(when)
    return start.strftime("%Y-%m-%d") if start.hour == 15 else ""


def summarize_trips(trips: list[dict], now: datetime, *, hooks=None) -> dict:
    """Totals per trading day, for the whole history, and for the one
    session the page leads with (``snapshot.session_start``)."""
    today_key = taifex_trading_date(now, hooks=hooks)
    by_day: dict[str, list[dict]] = {}
    for row in trips:
        key = row.get("trading_day") or ""
        by_day.setdefault(key, []).append(row)
    days = []
    for key in sorted(by_day, reverse=True):
        bucket = _bucket(by_day[key])
        bucket["trading_day"] = key
        bucket["today"] = key == today_key
        bucket["night"] = _night_of(key, hooks=hooks)
        days.append(bucket)
    today_rows = by_day.get(today_key, [])
    today = _bucket(today_rows)
    today["trading_day"] = today_key
    period = _bucket(trips)
    start = _hook_session_start(hooks)(now)
    session = _bucket([r for r in trips if (at := _parse_when(r.get("exit_time"), hooks=hooks)) is not None
                       and _as_tpe(at) >= start])
    return {"today": today, "session": session, "current_night": _night_of(today_key, hooks=hooks),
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
    hooks=None,
) -> dict:
    pv = point_value_for(symbol)
    cost = cost_per_rt_twd(base_dir, hooks=hooks)
    settled = []
    for order in orders:
        matched = legs.get(order.get("seq") or "", []) if order.get("seq") else []
        settled.append(settle_order_price(order, matched))
    coord, open_ep = pair_coordinator_trips(
        settled, point_value=pv, cost_rt=cost, legs=legs,
        sleeve_strategies=sleeve_strategies, hooks=hooks)
    boundary = coordinator_boundary(orders, hooks=hooks)
    pre, pre_meta = pre_cutover_trips(
        base_dir, orders, point_value=pv, cost_rt=cost, boundary=boundary,
        hooks=hooks)
    trips = pre + coord
    trips.sort(key=lambda r: (r.get("exit_time") or "", r.get("entry_time") or ""))
    summary = summarize_trips(trips, now, hooks=hooks)
    sleeve_trips = build_sleeve_trips(
        base_dir, orders, pre, boundary=boundary, point_value=pv,
        cost_rt=cost, sleeve_strategies=sleeve_strategies, hooks=hooks)
    bridge = summarize_bridge(trips, sleeve_trips, now, hooks=hooks)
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
        "sleeve_trips": list(reversed(sleeve_trips)),
        "bridge": bridge,
        "open_episode": open_ep,
        "point_value": pv,
        "cost_per_rt_twd": cost,
        "pnl_basis": "gross",
        **summary,
        "history": history,
        "_settled_orders": settled,
    }


def _order_fill_prices(order: dict) -> list:
    fills = order.get("_fill_prices")
    if isinstance(fills, list) and fills:
        return [p for p in fills if isinstance(p, (int, float)) and not isinstance(p, bool) and p > 0]
    price = order.get("price")
    if isinstance(price, (int, float)) and not isinstance(price, bool) and price > 0:
        return [price]
    return []


def _price_token(value) -> int | float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    return int(value) if value == int(value) else value


def match_sleeve_fill(seq, recorded, orders_by_seq: dict[str, dict]) -> tuple:
    """``(price, estimated, time)`` from the broker order named by ``seq``.

    One distinct fill price on that order is the price. Several fill
    prices keep ``recorded`` only when it is one of those fills. No
    matched fill returns ``(None, False, "")`` — never a guessed price
    and never the order average of a split.
    """
    key = str(seq or "").strip()
    if not key:
        return None, False, ""
    order = orders_by_seq.get(key)
    if not isinstance(order, dict) or _is_paper(order):
        return None, False, ""
    fills = [_price_token(p) for p in _order_fill_prices(order)]
    fills = [p for p in fills if p is not None]
    if not fills:
        return None, False, ""
    estimated = order.get("estimated") is True
    when = str(order.get("time") or "")
    uniq = []
    for price in fills:
        if price not in uniq:
            uniq.append(price)
    if len(uniq) == 1:
        return uniq[0], estimated, when
    rec = _price_token(recorded)
    if rec is not None and rec in uniq:
        return rec, estimated, when
    rec_i = _int(recorded)
    if rec_i > 0:
        for price in uniq:
            if _int(price) == rec_i:
                return rec_i, estimated, when
    return None, False, ""


def _sleeve_side_price(seq, recorded, marker, handoff_price,
                      orders_by_seq: dict[str, dict]) -> tuple:
    """Broker fill for ``seq``, or the ledger handoff price when seq is empty.

    An empty seq with no matching marker stays unmatched: never a guessed
    price. The marker alone is not enough; the handoff price must be > 0.
    """
    key = str(seq or "").strip()
    if key:
        return match_sleeve_fill(seq, recorded, orders_by_seq)
    if _handoff_marked(marker):
        price = _price_token(handoff_price)
        if price is not None:
            return price, False, ""
    return None, False, ""


def _sleeve_lots(trade: dict) -> int:
    lots = trade.get("real_lots")
    if lots is not None and lots != "":
        qty = _int(lots)
        return qty if qty > 0 else 0
    qty = trade.get("qty")
    try:
        n = int(qty) if qty not in (None, "") else 1
    except (TypeError, ValueError):
        n = 1
    return n if n > 0 else 1


def _sleeve_side(trade: dict) -> str:
    side = str(trade.get("side") or "").upper()
    return side if side in ("LONG", "SHORT") else ""


def _sleeve_row(trade: dict, strategy: str, orders_by_seq: dict[str, dict],
                point_value: int | None, cost_rt: float, *, hooks=None) -> dict:
    lots = _sleeve_lots(trade)
    side = _sleeve_side(trade)
    entry, entry_est, entry_when = _sleeve_side_price(
        trade.get("entry_order_seq"), trade.get("real_entry_price"),
        trade.get("entry_handoff"), trade.get("entry_handoff_price"),
        orders_by_seq)
    exit_, exit_est, exit_when = _sleeve_side_price(
        trade.get("exit_order_seq"), trade.get("real_exit_price"),
        trade.get("exit_handoff"), trade.get("exit_handoff_price"),
        orders_by_seq)
    entry_time = (str(trade.get("real_entry_dt") or "").strip()
                  or entry_when
                  or str(trade.get("entry_dt") or ""))[:19]
    exit_time = (str(trade.get("real_exit_dt") or "").strip()
                 or exit_when
                 or str(trade.get("exit_dt") or ""))[:19]
    unattributed = entry is None or exit_ is None or not side or lots <= 0
    missing = unattributed or point_value is None
    gross = None
    net = None
    if not missing:
        sign = 1 if side == "LONG" else -1
        gross = _as_pnl((exit_ - entry) * sign * lots * point_value)
        charge_entry, charge_exit = handoff_charge_flags(trade)
        net = round(gross - trade_cost(
            point_value, entry, exit_, lots, cost_rt,
            fee_per_side=_hook_fees(hooks),
            charge_entry=charge_entry, charge_exit=charge_exit), 2)
    result = ""
    if gross is not None:
        result = "win" if gross > 0 else "loss" if gross < 0 else "flat"
    estimated = (entry_est or exit_est) and not missing
    return {
        "entry_time": entry_time,
        "exit_time": exit_time,
        "entry_price": entry,
        "exit_price": exit_,
        "side": side,
        "lots": lots if lots > 0 else 0,
        "gross_pnl": gross,
        "net_pnl": net,
        "result": result,
        "estimated": estimated,
        "missing": missing,
        "unattributed": unattributed,
        "strategy": clean_strategy(strategy, hooks=hooks),
        "trading_day": _day_key(exit_time, hooks=hooks),
        "era": "coordinator",
    }


def build_sleeve_trips(
    base_dir: str,
    orders: list[dict],
    pre_cutover: list[dict],
    *,
    boundary: datetime | None,
    point_value: int | None,
    cost_rt: float,
    sleeve_strategies: dict[str, str] | None = None,
    hooks=None,
) -> list[dict]:
    """Closed real sleeve trades, oldest first.

    Pre-cutover rows stay the session trades already recovered for the
    account book. Coordinator-era rows come from each listed sleeve's
    closed trades, priced from the broker fills on that trade's own
    ``entry_order_seq`` and ``exit_order_seq``. A same-side handoff
    (#555) has an empty seq; that side is priced from the recorded
    handoff marker and never from a guess.
    """
    rows: list[dict] = []
    for row in pre_cutover:
        copied = dict(row)
        copied.setdefault("unattributed", False)
        rows.append(copied)
    status, _path, state = find_state(base_dir)
    if state is None:
        rows.sort(key=lambda r: (r.get("exit_time") or "", r.get("entry_time") or ""))
        return rows
    orders_by_seq = {}
    seqs = set()
    for order in orders:
        seq = str(order.get("seq") or "").strip()
        if seq:
            orders_by_seq[seq] = order
            seqs.add(seq)
    names = sleeve_strategies or {}
    seen: set[tuple] = set()
    for path, sid, strategy in _sleeve_dirs(base_dir, state, hooks=hooks):
        sess = _hook_read_session(hooks)(path)
        if not strategy:
            strategy = names.get(sid) or ""
        if not strategy:
            strategy = _hook_strategy_label(hooks)(sess) or str(sess.get("strategy") or "")
        label = clean_strategy(strategy, hooks=hooks)
        broker = sess.get("broker") if isinstance(sess.get("broker"), dict) else {}
        trades = broker.get("trades") if isinstance(broker.get("trades"), list) else []
        bot_name = str(sess.get("bot_name") or os.path.basename(path))
        for trade in trades:
            if not isinstance(trade, dict) or not is_real_order(trade):
                continue
            if not str(trade.get("exit_dt") or "").strip():
                continue
            lots = _sleeve_lots(trade)
            if lots <= 0:
                continue
            entry_seq = str(trade.get("entry_order_seq") or "").strip()
            exit_seq = str(trade.get("exit_order_seq") or "").strip()
            in_log = (entry_seq and entry_seq in seqs) or (exit_seq and exit_seq in seqs)
            exit_dt = _parse_when(trade.get("exit_dt"), hooks=hooks)
            if not in_log:
                if boundary is None or exit_dt is None or exit_dt < boundary:
                    continue
            fp = _session_fingerprint(bot_name, label, trade)
            if fp in seen:
                continue
            seen.add(fp)
            rows.append(_sleeve_row(
                trade, label, orders_by_seq, point_value, cost_rt, hooks=hooks))
    rows.sort(key=lambda r: (r.get("exit_time") or "", r.get("entry_time") or ""))
    return rows


def _counted_net(rows: list[dict]) -> int | float:
    return round(sum((r.get("net_pnl") or 0) for r in rows
                     if r.get("gross_pnl") is not None), 2)


def _bridge_bucket(account_rows: list[dict], sleeve_rows: list[dict]) -> dict:
    account_net = _counted_net(account_rows)
    strategy_net = _counted_net(sleeve_rows)
    return {
        "account_net": account_net,
        "strategy_net": strategy_net,
        "bridge_net": round(account_net - strategy_net, 2),
        "account_gross": sum(r["gross_pnl"] for r in account_rows
                             if r.get("gross_pnl") is not None),
        "strategy_gross": sum(r["gross_pnl"] for r in sleeve_rows
                              if r.get("gross_pnl") is not None),
    }


def _rows_since(rows: list[dict], start: datetime, *, hooks=None) -> list[dict]:
    out = []
    for row in rows:
        at = _parse_when(row.get("exit_time"), hooks=hooks)
        if at is not None and _as_tpe(at) >= start:
            out.append(row)
    return out


def summarize_bridge(account_trips: list[dict], sleeve_trips: list[dict],
                     now: datetime, *, hooks=None) -> dict:
    """Account net minus strategy-row nets, per session and trading day.

    Compared over a TAIFEX session or trading day, not over one
    flat-to-flat account episode: the account can be flat while two
    sleeves still offset.
    """
    today_key = taifex_trading_date(now, hooks=hooks)
    start = _hook_session_start(hooks)(now)
    session = _bridge_bucket(
        _rows_since(account_trips, start, hooks=hooks),
        _rows_since(sleeve_trips, start, hooks=hooks))
    session["trading_day"] = today_key
    today_account = [r for r in account_trips if r.get("trading_day") == today_key]
    today_sleeve = [r for r in sleeve_trips if r.get("trading_day") == today_key]
    trading_day = _bridge_bucket(today_account, today_sleeve)
    trading_day["trading_day"] = today_key
    by_day: dict[str, dict[str, list]] = {}
    for row in account_trips:
        key = row.get("trading_day") or ""
        by_day.setdefault(key, {"account": [], "sleeve": []})["account"].append(row)
    for row in sleeve_trips:
        key = row.get("trading_day") or ""
        by_day.setdefault(key, {"account": [], "sleeve": []})["sleeve"].append(row)
    days = []
    for key in sorted(by_day, reverse=True):
        bucket = _bridge_bucket(by_day[key]["account"], by_day[key]["sleeve"])
        bucket["trading_day"] = key
        days.append(bucket)
    period = _bridge_bucket(account_trips, sleeve_trips)
    return {
        "session": session,
        "trading_day": trading_day,
        "days": days,
        "period": period,
    }


# ── coordinator account book ────────────────────────────────────────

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


def _load_all(path: str, *, hooks=None) -> tuple[list[dict], int] | None:
    """Every JSON object in the log, plus a count of skipped lines.

    None when unreadable. A last line with no newline is still being
    appended and is dropped.
    """
    try:
        with _hook_open_shared(hooks)(path) as f:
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


def read_orders(path: str, *, hooks=None) -> list[dict]:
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
    loaded = _load_all(path, hooks=hooks)
    if loaded is None:
        return hit[2] if hit else []
    recs, skipped = loaded
    _orders_cache[key] = (st.st_mtime_ns, st.st_size, recs, skipped)
    return recs


def skipped_order_lines(path: str) -> int:
    key = os.path.normcase(os.path.abspath(path))
    hit = _orders_cache.get(key)
    return hit[3] if hit else 0


def _book_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return int(value)
        except (OverflowError, ValueError):
            return None
    return None


def _text(value, *, hooks=None) -> str:
    return _hook_redact(hooks)(str(value or ""))[:_TEXT_CAP]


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


def group_orders(records: list[dict], *, hooks=None) -> list[dict]:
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
            price, qty = _book_int(rec.get("fill_price")), _book_int(rec.get("fill_qty"))
            if order is not None and price and price > 0 and qty and qty > 0:
                order["_late"].append((price, qty))
            continue
        if event:
            continue
        net_from = _book_int(rec.get("current_net_qty"))
        net_to = _book_int(rec.get("target_net_qty"))
        if net_from is None or net_to is None:
            continue
        price = _book_int(rec.get("fill_price")) or 0
        fill_qty = _book_int(rec.get("fill_qty")) or 0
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
            "qty": _book_int(rec.get("qty")) or abs(net_to - net_from),
            "filled": fill_qty,
            "net_from": net_from,
            "net_to": net_to,
            "effect": effect(net_from, net_to),
            "reason": _text(rec.get("reason"), hooks=hooks),
            "execution_mode": str(rec.get("execution_mode") or ""),
            "_parts": [(price, fill_qty, source)],
            "_late": [],
            "_contrib": contrib_from_record(rec),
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
    # Individual fill prices stay off the public order row (``_`` prefix).
    # A multi-lot split keeps each sleeve on the price it was filled at.
    order["_fill_prices"] = [p for p, _q in priced]


def _sleeve_dirs(base_dir: str, state: dict, *, hooks=None) -> list[tuple[str, str, str]]:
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
            name = _hook_redact(hooks)(str(row.get("strategy_name") or "").strip())[:60]
            out.append((path, sid, name))
    return out


def sleeve_holding(broker: dict, view=None) -> dict | None:
    """Side, lots and entry fields using the dashboard ``_position`` rule.

    Session ``real_entry_price``, else the book sleeve ``real_entry``,
    else the sim ``entry_price``. A sleeve stale on position (#432,
    ``"position" in view.stale``) takes side and lots from the book and
    clears prices and time. Returns None when the sleeve is flat.
    ``_position`` calls this and then adds unrealized P&L, so the two
    readers cannot drift.
    """
    if not isinstance(broker, dict):
        broker = {}
    size = _to_int(broker.get("position_size"))
    side = str(broker.get("position_side") or "")
    sim = _to_int(broker.get("entry_price"))
    real = _to_int(broker.get("real_entry_price"))
    entry_dt = broker.get("_entry_dt") or ""
    source = "session"
    if view is not None and "position" in view.stale:
        # A coordinator sleeve whose session.json missed a fill or an
        # exit (#432): side and size come from the book. The session's
        # prices belong to another position, so the sim entry is unknown.
        size = abs(view.position)
        side = "LONG" if view.position > 0 else "SHORT"
        sim, real, entry_dt, source = 0, 0, "", "book"
    if size <= 0:
        return None
    # A sleeve's session price is the fill attributed to it (#432). After
    # netting, the book average can be another order's price, so it is
    # used only when the session has no real price.
    if real <= 0 and view is not None and view.real_entry:
        real = view.real_entry
    return {"side": side, "size": size, "entry_price": sim,
            "real_entry_price": real, "entry_dt": entry_dt, "source": source}


def open_sleeves(base_dir: str, state: dict, *, hooks=None, book=None) -> list[dict]:
    """Real sleeves still holding, from the sessions ``leg_index`` reads.

    Own entry time is the session broker ``_entry_dt`` (the bar stamp
    stored when the sleeve filled), never the wall clock. A stale
    position shows side and lots with no price and no time.
    """
    cache = book if isinstance(book, BookCache) else BookCache()
    out: list[dict] = []
    for path, sid, strategy in _sleeve_dirs(base_dir, state, hooks=hooks):
        sess = _hook_read_session(hooks)(path)
        if not strategy:
            strategy = _hook_redact(hooks)(
                _hook_strategy_label(hooks)(sess).strip())[:60]
        broker = sess.get("broker") if isinstance(sess.get("broker"), dict) else {}
        trades = broker.get("trades") if isinstance(broker.get("trades"), list) else []
        view = sleeve_view(
            path, book=cache,
            session_side=broker.get("position_side"),
            session_size=broker.get("position_size"),
            session_saved_at=sess.get("saved_at"),
            session_trades=len([t for t in trades if isinstance(t, dict)]),
        )
        if view is not None and view.mode != "auto":
            continue
        held = sleeve_holding(broker, view)
        if held is None:
            continue
        stale = held["source"] == "book"
        own = held["real_entry_price"] or held["entry_price"]
        out.append({
            "sleeve": sid,
            "strategy": strategy,
            "side": str(held["side"] or "").upper(),
            "lots": held["size"],
            "entry_price": None if stale or not own else own,
            "entry_dt": "" if stale else str(held["entry_dt"] or ""),
            "stale": stale,
            "source": held["source"],
        })
    return out


def _leg(bot_id, sid, strategy, action, side, real, sim, dt, *,
         estimated=False, open_=False) -> dict:
    real_i = _book_int(real)
    return {"bot_id": bot_id, "sleeve": sid, "strategy": strategy,
            "action": action, "side": str(side or "").upper(),
            "real_price": real_i if real_i and real_i > 0 else None,
            "sim_price": _book_int(sim) or 0, "dt": str(dt or "")[:19],
            "estimated": bool(estimated), "open": open_}


def leg_index(base_dir: str, state: dict, *, hooks=None) -> dict[str, list[dict]]:
    """seq -> sleeve legs stamped with it."""
    index: dict[str, list[dict]] = {}

    def add(seq, leg):
        key = str(seq or "").strip()
        if key:
            index.setdefault(key, []).append(leg)

    for path, sid, strategy in _sleeve_dirs(base_dir, state, hooks=hooks):
        bot_id = os.path.basename(path)
        sess = _hook_read_session(hooks)(path)
        # State can list a sleeve before its strategy_name is filled in.
        # The session is already read here (stat-cached), so use its label
        # rather than leaving the leg blank.
        if not strategy:
            strategy = _hook_redact(hooks)(_hook_strategy_label(hooks)(sess).strip())[:60]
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
        if (_book_int(broker.get("position_size")) or 0) > 0:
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


def _account(state: dict, now: datetime, *, hooks=None) -> dict:
    guard = state.get("trading_guard") if isinstance(state.get("trading_guard"), dict) else {}
    loss = _book_int(state.get("broker_loss_today"))
    day_key = str(state.get("broker_loss_day_key") or "")
    pending = _book_int(state.get("pending_target_net"))
    mode = state.get("execution_mode")
    return {
        "symbol": _hook_redact(hooks)(state.get("symbol", ""))[:16],
        "execution_mode": mode.strip().lower() if isinstance(mode, str) else "",
        "updated_at": str(state.get("updated_at") or "")[:19].replace("T", " "),
        "net_qty": _qty(state.get("current_real_net_qty")),
        "avg_entry": _shown_avg(state),
        "pending_target_net": pending,
        "guard": {"halted": state.get("guard_halted") is True,
                  "paused": state.get("guard_paused") is True,
                  "reason": _text(state.get("guard_reason"), hooks=hooks),
                  "fill_pending": guard.get("fill_pending") is True},
        "broker_loss_today": loss,
        "broker_loss_day_key": day_key,
        "broker_loss_current": loss is not None and day_key == trading_day_key(now),
        "app_version": _text(state.get("app_version"), hooks=hooks),
        "git_commit": _text(state.get("git_commit"), hooks=hooks),
        "started_at": _text(state.get("started_at"), hooks=hooks),
        "capital_api_version": _text(state.get("capital_api_version"), hooks=hooks),
    }


def _broker_period(book: dict, now: datetime, last_price=None, *, hooks=None) -> dict | None:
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
    before = datetime.strptime(day + " 14:59", "%Y-%m-%d %H:%M").replace(tzinfo=TZ_TPE)
    prev = next((d for d in book.get("days") or []
                 if d["trading_day"] == taifex_trading_date(before, hooks=hooks)), None)
    removed = [0] if prev is None or prev["missing"] else [0, round(prev["net_pnl"])]
    expect, net, avg = own.get("net_pnl") or 0, book.get("net_qty") or 0, book.get("avg_entry")
    if net:
        if not avg or not last_price or not book.get("point_value"):
            return None                      # open P&L unknown: nothing to line up with
        expect += (last_price - avg) * net * book["point_value"]
    if raw == 0 and expect and now.astimezone(TZ_TPE).hour == 5:
        return None                          # the reset itself reads zero for some minutes
    cut = min(removed, key=lambda r: abs(raw - r - expect))
    value = raw - cut
    diff = round(value - expect)
    # Not judged: open P&L moves between two reads, a trip has no price, or
    # the broker figure (polled every 30 s) may predate the last fill.
    last = max((_hook_parse_tpe(hooks)(o.get("time")) for o in (book.get("orders") or [])[:1]
                if _hook_parse_tpe(hooks)(o.get("time"))), default=None)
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


def _order_trading_day(row: dict, *, hooks=None) -> str:
    when = _hook_parse_tpe(hooks)(row.get("time"))
    return taifex_trading_date(when, hooks=hooks) if when is not None else ""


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
                     limit: int | None = None, hooks=None) -> dict:
    """Filter trips/days/orders; keep all-time ``period`` and ``today``."""
    out = _copy_book(payload)
    current = str(out.get("current_trading_day") or out.get("trading_day_key") or "")
    bounds = book_range_bounds(current, book_range)
    trips = [row for row in (out.get("trips") or [])
             if _day_in_bounds(str(row.get("trading_day") or ""), bounds)]
    days = [row for row in (out.get("days") or [])
            if _day_in_bounds(str(row.get("trading_day") or ""), bounds)]
    orders = [row for row in (out.get("orders") or [])
              if _day_in_bounds(_order_trading_day(row, hooks=hooks), bounds)]
    trips_total = len(trips)
    page, has_more = _page_trips(trips, offset, limit)
    out["trips"] = page
    out["days"] = days
    out["orders"] = orders
    if "sleeve_trips" in out:
        out["sleeve_trips"] = [
            row for row in (out.get("sleeve_trips") or [])
            if _day_in_bounds(str(row.get("trading_day") or ""), bounds)]
    if isinstance(out.get("bridge"), dict):
        bridge = dict(out["bridge"])
        bridge["days"] = [
            row for row in (bridge.get("days") or [])
            if _day_in_bounds(str(row.get("trading_day") or ""), bounds)]
        out["bridge"] = bridge
    out["range"] = book_range
    out["offset"] = offset
    out["limit"] = limit if limit is not None else trips_total
    out["trips_total"] = trips_total
    out["has_more"] = has_more
    return out


def real_book(now: datetime, base_dir: str, *, book: BookCache | None = None,
              book_range: str | None = None, offset: int = 0,
              limit: int | None = None, hooks=None) -> dict:
    """The 實單帳本 payload. ``available`` is False on a per-bot install.

    ``book_range`` omitted keeps the full history (direct callers / tests).
    The HTTP handler always passes a range; ``7d`` is the page default.
    """
    status, path, state = find_state(base_dir, book)
    if state is None:
        return {"available": False, "status": status}
    orders_path = os.path.join(os.path.dirname(path), ORDERS_NAME)
    sessions = session_stat_signature(base_dir)
    day_start = _hook_trading_day_start(hooks)(now)
    cache_key = (
        os.path.abspath(os.path.normpath(base_dir)),
        trading_day_key(now),
        taifex_trading_date(now, hooks=hooks),
        day_start.strftime("%Y-%m-%d %H:%M"),
        _hook_session_start(hooks)(now).strftime("%Y-%m-%d %H:%M"),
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
            now, base_dir, status, path, state, orders_path, day_start, sessions,
            hooks=hooks, book=book)
        if len(_full_book_cache) >= _FULL_BOOK_CACHE_CAP:
            _full_book_cache.clear()
        _full_book_cache[cache_key] = cached
    payload = _copy_book(cached)
    last_price = None
    if payload.get("net_qty"):
        closes = [_hook_last_bar(hooks)(d) for d, _sid, _name in _sleeve_dirs(base_dir, state, hooks=hooks)]
        last_price = max((c for c in closes if c[0]), default=(None, None), key=lambda c: c[0])[1]
    payload["broker_period"] = _broker_period(payload, now, last_price, hooks=hooks)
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
        payload, book_range=effective, offset=offset_n, limit=limit, hooks=hooks)


def _build_full_book(now, base_dir, status, path, state, orders_path, day_start,
                     sessions, *, hooks=None, book=None) -> dict:
    has_log = os.path.isfile(orders_path)
    orders = group_orders(read_orders(orders_path, hooks=hooks), hooks=hooks) if has_log else []
    skipped = skipped_order_lines(orders_path) if has_log else 0
    legs = leg_index(base_dir, state, hooks=hooks) if (orders or state.get("sleeves")) else {}
    symbol = str(state.get("symbol") or "")
    sleeve_strategies = {}
    for sleeve_path, sid, strategy in _sleeve_dirs(base_dir, state, hooks=hooks):
        if not strategy:
            sess = _hook_read_session(hooks)(sleeve_path)
            strategy = _hook_redact(hooks)(
                _hook_strategy_label(hooks)(sess).strip())[:60]
        sleeve_strategies[sid] = strategy
    built = build_trips(
        base_dir, orders, legs, symbol=symbol, now=now,
        sleeve_strategies=sleeve_strategies, hooks=hooks)
    settled = {id(src): row for src, row in zip(orders, built.pop("_settled_orders"))}
    rows = []
    for order in reversed(orders):
        matched = [dict(leg, hedge=_hedge(order["effect"], leg["action"]))
                   for leg in legs.get(order["seq"], [])] if order["seq"] else []
        when = _hook_parse_tpe(hooks)(order["time"])
        extra = settled.get(id(order), {})
        public = {k: v for k, v in order.items() if not str(k).startswith("_")}
        rows.append({**public, "seq": _text(order["seq"], hooks=hooks)[:32], "legs": matched,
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
    return {"available": True, "status": status, **_account(state, now, hooks=hooks),
            "orders_file": has_log, "orders": rows,
            "orders_today": sum(1 for r in rows if r["today"]),
            "trading_day_start": day_start.strftime("%Y-%m-%d %H:%M"),
            "trips": built["trips"],
            "sleeve_trips": built["sleeve_trips"],
            "bridge": built["bridge"],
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
            "mtime_ns": mtime_ns,
            "open_sleeves": open_sleeves(
                base_dir, state, hooks=hooks, book=book)}
