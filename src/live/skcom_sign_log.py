"""Read SKCOM CapitalLog_Backtest files for sign and token-renewal results.

Pure file I/O: no COM, no Tk. Missing or unreadable files are treated as
empty so the caller can fall back to ``ReadCertByID`` alone.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from src.paths import project_root

_TPE = timezone(timedelta(hours=8))

SIGN_RESULT_PREFIX = "OrderSendSign result:"
SIGN_OK_TEXT = "驗章成功"
SIGN_JSON_ERROR = "OrderSendSign result JSON data error"
TOKEN_CENTER_FAIL = "AutoUpdate Token Failed"
TOKEN_ORDER_REQ = "RequestPasswordUpdateToken"
TOKEN_ORDER_ERR = "JSON data error"


def capital_log_dir() -> str:
    """SKCOM log folder shared by GUI, headless, and portfolio login."""
    return os.path.join(project_root(), "CapitalLog_Backtest")


def log_day(now: datetime | None = None) -> str:
    """``YYYYMMDD`` in TPE, matching SKCOM's daily log file names."""
    if now is None:
        stamp = datetime.now(_TPE)
    elif now.tzinfo is None:
        stamp = now.replace(tzinfo=_TPE)
    else:
        stamp = now.astimezone(_TPE)
    return stamp.strftime("%Y%m%d")


def order_log_path(log_dir: str, day: str) -> str:
    return os.path.join(log_dir, f"{day}_Order.log")


def center_log_path(log_dir: str, day: str) -> str:
    return os.path.join(log_dir, f"{day}_Center.log")


def _file_size(path: str) -> int:
    try:
        return int(os.path.getsize(path))
    except OSError:
        return 0


def snapshot_offsets(log_dir: str, day: str) -> tuple[int, int]:
    """Byte sizes of that day's Order.log and Center.log. Missing = 0."""
    try:
        order_off = _file_size(order_log_path(log_dir, day))
        center_off = _file_size(center_log_path(log_dir, day))
        return order_off, center_off
    except OSError:
        return 0, 0


def read_appended(path: str, offset: int) -> tuple[list[str], int]:
    """Complete lines appended after ``offset``, plus the new offset.

    A trailing partial line (no ``\\n``) is left unread so the next call
    can finish it. A shrunk or recreated file is read from byte 0.
    """
    try:
        start = int(offset or 0)
    except (TypeError, ValueError):
        start = 0
    if start < 0:
        start = 0
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], start
    if size < start:
        start = 0
    try:
        with open(path, "rb") as fh:
            fh.seek(start)
            data = fh.read()
    except OSError:
        return [], start
    if not data:
        return [], start
    last_nl = data.rfind(b"\n")
    if last_nl < 0:
        return [], start
    complete = data[: last_nl + 1]
    new_offset = start + last_nl + 1
    try:
        text = complete.decode("cp950", errors="replace")
    except Exception:
        return [], start
    lines = text.splitlines()
    return lines, new_offset


def _line_sign_outcome(line: str) -> str | None:
    """``ok`` / ``failed`` when ``line`` carries an OrderSendSign result."""
    idx = line.find(SIGN_RESULT_PREFIX)
    if idx < 0:
        return None
    rest = line[idx + len(SIGN_RESULT_PREFIX):].strip()
    if rest == SIGN_OK_TEXT:
        return "ok"
    return "failed"


def sign_result(lines) -> str:
    """``ok``, ``failed``, or ``unknown`` from lines appended after ReadCertByID.

    The last ``OrderSendSign result:`` line wins. Success is exactly
    ``驗章成功``. ``OrderSendSign result JSON data error`` is a failure
    unless a later ``驗章成功`` follows it.
    """
    try:
        last = None
        for raw in lines or []:
            line = str(raw)
            outcome = _line_sign_outcome(line)
            if outcome is not None:
                last = outcome
            elif SIGN_JSON_ERROR in line:
                last = "failed"
        if last == "ok":
            return "ok"
        if last == "failed":
            return "failed"
        return "unknown"
    except OSError:
        return "unknown"
    except Exception:
        return "unknown"


def token_renewal_failed(center_lines, order_lines) -> bool:
    """True when this slice shows a failed SKCOM token renewal."""
    try:
        for raw in center_lines or []:
            if TOKEN_CENTER_FAIL in str(raw):
                return True
        saw_req = False
        saw_err = False
        for raw in order_lines or []:
            line = str(raw)
            if TOKEN_ORDER_REQ in line:
                saw_req = True
                if TOKEN_ORDER_ERR in line:
                    return True
            if TOKEN_ORDER_ERR in line:
                saw_err = True
        return bool(saw_req and saw_err)
    except Exception:
        return False
