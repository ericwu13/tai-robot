"""Read-only coordinator sleeve labels for fleet readers.

A sleeve's ``session.json`` is written by its paper ``LiveRunner``, so
``trading_mode`` stays ``paper`` and ``broker.real_entry_price`` stays 0.
The book is ``portfolio_state.json`` (``PortfolioCoordinator.persist_state``):
``sleeves[].execution_mode``, ``sleeves[].virtual_position``,
``current_real_net_qty``, and ``avg_real_entry_price`` (top-level, or
``stats.avg_real_entry_price`` when the top-level key is absent).

The sleeve directory is the one the runner already creates:
``{portfolio symbol}_{sleeve_id}``. This module does not invent another
id. The state file is read, never locked or written, from the sleeve
directory, its parent, or a direct child of that parent (the example
layout is ``data/live/_portfolio/portfolio_state.json`` next to
``data/live/TMF00_<sleeve_id>/``). A missing, unreadable, or non-object
file is ignored. Zero matches or more than one match returns None, and
the caller keeps the value it already had.

A parsed file is kept by mtime and size. A quiet fleet poll stats it
and does not open it again; every sleeve in that poll shares the one
parse. On Windows ``os.replace`` fails while any handle, including
``open_shared``, is open, and the coordinator's persist does not retry,
so the content open has to stay rare. A failed read is not cached.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass

from src.utils import fileio

# Same filename coordinator.STATE_FILENAME names. Not imported from there:
# readers must not load the live coordinator.
_STATE_NAME = "portfolio_state.json"

# path -> (mtime_ns, size, parsed object). Successful reads only.
_state_cache: dict[str, tuple[int, int, dict]] = {}


@dataclass(frozen=True)
class SleeveView:
    """Label for one sleeve directory.

    ``mode`` is the trading_mode string a per-bot real bot already uses:
    ``auto`` when ``execution_mode`` is ``real``, ``paper`` when it is
    ``paper``. ``real_entry`` is the book's average, as an int, only when
    this sleeve is the sole nonzero sim position and that signed quantity
    equals ``current_real_net_qty``. Otherwise None.
    """

    mode: str
    real_entry: int | None = None


def sleeve_view(bot_dir: str) -> SleeveView | None:
    """The sleeve view for ``bot_dir``, or None when it is not one sleeve."""
    if not isinstance(bot_dir, str) or not bot_dir.strip():
        return None
    try:
        matches = _matches(bot_dir)
    except OSError:
        return None
    if len(matches) != 1:
        return None
    data, sleeve = matches[0]
    mode = _mode_label(sleeve)
    if mode is None:
        return None
    return SleeveView(mode=mode, real_entry=_real_entry(data, sleeve, mode))


def _mode_label(sleeve: dict) -> str | None:
    raw = sleeve.get("execution_mode")
    if not isinstance(raw, str):
        return None
    key = raw.strip().lower()
    if key == "real":
        return "auto"
    if key == "paper":
        return "paper"
    return None


def _real_entry(data: dict, sleeve: dict, mode: str) -> int | None:
    """Book average for a real sleeve that is the only matching holder.

    A paper sleeve keeps the caller's existing entry. Any sleeve row
    without an integer ``virtual_position``, more than one nonzero sim
    position, a signed quantity other than ``current_real_net_qty``, or
    an average that is not a positive price, keeps it too.
    """
    if mode != "auto":
        return None
    sleeves = data.get("sleeves")
    if not isinstance(sleeves, list):
        return None
    holders: list[tuple[dict, int]] = []
    for row in sleeves:
        if not isinstance(row, dict) or "virtual_position" not in row:
            return None
        qty = _qty(row.get("virtual_position"))
        if qty is None:
            return None
        if qty != 0:
            holders.append((row, qty))
    if len(holders) != 1 or holders[0][0] is not sleeve:
        return None
    net = _qty(data.get("current_real_net_qty"))
    if net is None or holders[0][1] != net:
        return None
    shown = _shown_avg(data)
    return shown


def _qty(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    return int(value)


def _shown_avg(data: dict) -> int | None:
    """Positive average as int, or None. Field order matches the writer.

    A present top-level ``avg_real_entry_price`` wins, including 0
    (unknown). Null or a missing key uses ``stats.avg_real_entry_price``,
    the copy an older file stored there. ``int`` truncates the same way
    the dashboard's other prices do.
    """
    value = data.get("avg_real_entry_price")
    if value is None:
        stats = data.get("stats")
        value = stats.get("avg_real_entry_price") if isinstance(stats, dict) else None
    if isinstance(value, bool):
        return None
    try:
        price = float(value or 0.0)
    except (TypeError, ValueError):
        return None
    if price <= 0 or price != price:  # non-positive, or NaN
        return None
    try:
        shown = int(price)
    except (OverflowError, ValueError):
        return None
    return shown if shown > 0 else None


def _matches(bot_dir: str) -> list[tuple[dict, dict]]:
    directory = os.path.abspath(os.path.normpath(bot_dir))
    dir_name = os.path.basename(directory)
    parent = os.path.dirname(directory)
    candidates = [
        os.path.join(directory, _STATE_NAME),
        os.path.join(parent, _STATE_NAME),
    ]
    try:
        children = os.listdir(parent)
    except OSError:
        children = []
    for name in children:
        child = os.path.join(parent, name)
        if os.path.isdir(child):
            candidates.append(os.path.join(child, _STATE_NAME))
    found: list[tuple[dict, dict]] = []
    seen: set[str] = set()
    for path in candidates:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        data = _read_state(path)
        if data is not None:
            found.extend(_pairs(data, dir_name))
    return found


def _read_state(path: str) -> dict | None:
    """Parsed state, opened only when the file's mtime or size changed.

    A missing file drops any cached copy. A read that fails or is not an
    object leaves the previous stamp in place, so the next call tries
    again instead of sticking on a sharing failure.
    """
    key = os.path.normcase(os.path.abspath(path))
    try:
        st = os.stat(path)
    except OSError:
        _state_cache.pop(key, None)
        return None
    if not stat.S_ISREG(st.st_mode):
        _state_cache.pop(key, None)
        return None
    hit = _state_cache.get(key)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    data = fileio.read_json(path)
    if not isinstance(data, dict):
        return hit[2] if hit is not None else None
    try:
        st2 = os.stat(path)
    except OSError:
        _state_cache.pop(key, None)
        return data
    if (st2.st_mtime_ns, st2.st_size) != (st.st_mtime_ns, st.st_size):
        return data
    _state_cache[key] = (st2.st_mtime_ns, st2.st_size, data)
    return data


def _pairs(data: dict, dir_name: str) -> list[tuple[dict, dict]]:
    symbol = data.get("symbol")
    if not isinstance(symbol, str):
        return []
    symbol = symbol.strip()
    if not symbol or "/" in symbol or "\\" in symbol:
        return []
    sleeves = data.get("sleeves")
    if not isinstance(sleeves, list):
        return []
    pairs: list[tuple[dict, dict]] = []
    for sleeve in sleeves:
        if not isinstance(sleeve, dict):
            continue
        sid = sleeve.get("sleeve_id")
        if not isinstance(sid, str):
            continue
        sid = sid.strip()
        if not sid or "/" in sid or "\\" in sid:
            continue
        if dir_name == f"{symbol}_{sid}":
            pairs.append((data, sleeve))
    return pairs
