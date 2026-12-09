"""Read-only coordinator sleeve labels for fleet readers.

A sleeve's ``session.json`` is written by its paper ``LiveRunner``, so
``trading_mode`` stays ``paper``. ``broker.real_entry_price`` is set
only when a net order's fill was attributed to that sleeve alone (#432);
otherwise it stays 0 and readers may show the book average instead.
It can also be stale: a portfolio-driven exit did not save it (issue
#432). The book is ``portfolio_state.json``
(``PortfolioCoordinator.persist_state``, written on every rebalance):
top-level ``execution_mode`` and ``updated_at``, ``sleeves[].execution_mode``,
``sleeves[].virtual_position``, ``sleeves[].trades``,
``sleeves[].virtual_pnl``, ``current_real_net_qty``, and
``avg_real_entry_price`` (top-level, or ``stats.avg_real_entry_price``
when the top-level key is absent).

Mode: a ``paper`` portfolio sends no order, so every sleeve is paper.
Otherwise ``sleeves[].execution_mode`` decides. Position and trade
count: the book wins when the session disagrees with it, unless the
session was saved after the book was written (both stamps readable).
When they agree nothing changes.

The sleeve directory is the one the runner already creates:
``{portfolio symbol}_{sleeve_id}``. This module does not invent another
id. The state file is read, never locked or written, from the sleeve
directory, its parent (the live root), a direct child of the live root,
or a direct child of the live root's parent. The example layout is
``data/live/_portfolio/portfolio_state.json`` next to
``data/live/TMF00_<sleeve_id>/``; production keeps it in
``data/portfolio_state/portfolio_state.json``, a sibling of
``data/live``. A missing, unreadable, or non-object file is ignored.
Zero matches or more than one match returns None, and the caller keeps
the value it already had.

One fleet snapshot shares one :class:`BookCache`, so N sleeves stat the
file once. Across snapshots and calls a parse is kept by the file's
inode, mtime and size: the file is opened only when one of them
changed, so a quiet 5 s dashboard poll does not hold it open while the
coordinator replaces it. The bytes are read with
``FILE_SHARE_READ|FILE_SHARE_WRITE|FILE_SHARE_DELETE`` on Windows
(the same mask as ``fileio.open_shared``) and the handle is closed
before the function returns. Any failure — sharing violation,
permission, or a bad decode — is ``None`` and does not raise.
"""

from __future__ import annotations

import json
import math
import os
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

# Same filename coordinator.STATE_FILENAME names. Not imported from there:
# readers must not load the live coordinator.
_STATE_NAME = "portfolio_state.json"

# session.json ``saved_at`` is naive machine time, which the dashboard
# reads as TPE like every other bot timestamp.
_TPE = timezone(timedelta(hours=8))

# CreateFileW share mode. Same three bits as src.utils.fileio._FILE_SHARE_ALL.
SHARE_READ = 0x1
SHARE_WRITE = 0x2
SHARE_DELETE = 0x4
SHARE_ALL = SHARE_READ | SHARE_WRITE | SHARE_DELETE

_GENERIC_READ = 0x80000000
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80


@dataclass(frozen=True)
class SleeveView:
    """Label for one sleeve directory.

    ``mode`` is the trading_mode string a per-bot real bot already uses:
    ``auto`` when ``execution_mode`` is ``real`` in a portfolio that is not
    ``paper``, otherwise ``paper``.

    ``position`` is the signed lots to show: the book's
    ``virtual_position`` when the caller's session position is known and
    the session was not saved after the book. None means keep the
    session value. ``stale`` names the session fields that disagree with
    that book: ``position`` and/or ``trades``.

    ``real_entry`` is the book's average, as an int, only when
    ``position`` is set, this sleeve is the sole nonzero sim position
    among the sleeves that are not paper, and that signed quantity equals
    ``current_real_net_qty``. Otherwise None. Readers use it only when
    the session has no real entry price of its own.
    """

    mode: str
    real_entry: int | None = None
    position: int | None = None
    stale: tuple[str, ...] = ()
    book_position: int | None = None
    book_trades: int | None = None
    book_pnl: int | None = None
    updated_at: str = ""
    portfolio_mode: str = ""


class BookCache:
    """``portfolio_state.json`` reads for one fleet snapshot.

    Each path is opened at most once. A missing or unreadable file is
    stored as None so the other sleeves in the same snapshot do not
    open it again.
    """

    def __init__(self) -> None:
        self._files: dict[str, dict | None] = {}

    def read(self, path: str) -> dict | None:
        key = os.path.normcase(os.path.abspath(path))
        if key in self._files:
            return self._files[key]
        try:
            data = _read_state(path)
        except Exception:
            data = None
        if not isinstance(data, dict):
            data = None
        self._files[key] = data
        return data


