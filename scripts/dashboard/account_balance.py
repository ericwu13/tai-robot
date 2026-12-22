"""Read the futures-account balance snapshot for the dashboard.

The live app writes ``account_balance.json`` under the dashboard's
``base_dir`` (``data/live``). This module only reads that file. Missing,
corrupt, or incomplete snapshots are ``unavailable``. A snapshot older
than ``STALE_AFTER_S`` is ``stale`` and still carries the last numbers.
"""

from __future__ import annotations

import os
from datetime import datetime

from scripts.dashboard import fileio
from src.live.account_balance import (
    SNAPSHOT_NAME, STALE_AFTER_S, finite_number,
)

_UNAVAILABLE = {"status": "unavailable"}


def snapshot_path(base_dir: str) -> str:
    """``account_balance.json`` under the dashboard live base directory."""
    return os.path.join(base_dir, SNAPSHOT_NAME)


def read_account_balance(now: datetime, base_dir: str) -> dict:
    """API payload: fresh, stale, or unavailable. No extra fields."""
    try:
        raw = fileio.read_json(snapshot_path(base_dir))
        if not isinstance(raw, dict):
            return dict(_UNAVAILABLE)
        equity = finite_number(raw.get("equity"))
        available = finite_number(raw.get("available"))
        updated = raw.get("updated_at")
        if equity is None or available is None or not isinstance(updated, str):
            return dict(_UNAVAILABLE)
        stamp = datetime.fromisoformat(updated)
        if stamp.tzinfo is None:
            return dict(_UNAVAILABLE)
        age = (now - stamp).total_seconds()
        status = "stale" if age > STALE_AFTER_S else "fresh"
        return {
            "status": status,
            "equity": equity,
            "available": available,
            "updated_at": stamp.isoformat(),
        }
    except Exception:
        return dict(_UNAVAILABLE)
