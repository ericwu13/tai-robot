"""One Discord notice per trading day when scorecard reconciliation mismatches.

Alert only. The live tick posts from ``generate_due`` after that day is
written, using the in-memory doc. A matching or unavailable day does no
file I/O here. The marker is checked only when a mismatch doc is in hand,
and written after a confirmed send. An unknown or timeout outcome follows
``monthly_netting.maybe_post_finished_month``: the marker is written so a
later attempt cannot duplicate the notice.

Never raises. A Discord failure is logged and ignored.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any, Callable

from src.utils import fileio

logger = logging.getLogger(__name__)

_MISMATCH = "mismatch"


def posted_marker(log_dir: str, trading_day: str) -> str:
    """``scorecards/<day>.recon-mismatch.posted``, beside the scorecard."""
    from src.scorecard.generate import scorecards_dir
    return os.path.join(scorecards_dir(log_dir), f"{trading_day}.recon-mismatch.posted")


def render_notice(trading_day: str, recon: dict[str, Any], scorecard_name: str) -> str:
    """Day, account-vs-ledger numbers, and the scorecard file name."""
    checked = recon.get("checked") if isinstance(recon.get("checked"), dict) else {}
    lines = [
        f"Scorecard reconciliation mismatch {trading_day}",
        f"scorecard {scorecard_name}",
    ]
    net = checked.get("net_pnl") if isinstance(checked.get("net_pnl"), dict) else None
    if net is not None:
        lines.append(
            f"account net {net.get('rights')} ledger net {net.get('scorecard')} "
            f"delta {net.get('delta')}"
        )
    fees = checked.get("fees_tax") if isinstance(checked.get("fees_tax"), dict) else None
    if fees is not None:
        lines.append(
            f"account fees_tax {fees.get('rights')} ledger fees_tax {fees.get('scorecard')} "
            f"delta {fees.get('delta')}"
        )
    position = checked.get("position") if isinstance(checked.get("position"), dict) else None
    if position is not None:
        lines.append(
            f"account position {position.get('broker')} "
            f"ledger position {position.get('coordinator')}"
        )
    for row in recon.get("mismatches") or []:
        if not isinstance(row, dict):
            continue
        lines.append(
            f"{row.get('layer')} {row.get('key')} "
            f"ledger {row.get('expected')} account {row.get('actual')} "
            f"delta {row.get('delta')}"
        )
    text = "\n".join(lines).strip()
    if len(text) > 1900:
        text = text[:1897] + "..."
    return text


def post_notice(text: str, settings_path: str) -> str:
    """``ok``, ``fail``, or ``unknown``. Same channel and ``_deliver`` path as the monthly post."""
    if not settings_path or not os.path.isfile(settings_path):
        return "fail"
    try:
        import yaml
        raw = yaml.safe_load(fileio.open_shared_text(settings_path).read()) or {}
    except Exception:
        return "fail"
    note = raw.get("notifications") if isinstance(raw, dict) else {}
    if not isinstance(note, dict):
        return "fail"
    token = str(note.get("discord_bot_token") or "").strip()
    channel = str(note.get("discord_channel_id") or "").strip()
    daily = str(note.get("discord_daily_report_channel_id") or "").strip()
    if not token or not (daily or channel):
        return "fail"
    from src.live.discord_notify import DiscordNotifier
    notifier = DiscordNotifier(token, channel or daily, daily_report_channel_id=daily)
    target = daily or channel
    body = str(text or "").strip()
    box = {"outcome": "unknown"}

    def _run():
        try:
            box["outcome"] = "ok" if notifier._deliver(body, target) else "fail"
        except Exception:
            box["outcome"] = "fail"

    worker = threading.Thread(target=_run, name="recon-mismatch-discord", daemon=True)
    worker.start()
    worker.join(10.0)
    if worker.is_alive():
        return "unknown"
    return box["outcome"]


def maybe_post_mismatch(
    runtime: dict,
    trading_day: str,
    doc: dict,
    *,
    log: Callable[[str], None] | None = None,
) -> None:
    """Post once for this written day when reconciliation status is mismatch.

    ``trading_day`` is the day just written. This function does not read
    the wall clock. Never raises.
    """
    emit = log or (lambda msg: None)
    try:
        recon = doc.get("reconciliation") if isinstance(doc, dict) else None
        if not isinstance(recon, dict) or recon.get("status") != _MISMATCH:
            return
        log_dir = runtime["log_dir"]
        marker = posted_marker(log_dir, trading_day)
        if os.path.isfile(marker):
            return
        from src.scorecard.generate import scorecard_paths
        json_path, _fills = scorecard_paths(log_dir, trading_day)
        text = render_notice(trading_day, recon, os.path.basename(json_path))
        config = str(runtime.get("config_path") or "")
        settings = (
            os.path.join(os.path.dirname(os.path.abspath(config)), "settings.yaml")
            if config else ""
        )
        outcome = post_notice(text, settings)
        if outcome == "fail":
            emit(f"[SCORECARD] recon mismatch notice failed for {trading_day}")
            logger.warning("recon mismatch notice failed for %s", trading_day)
            return
        # Same unknown/timeout rule as monthly_netting.maybe_post_finished_month:
        # write the marker so a later attempt cannot duplicate the notice.
        fileio.atomic_write_text(marker, trading_day + "\n")
        if outcome == "unknown":
            emit(
                f"[SCORECARD] recon mismatch delivery unconfirmed for {trading_day}; "
                "marker written to avoid a duplicate"
            )
            return
        emit(f"[SCORECARD] recon mismatch notice posted for {trading_day}")
    except Exception as exc:
        try:
            emit(
                f"[SCORECARD] recon mismatch notice failed: "
                f"[{type(exc).__name__}] {exc}"
            )
        except Exception:
            pass
        logger.warning("recon mismatch notice failed", exc_info=True)