# Across snapshots: path key -> ((st_ino, st_mtime_ns, st_size), parsed
# object). Successful parses only, and only when the file did not change
# during the read. Callers do not mutate the parsed object.
_STAT_CACHE: dict[str, tuple[tuple[int, int, int], dict]] = {}


def _stamp(st: os.stat_result) -> tuple[int, int, int]:
    return (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))


def _read_state(path: str) -> dict | None:
    """The parsed file, opened only when its stat stamp changed.

    A quiet poll stats the file and does not open it, so the coordinator's
    ``os.replace`` rarely meets an open handle. ``st_ino`` changes with
    every replace. A missing file drops the cached copy. A failed read is
    None, as before, and is not cached: the next call opens it again.
    """
    key = os.path.normcase(os.path.abspath(path))
    try:
        st = os.stat(path)
    except OSError:
        _STAT_CACHE.pop(key, None)
        return None
    if not stat.S_ISREG(st.st_mode):
        _STAT_CACHE.pop(key, None)
        return None
    stamp = _stamp(st)
    hit = _STAT_CACHE.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    data = _parse_book(path)
    if data is None:
        return None
    try:
        after = _stamp(os.stat(path))
    except OSError:
        after = None
    if after == stamp:
        _STAT_CACHE[key] = (stamp, data)
    else:
        # Replaced while being read: use this parse once, cache nothing.
        _STAT_CACHE.pop(key, None)
    return data


def sleeve_view(
    bot_dir: str,
    *,
    book: BookCache | None = None,
    session_side=None,
    session_size=None,
    session_saved_at=None,
    session_trades=None,
) -> SleeveView | None:
    """The sleeve view for ``bot_dir``, or None when it is not one sleeve.

    Never raises. ``book`` is the fleet snapshot's cache; callers that
    look at one directory omit it and read once. ``session_*`` describe
    the caller's ``session.json``: broker side and size, ``saved_at``,
    and the number of closed trades. Without a readable session position
    the view carries the mode only.
    """
    try:
        if not isinstance(bot_dir, str) or not bot_dir.strip():
            return None
        cache = book if isinstance(book, BookCache) else BookCache()
        matches = _matches(bot_dir, cache)
        if len(matches) != 1:
            return None
        data, sleeve = matches[0]
        mode = _mode_label(data, sleeve)
        if mode is None:
            return None
        book_pos = _qty(sleeve.get("virtual_position"))
        book_trades = _qty(sleeve.get("trades"))
        session_newer = _after(session_saved_at, data.get("updated_at"))
        signed = signed_position(session_side, session_size)
        position = None
        stale: list[str] = []
        if book_pos is not None and signed is not None and not session_newer:
            position = book_pos
            if signed != book_pos:
                stale.append("position")
        count = _qty(session_trades)
        if (book_trades is not None and count is not None
                and not session_newer and count != book_trades):
            stale.append("trades")
        top = data.get("execution_mode")
        return SleeveView(
            mode=mode,
            real_entry=(None if position is None
                        else _real_entry(data, sleeve, mode, position)),
            position=position,
            stale=tuple(stale),
            book_position=book_pos,
            book_trades=book_trades,
            book_pnl=_whole(sleeve.get("virtual_pnl")),
            updated_at=str(data.get("updated_at") or ""),
            portfolio_mode=top.strip().lower() if isinstance(top, str) else "",
        )
    except Exception:
        return None


def missing_trades(view: SleeveView | None, trades) -> tuple[int, int] | None:
    """``(count, pnl)`` of closed trades the book has and the session lacks.

    The sleeve runner's trade list only grows, and the coordinator
    restores sleeves from their session files, so a stale session holds
    the start of that list. The extra trades closed after the session was
    saved: count = book - session, P&L = book ``virtual_pnl`` - the
    session trades' ``pnl``. None when the trade count is not stale, the
    book has no more trades, or its P&L is unreadable.
    """
    if view is None or "trades" not in view.stale:
        return None
    if view.book_trades is None or view.book_pnl is None:
        return None
    rows = [t for t in (trades or []) if isinstance(t, dict)]
    count = view.book_trades - len(rows)
    if count <= 0:
        return None
    have = sum(_whole(t.get("pnl")) or 0 for t in rows)
    return count, view.book_pnl - have


