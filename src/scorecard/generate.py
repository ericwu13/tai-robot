"""Post-close scorecard generator and offline CLI.

Triggered after the day session close once the post-close rights event
exists (auto / real) or after 13:45 (paper). Reads files on a background
thread, writes once, and catches up after a restart. A builder exception
is logged and never raised into the portfolio loop.

Does not import ``scripts.dashboard``, COM, or the Capital API.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from src.portfolio.config_loader import load_portfolio_config
from src.regime.switch_logic import _is_closed_day
from src.scorecard.build import (
    TZ_TPE,
    build_scorecard,
    load_exec_events,
    rights_after_close,
)
from src.utils import fileio

logger = logging.getLogger(__name__)

LOOKBACK_DAYS = 14
_LOCK = threading.Lock()
_IN_FLIGHT = False


def _tpe(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(TZ_TPE)
    if now.tzinfo is None:
        return now.replace(tzinfo=TZ_TPE)
    return now.astimezone(TZ_TPE)


def resolve_runtime_paths(config_path: str) -> dict[str, Any]:
    """Load ``portfolio.yaml`` and absolutise ``log_dir`` / ``state_dir``.

    Relative paths resolve against the config file's directory so the
    CLI does not depend on the process cwd.
    """
    risk_cfg, specs, _regime, opts = load_portfolio_config(config_path)
    config_dir = os.path.dirname(os.path.abspath(config_path))

    def _abs(value: str, default: str) -> str:
        raw = str(value or default)
        if os.path.isabs(raw):
            return os.path.abspath(raw)
        return os.path.abspath(os.path.join(config_dir, raw))

    log_dir = _abs(opts.get("log_dir"), os.path.join("data", "live"))
    state_dir = _abs(opts.get("state_dir"), os.path.join("data", "live", "_portfolio"))
    sleeves = []
    for spec in specs:
        sleeves.append({
            "sleeve_id": spec.sleeve_id,
            "strategy": spec.strategy_name,
            "mode": spec.execution_mode,
        })
    return {
        "config_path": os.path.abspath(config_path),
        "log_dir": log_dir,
        "state_dir": state_dir,
        "symbol": risk_cfg.symbol,
        "point_value": risk_cfg.point_value,
        "execution_mode": str(opts.get("execution_mode") or "paper"),
        "sleeves": sleeves,
    }


def scorecards_dir(log_dir: str) -> str:
    """``<parent of log_dir>/scorecards``."""
    return os.path.join(os.path.dirname(os.path.abspath(log_dir)), "scorecards")


def scorecard_paths(log_dir: str, trading_day: str) -> tuple[str, str]:
    folder = scorecards_dir(log_dir)
    return (
        os.path.join(folder, f"{trading_day}.json"),
        os.path.join(folder, f"{trading_day}.fills.jsonl"),
    )


def already_written(log_dir: str, trading_day: str) -> bool:
    json_path, fills_path = scorecard_paths(log_dir, trading_day)
    return os.path.isfile(json_path) and os.path.isfile(fills_path)


def write_scorecard(log_dir: str, trading_day: str, doc: dict, fills: list[dict]) -> tuple[str, str]:
    json_path, fills_path = scorecard_paths(log_dir, trading_day)
    fileio.atomic_write_json(json_path, doc)
    lines = "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
                    for row in fills)
    fileio.atomic_write_text(fills_path, lines)
    return json_path, fills_path


def day_close_dt(trading_day: str) -> datetime | None:
    try:
        day = datetime.strptime(trading_day, "%Y-%m-%d")
    except ValueError:
        return None
    return day.replace(hour=13, minute=45, tzinfo=TZ_TPE)


def day_is_closed(trading_day: str, now: datetime) -> bool:
    close = day_close_dt(trading_day)
    if close is None:
        return False
    if _is_closed_day(close.date()):
        return False
    return _tpe(now) >= close


def _needs_rights(runtime: dict) -> bool:
    if str(runtime.get("execution_mode") or "").lower() == "auto":
        return True
    return any(str(s.get("mode") or "") == "real" for s in runtime.get("sleeves") or [])


def rights_ready(state_dir: str, trading_day: str) -> bool:
    events, status, _skipped = load_exec_events(state_dir)
    if status != "ok" or not events:
        return False
    return rights_after_close(events, trading_day) is not None


def closed_days_to_generate(now: datetime, *, lookback: int = LOOKBACK_DAYS) -> list[str]:
    """Open TAIFEX dates whose 13:45 close is at or before ``now``."""
    moment = _tpe(now)
    out = []
    for back in range(lookback + 1):
        day = (moment.date() - timedelta(days=back))
        if _is_closed_day(day):
            continue
        key = day.isoformat()
        if day_is_closed(key, moment):
            out.append(key)
    out.sort()
    return out


def generate_day(
    runtime: dict,
    trading_day: str,
    *,
    now: datetime | None = None,
    overwrite: bool = False,
) -> dict | None:
    """Build and write one day. Returns the doc, or None when skipped."""
    log_dir = runtime["log_dir"]
    if not overwrite and already_written(log_dir, trading_day):
        return None
    doc, fills = build_scorecard(
        trading_day=trading_day,
        log_dir=log_dir,
        state_dir=runtime["state_dir"],
        symbol=runtime["symbol"],
        point_value=int(runtime["point_value"]),
        sleeves=list(runtime["sleeves"]),
        config_path=runtime.get("config_path") or "",
        now=now,
        execution_mode=runtime.get("execution_mode") or "",
    )
    write_scorecard(log_dir, trading_day, doc, fills)
    return doc


def generate_due(
    runtime: dict,
    *,
    now: datetime | None = None,
    log: Callable[[str], None] | None = None,
) -> list[str]:
    """Write every due closed day that is not already on disk."""
    moment = _tpe(now)
    written = []
    emit = log or (lambda msg: logger.info("%s", msg))
    for day in closed_days_to_generate(moment):
        if already_written(runtime["log_dir"], day):
            continue
        if not day_is_closed(day, moment):
            continue
        if _needs_rights(runtime) and not rights_ready(runtime["state_dir"], day):
            continue
        try:
            doc = generate_day(runtime, day, now=moment, overwrite=False)
        except Exception as exc:
            emit(f"[SCORECARD] build failed for {day}: [{type(exc).__name__}] {exc}")
            logger.warning("scorecard build failed for %s", day, exc_info=True)
            continue
        if doc is not None:
            written.append(day)
            emit(f"[SCORECARD] wrote {day} status={doc.get('status')}")
            # Mismatch notice uses this in-memory doc. A tick that writes
            # nothing never reaches here, so it does no marker or settings
            # read. The notice never raises into generate_due.
            try:
                from src.scorecard.recon_notice import maybe_post_mismatch
                maybe_post_mismatch(runtime, day, doc, log=emit)
            except Exception as exc:
                emit(
                    f"[SCORECARD] recon mismatch notice failed: "
                    f"[{type(exc).__name__}] {exc}"
                )
                logger.warning("recon mismatch notice failed", exc_info=True)
    # Once-per-day scorecard job. The live tick calls this from
    # maybe_generate_from_tick. Snapshot and monthly post are guarded
    # calls after the writes and never raise into the caller.
    try:
        from src.scorecard.monthly_netting import (
            maybe_post_finished_month, maybe_write_daily_snapshot,
        )
        maybe_write_daily_snapshot(runtime, now=moment, log=emit)
        maybe_post_finished_month(runtime, now=moment, log=emit)
    except Exception as exc:
        emit(f"[MONTHLY] post failed: [{type(exc).__name__}] {exc}")
        logger.warning("monthly netting post failed", exc_info=True)
    return written


def maybe_generate_from_tick(
    config_path: str | None = None,
    *,
    runtime: dict | None = None,
    now: datetime | None = None,
    log: Callable[[str], None] | None = None,
    background: bool = True,
) -> None:
    """Slow-tick hook. Never raises. Optionally runs on a daemon thread."""
    emit = log or (lambda msg: logger.info("%s", msg))

    def _run() -> None:
        global _IN_FLIGHT
        try:
            rt = runtime if runtime is not None else resolve_runtime_paths(config_path or "")
            generate_due(rt, now=now, log=emit)
        except Exception as exc:
            try:
                emit(f"[SCORECARD] generator failed: [{type(exc).__name__}] {exc}")
            except Exception:
                pass
            logger.warning("scorecard generator failed", exc_info=True)
        finally:
            with _LOCK:
                _IN_FLIGHT = False

    if not background:
        _run()
        return

    global _IN_FLIGHT
    with _LOCK:
        if _IN_FLIGHT:
            return
        _IN_FLIGHT = True
    thread = threading.Thread(target=_run, name="scorecard-generate", daemon=True)
    thread.start()


def cli_main(args) -> int:
    """``run_bot_cli.py scorecard --config portfolio.yaml --day D``."""
    config = str(getattr(args, "config", "") or "")
    day = str(getattr(args, "day", "") or "")
    if not config or not day:
        print("error: --config and --day are required", flush=True)
        return 1
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        print(f"error: --day must be YYYY-MM-DD, got {day!r}", flush=True)
        return 1
    if not os.path.isfile(config):
        print(f"error: config not found: {config}", flush=True)
        return 1
    try:
        runtime = resolve_runtime_paths(config)
        doc = generate_day(runtime, day, overwrite=True)
    except Exception as exc:
        print(f"error: scorecard failed: [{type(exc).__name__}] {exc}", flush=True)
        return 1
    json_path, fills_path = scorecard_paths(runtime["log_dir"], day)
    status = (doc or {}).get("status") if doc else "skipped"
    print(f"wrote {json_path}")
    print(f"wrote {fills_path}")
    print(f"status {status}")
    from src.scorecard.monthly_netting import (
        maybe_post_finished_month, maybe_write_daily_snapshot, write_config_snapshot,
    )
    # CLI day is the requested TAIFEX day. The daily job uses the record clock.
    write_config_snapshot(config, runtime["log_dir"], day)
    # Gate the monthly post with the requested day, not a history scan.
    stamp = datetime.strptime(day, "%Y-%m-%d").replace(hour=14, tzinfo=TZ_TPE)
    maybe_post_finished_month(runtime, now=stamp)
    return 0
