"""Record-only news / W2 snapshot for execution events.

Reads the app's already-loaded ``settings.yaml`` ``news.*`` paths. Never
feeds ``streaming.*``, the overlay setters, or ``SignalLedger``. File
reads use the share-delete helpers so a bridge ``os.replace`` is not
blocked. A refresh failure becomes ``status: error`` and never raises.
"""

from __future__ import annotations

import glob
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from src.news.event_calendar import active_event, parse_events
from src.news.signal_file import (
    CLOCK_SKEW_SEC,
    SCHEMA_VERSION as SIGNAL_SCHEMA,
    VALID_ACTIONS,
)
from src.news.vote_status import read_pending_votes
from src.regime.switch_logic import upcoming_night_session
from src.utils.fileio import read_json, read_text
from src.utils.log_redact import redact_report_text

_TZ_TPE = timezone(timedelta(hours=8))

STATUS_OK = "ok"
STATUS_NONE = "none"
STATUS_UNCONFIGURED = "unconfigured"
STATUS_ERROR = "error"


def empty_context(*, status: str = STATUS_UNCONFIGURED) -> dict[str, Any]:
    return {
        "votes": {},
        "signal": None,
        "calendar": None,
        "overlay": None,
        "captured_at": "",
        "status": status,
    }


def resolve_news_paths(settings: dict | None, resolve) -> dict[str, str]:
    """Absolutise the three record-only news paths. Empty stays empty."""
    settings = settings or {}
    out = {}
    for key in (
        "news_regime_vote_path",
        "news_signal_path",
        "news_events_path",
    ):
        raw = str(settings.get(key, "") or "")
        try:
            out[key] = str(resolve(raw) or "") if raw else ""
        except Exception:
            out[key] = raw
    return out


def _now_tpe(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(_TZ_TPE)
    if now.tzinfo is None:
        return now.replace(tzinfo=_TZ_TPE)
    return now.astimezone(_TZ_TPE)


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_report_text(value)
    if isinstance(value, dict):
        return {str(k): _redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


def _read_json_shared(path: str):
    """Share-delete JSON read. Distinguishes missing from unreadable."""
    if not path:
        return None, "missing"
    if not os.path.exists(path):
        return None, "missing"
    text = read_text(path)
    if text is None:
        return None, "error"
    try:
        return json.loads(text), "ok"
    except ValueError:
        return None, "error"


def _parse_signal_dict(data: object, now: datetime, max_age_sec: int):
    """Same accept rules as ``read_signal``, on an already-read document."""
    if not isinstance(data, dict):
        return None, "malformed"
    if data.get("version") != SIGNAL_SCHEMA:
        return None, "malformed"
    signal_id = data.get("signal_id")
    if not isinstance(signal_id, str) or not signal_id.strip():
        return None, "malformed"
    action = data.get("action")
    if not isinstance(action, str) or action not in VALID_ACTIONS:
        return None, "malformed"
    issued_raw = data.get("issued_at")
    if not isinstance(issued_raw, str):
        return None, "malformed"
    try:
        issued_at = datetime.fromisoformat(issued_raw)
    except ValueError:
        return None, "malformed"
    if issued_at.tzinfo is None:
        return None, "malformed"
    now_utc = now.astimezone(timezone.utc)
    age = (now_utc - issued_at.astimezone(timezone.utc)).total_seconds()
    if age >= max_age_sec:
        return None, "stale"
    if age < -CLOCK_SKEW_SEC:
        return None, "malformed"
    direction = str(data.get("direction") or "").strip().lower()
    if direction not in ("bearish", "bullish"):
        direction = ""
    return {
        "signal_id": signal_id.strip(),
        "action": action,
        "issued_at": issued_at.isoformat(),
        "severity": str(data.get("severity") or ""),
        "source": str(data.get("source") or ""),
        "reason": str(data.get("reason") or ""),
        "direction": direction,
    }, ""


def _vote_files_error(base_path: str) -> bool:
    """True when a vote file exists but cannot be parsed as JSON."""
    if not base_path:
        return False
    stem, ext = os.path.splitext(str(base_path))
    for fpath in glob.glob(f"{stem}_*{ext}"):
        data, state = _read_json_shared(fpath)
        if state == "error":
            return True
        if state == "ok" and not isinstance(data, dict):
            return True
    return False


def refresh_context(
    paths: dict[str, str] | None,
    *,
    overlay: dict | None = None,
    now: datetime | None = None,
    max_signal_age_sec: int = 900,
) -> dict[str, Any]:
    """One cache snapshot. Never raises. Does not touch trading state."""
    moment = _now_tpe(now)
    captured = moment.isoformat(timespec="seconds")
    paths = paths or {}
    vote_path = str(paths.get("news_regime_vote_path") or "")
    signal_path = str(paths.get("news_signal_path") or "")
    events_path = str(paths.get("news_events_path") or "")
    if not vote_path and not signal_path and not events_path:
        snap = empty_context(status=STATUS_UNCONFIGURED)
        snap["overlay"] = _redact(overlay) if overlay else None
        snap["captured_at"] = captured
        return snap

    status = STATUS_NONE
    votes: dict[str, Any] = {}
    signal = None
    calendar = None
    saw_data = False
    try:
        if vote_path:
            if _vote_files_error(vote_path):
                status = STATUS_ERROR
            night = upcoming_night_session(moment)
            tonight = night.key if night is not None else ""
            pending = read_pending_votes(
                vote_path, tonight, read_json=read_json) or {}
            votes = _redact(pending)
            if votes:
                saw_data = True

        if signal_path:
            data, state = _read_json_shared(signal_path)
            if state == "error":
                status = STATUS_ERROR
            elif state == "ok":
                parsed, reason = _parse_signal_dict(
                    data, moment, int(max_signal_age_sec or 900))
                if reason == "malformed":
                    status = STATUS_ERROR
                elif parsed is not None:
                    signal = _redact(parsed)
                    saw_data = True

        if events_path:
            data, state = _read_json_shared(events_path)
            if state == "error":
                status = STATUS_ERROR
            elif state == "ok":
                events, err = parse_events(data)
                if err and not events:
                    status = STATUS_ERROR
                act = active_event(events, now=moment, min_severity="high")
                if act is not None:
                    calendar = {
                        "date": act.date,
                        "name": redact_report_text(act.name),
                        "severity": act.severity,
                        "sessions": list(act.sessions),
                    }
                    saw_data = True
                elif events:
                    saw_data = True
    except Exception:
        status = STATUS_ERROR

    if status != STATUS_ERROR and saw_data:
        status = STATUS_OK
    return {
        "votes": votes,
        "signal": signal,
        "calendar": calendar,
        "overlay": _redact(overlay) if overlay else None,
        "captured_at": captured,
        "status": status,
    }