def signed_position(side, size) -> int | None:
    """Session broker lots as a signed quantity, or None when it is not one."""
    qty = _qty(size)
    if qty is None:
        return None
    if qty == 0:
        return 0
    if qty < 0 or not isinstance(side, str):
        return None
    label = side.strip().upper()
    if label == "LONG":
        return qty
    if label == "SHORT":
        return -qty
    return None


def _when(text) -> datetime | None:
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        dt = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    return dt.replace(tzinfo=_TPE) if dt.tzinfo is None else dt


def _after(saved_at, updated_at) -> bool:
    """True only when both stamps parse and the session is the newer one."""
    saved, book = _when(saved_at), _when(updated_at)
    return saved is not None and book is not None and saved > book


def _whole(value) -> int | None:
    """A finite number rounded to int, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(round(value)) if math.isfinite(value) else None


def _mode_label(data: dict, sleeve: dict) -> str | None:
    raw = sleeve.get("execution_mode")
    if not isinstance(raw, str):
        return None
    key = raw.strip().lower()
    if key not in ("real", "paper"):
        return None
    top = data.get("execution_mode")
    if isinstance(top, str) and top.strip().lower() == "paper":
        return "paper"
    return "auto" if key == "real" else "paper"


def _real_entry(data: dict, sleeve: dict, mode: str, shown: int) -> int | None:
    """Book average for a real sleeve that is the only matching holder.

    ``shown`` is the signed position the reader displays. A paper sleeve
    keeps the caller's existing entry. Any sleeve row without an integer
    ``virtual_position``, more than one nonzero sim position among rows
    that are not paper, a signed quantity other than
    ``current_real_net_qty`` or ``shown``, or an average that is not a
    positive price, keeps it too. Paper rows are not holders: the
    coordinator sends no order for them, so they are not in the real net
    (a row whose mode is missing or unknown still counts, to stay safe).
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
        if qty != 0 and not _is_paper_row(row):
            holders.append((row, qty))
    if len(holders) != 1 or holders[0][0] is not sleeve:
        return None
    net = _qty(data.get("current_real_net_qty"))
    if net is None or holders[0][1] != net or shown != net:
        return None
    return _shown_avg(data)


def _is_paper_row(row: dict) -> bool:
    raw = row.get("execution_mode")
    return isinstance(raw, str) and raw.strip().lower() == "paper"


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


def _matches(bot_dir: str, book: BookCache) -> list[tuple[dict, dict]]:
    directory = os.path.abspath(os.path.normpath(bot_dir))
    dir_name = os.path.basename(directory)
    parent = os.path.dirname(directory)
    candidates = [
        os.path.join(directory, _STATE_NAME),
        os.path.join(parent, _STATE_NAME),
    ]
    # Direct children of the live root, then of the live root's parent:
    # data/live/_portfolio/ and data/portfolio_state/ (production).
    for root in (parent, os.path.dirname(parent)):
        try:
            children = sorted(os.listdir(root))
        except OSError:
            children = []
        for name in children:
            child = os.path.join(root, name)
            if os.path.isdir(child):
                candidates.append(os.path.join(child, _STATE_NAME))
    found: list[tuple[dict, dict]] = []
    seen: set[str] = set()
    for path in candidates:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        data = book.read(path)
        if data is not None:
            found.extend(_pairs(data, dir_name))
    return found


def _parse_book(path: str) -> dict | None:
    """One portfolio_state object, or None. Does not raise."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    raw = _read_book_bytes(path)
    if raw is None:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _read_book_bytes(path: str) -> bytes | None:
    """Whole file. None on sharing violation, permission, or any OSError.

    The handle is closed before this returns. On Windows it is opened
    with :data:`SHARE_ALL`.
    """
    try:
        with _open_book(path, SHARE_ALL) as handle:
            return handle.read()
    except OSError:
        return None


def _open_book(path: str, share: int):
    """Binary read. ``share`` is the Windows share mask; POSIX ignores it."""
    if os.name == "nt":
        return _open_book_nt(path, share)
    return open(path, "rb")


def _open_book_nt(path: str, share: int):
    """``CreateFileW`` with the caller's share mask, then a binary fd."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                       wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    handle = create(os.fspath(path), _GENERIC_READ, int(share), None,
                    _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL, None)
    if handle is None or handle == wintypes.HANDLE(-1).value:
        err = ctypes.get_last_error()
        if err in (2, 3):
            raise FileNotFoundError(err, "not found", path)
        if err in (5, 32):
            raise PermissionError(err, "access denied", path)
        raise OSError(err, "CreateFileW failed", path)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        kernel32.CloseHandle(handle)
        raise
    return os.fdopen(fd, "rb")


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
