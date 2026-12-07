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

One fleet snapshot shares one :class:`BookCache`, so N sleeves open the
file once. ``bot_info`` and the daily-review line pass no cache and
read once per call. The bytes are read with
``FILE_SHARE_READ|FILE_SHARE_WRITE|FILE_SHARE_DELETE`` on Windows
(the same mask as ``fileio.open_shared``) and the handle is closed
before the function returns. Any failure — sharing violation,
permission, or a bad decode — is ``None`` and does not raise.
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass

# Same filename coordinator.STATE_FILENAME names. Not imported from there:
# readers must not load the live coordinator.
_STATE_NAME = "portfolio_state.json"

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
    ``auto`` when ``execution_mode`` is ``real``, ``paper`` when it is
    ``paper``. ``real_entry`` is the book's average, as an int, only when
    this sleeve is the sole nonzero sim position, that signed quantity
    equals ``current_real_net_qty``, and the session broker's side and
    size describe that same quantity. Otherwise None.
    """

    mode: str
    real_entry: int | None = None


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
            data = _parse_book(path)
        except Exception:
            data = None
        if not isinstance(data, dict):
            data = None
        self._files[key] = data
        return data


def sleeve_view(
    bot_dir: str,
    *,
    book: BookCache | None = None,
    session_side=None,
    session_size=None,
) -> SleeveView | None:
    """The sleeve view for ``bot_dir``, or None when it is not one sleeve.

    Never raises. ``book`` is the fleet snapshot's cache; callers that
    look at one directory omit it and read once.
    """
    try:
        if not isinstance(bot_dir, str) or not bot_dir.strip():
            return None
        cache = book if isinstance(book, BookCache) else BookCache()
        matches = _matches(bot_dir, cache)
        if len(matches) != 1:
            return None
        data, sleeve = matches[0]
        mode = _mode_label(sleeve)
        if mode is None:
            return None
        return SleeveView(
            mode=mode,
            real_entry=_real_entry(
                data, sleeve, mode, session_side, session_size),
        )
    except Exception:
        return None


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


def _real_entry(data: dict, sleeve: dict, mode: str,
                session_side, session_size) -> int | None:
    """Book average for a real sleeve that is the only matching holder.

    A paper sleeve keeps the caller's existing entry. Any sleeve row
    without an integer ``virtual_position``, more than one nonzero sim
    position, a signed quantity other than ``current_real_net_qty``, an
    average that is not a positive price, or a session side/size that
    is not that same signed quantity, keeps it too.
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
    signed = _session_signed(session_side, session_size)
    if signed is None or signed != holders[0][1]:
        return None
    return _shown_avg(data)


def _session_signed(side, size) -> int | None:
    """Session broker lots as a signed quantity, or None when it is not one."""
    qty = _qty(size)
    if qty is None:
        return None
    if qty == 0:
        return 0
    if not isinstance(side, str):
        return None
    label = side.strip().upper()
    if label == "LONG":
        return qty
    if label == "SHORT":
        return -qty
    return None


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
