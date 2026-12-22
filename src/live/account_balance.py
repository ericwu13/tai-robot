"""Persist futures equity and available balance for the web dashboard.

The live app already receives GetFutureRights replies and parses them
with ``parse_future_rights``. This module writes only the two display
numbers plus a timezone-aware timestamp. It adds no broker query and
does not change polling, guards, fills, or mode requests.

The file lives under the same bots directory the dashboard reads.
GUI and a single headless bot use ``<install>/data/live``. A portfolio
process writes under the parent of its sleeve dirs. Several GUI
processes may write it; each write uses a unique temp file and
``os.replace``. A failed write is swallowed so the Tk event loop never
sees it. An invalid reply leaves the last good file untouched.
"""

from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone

from src.live.main_heartbeat import atomic_write_json
from src.paths import project_root

SNAPSHOT_NAME = "account_balance.json"
# Six missed 30 s account polls. The dashboard marks a snapshot older
# than this as stale and still shows the last good numbers.
STALE_AFTER_S = 180
_TPE = timezone(timedelta(hours=8))
_ENV_OVERRIDE = "TAI_ACCOUNT_BALANCE"
_REJECT = frozenset({"", "nan", "none", "null", "--", "inf", "+inf", "-inf"})
# Portfolio process only. GUI and a single headless bot leave this unset.
_portfolio_bots_root: str | None = None


def bind_portfolio_bots_root(roots) -> None:
    """Point later snapshot writes at the portfolio's single bots root.

    ``roots`` is ``PortfolioCoordinator._bots_roots()``: the parent of
    each sleeve dir, resolved with ``os.path.abspath`` the same way the
    sleeves themselves are resolved. One distinct root binds that
    directory. Zero roots or several roots leave the GUI/headless
    default. Never raises.
    """
    global _portfolio_bots_root
    try:
        cleaned: list[str] = []
        for raw in roots or ():
            text = str(raw or "").strip()
            if not text:
                continue
            resolved = os.path.abspath(text)
            if resolved not in cleaned:
                cleaned.append(resolved)
        _portfolio_bots_root = cleaned[0] if len(cleaned) == 1 else None
    except Exception:
        _portfolio_bots_root = None


def unbind_portfolio_bots_root() -> None:
    """Drop a portfolio bind so the GUI/headless default applies again."""
    global _portfolio_bots_root
    _portfolio_bots_root = None


def live_base_dir() -> str:
    """Bots root the dashboard calls base_dir.

    A portfolio bind wins when it named exactly one root. Otherwise
    ``<install>/data/live``.
    """
    if _portfolio_bots_root:
        return _portfolio_bots_root
    return os.path.join(project_root(), "data", "live")


def snapshot_path() -> str:
    """Absolute path of the balance snapshot.

    ``TAI_ACCOUNT_BALANCE`` overrides the default so tests stay off the
    repo ``data/`` tree. Production never sets it.
    """
    override = os.environ.get(_ENV_OVERRIDE, "").strip()
    if override:
        return override
    return os.path.join(live_base_dir(), SNAPSHOT_NAME)


def finite_number(value):
    """A finite int or float, or None when the value cannot be shown.

    Booleans, empty strings, NaN, Inf, and the tokens ``null`` / ``None``
    are rejected. A real zero is kept.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return int(value) if value == int(value) else value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.lower() in _REJECT:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number == int(number) else number


def snapshot_values(parsed) -> tuple | None:
    """``(equity, available)`` from a parsed rights dict, or None."""
    if not isinstance(parsed, dict):
        return None
    equity = finite_number(parsed.get("equity"))
    available = finite_number(parsed.get("available"))
    if equity is None or available is None:
        return None
    return equity, available


def _stamp(now: datetime | None) -> str:
    if now is None:
        stamp = datetime.now(_TPE)
    elif now.tzinfo is None:
        stamp = now.replace(tzinfo=_TPE)
    else:
        stamp = now.astimezone(_TPE)
    return stamp.isoformat()


def persist_from_rights(parsed, *, path: str | None = None,
                        now: datetime | None = None) -> bool:
    """Write a valid equity/available snapshot. Never raises.

    Returns True only when a new file was written. Invalid input and
    write failures return False and leave any previous file in place.
    """
    try:
        values = snapshot_values(parsed)
        if values is None:
            return False
        dest = path or snapshot_path()
        atomic_write_json(dest, {
            "equity": values[0],
            "available": values[1],
            "updated_at": _stamp(now),
        })
        return True
    except Exception:
        return False
