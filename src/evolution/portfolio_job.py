"""Weekly evolution for the PortfolioCoordinator's sleeves, as an offline job.

Until 2026-12-07 every per-bot bot ran the Saturday pipeline inside its
own process (``BacktestApp._check_weekly_evolution``). The live fleet is
now one ``PortfolioCoordinator`` with no evolution path, so this job runs
the SAME pipeline (``BacktestApp._bot_evolution`` →
``_start_evolution_pipeline``) once per sleeve, in a separate process:

* No COM and no Capital API login (a second SKCOM login on the account
  is forbidden). Validation uses the sleeves' own 1-min CSVs, merged
  across sleeve dirs per symbol and aggregated to each strategy's
  timeframe (D14). No Tk root either.
* Nothing is written under ``data/live``. ``session.json`` and
  ``bars_1m_*.csv`` are copied out with ``fileio.open_shared`` (one read
  per file, share-delete, never a held handle) into a snapshot dir that
  is removed at the end. ``.lock`` files are never created, deleted or
  checked (``LiveRunner.check_lock`` deletes stale locks).
* Evolution state lives in ``<state root>/<sleeve_id>/`` (default
  ``data/evolution/portfolio`` beside ``data/live``): history, sources,
  weekly slot, watermark, knob_not_applicable, baseline, memory and a
  per-sleeve ``changelog.json`` (retire-streak markers). The first run
  copies (never moves) those files from the sleeve dir and the global
  changelog, so history and the #188 streak continue.
* The pipeline's host is ``PortfolioEvolutionHost``: the duck-typed
  BacktestApp the evolution tests already drive (``tests/
  test_evolution_history.py::_validation_app``), with the real methods
  bound to it. ``OfflineSleeveRunner`` stands in for the LiveRunner: a
  real sleeve reports ``trading_mode="auto"`` (absolute gate), a paper
  sleeve ``"paper"`` (the configured paper gate).
* Saturday mode is forced to ``propose``: a PASS records evidence and
  posts; nothing is applied, saved, or promoted (Phase 1).

Window: start only in ``is_post_close_evolution_window`` (Saturday from
05:05 TPE) unless ``--dry-run``, never while the market is open, no new
sleeve after Sunday 20:00 TPE, abort by Monday 07:00 TPE (both earlier if
the next session opens sooner). The market checks always read the real
clock; ``--now`` (dry run) moves only the window, the ISO week and the
stamps. A job latch per ISO week (``portfolio_job.json``: ``done`` only
when an unfiltered run leaves every sleeve's slot done, else ``partial``)
plus each sleeve's weekly slot keep a rerun to the unfinished sleeves.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import traceback
import time
import types
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from pathlib import Path

from src.evolution.history import (
    HISTORY_FILENAME,
    SOURCES_DIRNAME,
    evolution_history_path,
    load_evolution_history,
)
from src.evolution.knobs import KNOB_NOT_APPLICABLE_FILENAME
from src.evolution.memory import MEMORY_FILENAME
from src.evolution.notify import (
    BASELINE_FILENAME,
    WATERMARK_FILENAME,
    WEEKLY_SLOT_FILENAME,
    _tpe,
    is_post_close_evolution_window,
    mark_weekly_slot,
    weekly_slot_key,
    weekly_slot_taken,
)
from src.evolution.research_team import SHADOW_LEDGER_FILENAME
from src.utils import fileio

JOB_LATCH_FILENAME = "portfolio_job.json"
SEED_MARKER_FILENAME = "seeded_from.json"
CHANGELOG_FILENAME = "changelog.json"
SNAPSHOT_DIRNAME = "_snapshot"
DRYRUN_DIRNAME = "dryrun"
# Copied once from the sleeve dir. Everything the per-bot pipeline kept
# in its bot dir; ``evolution_sources/`` is copied file by file.
SEED_FILES = (
    HISTORY_FILENAME,
    WEEKLY_SLOT_FILENAME,
    WATERMARK_FILENAME,
    KNOB_NOT_APPLICABLE_FILENAME,
    BASELINE_FILENAME,
    MEMORY_FILENAME,
    SHADOW_LEDGER_FILENAME,
)
LAST_SLEEVE_START = dt_time(20, 0)   # Sunday, TPE
ABORT_AT = dt_time(7, 0)             # Monday, TPE
# Never run into the next session: stop this long before it opens.
OPEN_MARGIN = timedelta(minutes=15)
CANCEL_GRACE_S = 120.0
POLL_S = 2.0

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_REFUSED = 4
EXIT_ABORTED = 6
EXIT_CRASHED = 8
# A latch's recorded process start vs. the live pid's: further apart than
# this and the pid was reused by another process.
_CREATE_TIME_TOLERANCE_S = 2.0

# BacktestApp methods the pipeline calls on its host, bound unchanged.
_BORROWED = (
    "_bot_evolution",
    "_gather_analysis_payload",
    "_build_review_timeframe_line",
    "_ensure_chat_client",
    "_evolution_capital_base",
    "_build_evolution_context",
    "_start_evolution_pipeline",
    "_maybe_launch_structural",
    "_write_saturday_proposal",
    "_structural_bot_id",
    "_structural_ledger_path",
)


# ── paths and plans ──────────────────────────────────────────────────


def default_state_root(log_dir: str) -> str:
    """``data/evolution/portfolio`` beside ``data/live`` (absolute)."""
    return os.path.join(
        os.path.dirname(os.path.abspath(log_dir)), "evolution", "portfolio")


def is_inside(path: str, parent: str) -> bool:
    """True when ``path`` is ``parent`` or below it (case-insensitive on Windows)."""
    a = os.path.normcase(os.path.abspath(path))
    b = os.path.normcase(os.path.abspath(parent))
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:  # different drives
        return False


@dataclass
class SleevePlan:
    sleeve_id: str
    strategy_name: str
    symbol: str
    real: bool
    sleeve_dir: str
    state_dir: str
    kwargs: dict = field(default_factory=dict)
    skip: str = ""
    family: str = ""
    allowed_sessions: tuple[str, ...] = ("DAY", "NIGHT")


def plan_sleeves(specs, opts: dict, state_root: str,
                 only: list[str] | None = None) -> list[SleevePlan]:
    """One plan per configured sleeve, in config order.

    The sleeve dir is the one the coordinator's LiveRunner writes,
    ``LiveRunner.bot_dir_for(log_dir, symbol, sleeve_id)`` (it ignores
    ``spec.bot_dir``). Disabled and
    regime-leg sleeves get a ``skip`` reason (the per-bot pipeline never
    ran on regime bots).
    """
    from src.live.live_runner import LiveRunner
    log_dir = opts.get("log_dir") or os.path.join("data", "live")
    wanted = set(only or [])
    out: list[SleevePlan] = []
    for spec in specs:
        if wanted and spec.sleeve_id not in wanted:
            continue
        sleeve_dir = LiveRunner.bot_dir_for(log_dir, spec.symbol, spec.sleeve_id)
        skip = ""
        if not spec.enabled:
            skip = "sleeve disabled in the config"
        elif not getattr(spec, "evolve", True):
            skip = "evolve: false in the config"
        elif spec.long_strategy or spec.short_strategy:
            skip = "regime-leg sleeve (evolution never ran on regime bots)"
        out.append(SleevePlan(
            sleeve_id=spec.sleeve_id,
            strategy_name=spec.strategy_name,
            symbol=spec.symbol,
            real=(spec.execution_mode == "real"),
            sleeve_dir=os.path.abspath(sleeve_dir),
            state_dir=os.path.join(state_root, spec.sleeve_id),
            kwargs=dict(spec.strategy_kwargs or {}),
            skip=skip,
            family=str(getattr(spec, "family", "") or ""),
            allowed_sessions=tuple(
                getattr(spec, "allowed_sessions", None) or ("DAY", "NIGHT")
            ),
        ))
    return out


# ── window, deadlines, latch ─────────────────────────────────────────


def _next_open(now: datetime) -> datetime | None:
    from src.live.live_runner import _next_session_open
    return _next_session_open(now)


def job_deadlines(start: datetime) -> tuple[datetime, datetime]:
    """``(last sleeve start, hard abort)`` for a job started at ``start`` (TPE).

    A weekend start: Sunday 20:00 and Monday 07:00 of that weekend. Both
    are pulled earlier when the next session opens sooner (minus
    ``OPEN_MARGIN``), which is what bounds a weekday ``--dry-run``.
    """
    start = _tpe(start)
    tz = start.tzinfo
    nxt = _next_open(start)
    if start.weekday() in (5, 6):
        sunday = start.date() + timedelta(days=6 - start.weekday())
        last = datetime.combine(sunday, LAST_SLEEVE_START, tz)
        abort = datetime.combine(sunday + timedelta(days=1), ABORT_AT, tz)
    else:
        last = abort = start + timedelta(days=16)
    if nxt is not None:
        abort = min(abort, nxt - OPEN_MARGIN)
    last = min(last, abort)
    return last, abort


def real_open_cap(real_now: datetime) -> datetime | None:
    """``OPEN_MARGIN`` before the next session open after ``real_now``."""
    nxt = _next_open(_tpe(real_now))
    return None if nxt is None else nxt - OPEN_MARGIN


def market_refusal(real_now: datetime) -> str:
    """Why nothing may run at real time ``real_now``, or ``""``.

    Always the real clock: ``--now`` never reaches this check.
    """
    from src.live.live_runner import is_market_open
    real = _tpe(real_now)
    if is_market_open(real):
        return "the market is open; the job never runs beside a live session"
    cap = real_open_cap(real)
    if cap is not None and real >= cap:
        return "the next session opens within 15 minutes (real clock)"
    return ""


def start_refusal(now: datetime, *, dry_run: bool,
                  real_now: datetime | None = None) -> str:
    """Why the job must not start now, or ``""``.

    ``now`` (``--now`` in a dry run) drives the window and the last-start
    check. The market checks use ``real_now`` (defaults to ``now``).
    """
    now = _tpe(now)
    refusal = market_refusal(now if real_now is None else real_now)
    if refusal:
        return refusal
    if not dry_run and not is_post_close_evolution_window(now):
        return ("outside the Saturday post-close window (Saturday from 05:05 "
                "TPE); use --dry-run to run now")
    last, _abort = job_deadlines(now)
    if now >= last:
        return ("past the last sleeve start "
                f"({last:%Y-%m-%d %H:%M} TPE)")
    return ""


def _latch_path(root: str) -> str:
    return os.path.join(root, JOB_LATCH_FILENAME)


def read_job_latch(root: str) -> dict | None:
    try:
        with open(_latch_path(root), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_job_latch(root: str, week: str, state: str, now: datetime,
                    **extra) -> None:
    os.makedirs(root, exist_ok=True)
    path = _latch_path(root)
    tmp = f"{path}.{os.getpid()}.tmp"
    data = {"week": week, "state": state, "pid": os.getpid(),
            "at": _tpe(now).strftime("%Y-%m-%d %H:%M:%S")}
    created = _process_create_time(os.getpid())
    if created is not None:
        # Lets a later run tell this job from a process that reused its pid.
        data["proc_started"] = created.isoformat(timespec="milliseconds")
    data.update(extra)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def _pid_alive(pid: int) -> bool:
    try:
        from src.live.live_runner import LiveRunner
        return bool(LiveRunner._pid_alive(int(pid)))
    except Exception:
        return False


def _process_create_time(pid: int) -> datetime | None:
    try:
        from src.live.headless import process_create_time
        return process_create_time(pid)
    except Exception:
        return None


def latch_owner_running(data: dict, *, pid_alive=None,
                        create_time=None) -> bool:
    """True when the process that wrote a latch may still be running.

    The pid must be alive. When the latch recorded its process start
    (``proc_started``) and the live pid's start can be read, the two must
    match: a mismatch means Windows reused the pid after a hard crash.
    Either side missing or unreadable leaves the pid check in charge, so
    an old latch or an unreadable clock still keeps a second job out.
    A pid reused by a process this account cannot open (another user,
    elevated) reads as alive with no start time, so it still blocks: the
    same fail-closed trade-off as the dashboard's ``headless_live``.
    """
    pid_alive = pid_alive or _pid_alive
    create_time = create_time or _process_create_time
    try:
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or not pid_alive(pid):
        return False
    recorded = data.get("proc_started")
    if not isinstance(recorded, str) or not recorded:
        return True
    try:
        started = datetime.fromisoformat(recorded)
        created = create_time(pid)
    except Exception:
        return True
    if not isinstance(created, datetime):
        return True
    # Naive means UTC on both sides (headless.process_create_time is aware).
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return abs((created - started).total_seconds()) <= _CREATE_TIME_TOLERANCE_S


def job_latch_refusal(root: str, week: str, *, pid_alive=None,
                      create_time=None) -> str:
    """Why this ISO week's job must not run again, or ``""``.

    ``done`` for the week (every sleeve's slot done) → refuse. Any other
    state whose writer is still running → refuse: a ``started`` job, or
    one that already wrote ``partial``/``aborted``/``crashed`` and is still
    posting its summary (an aborted worker may outlive the grace until
    that process exits). Otherwise run again — including a ``started``
    latch whose pid now belongs to another process — and skip each sleeve
    whose slot is ``done``.
    """
    data = read_job_latch(root)
    if not data or str(data.get("week", "")) != week:
        return ""
    if data.get("state") == "done":
        return f"the portfolio job already finished {week} ({data.get('at', '')})"
    pid = data.get("pid")
    if pid and int(pid) != os.getpid() \
            and latch_owner_running(data, pid_alive=pid_alive,
                                    create_time=create_time):
        return f"another portfolio job (pid {pid}) is running {week}"
    return ""


def dead_run_note(data: dict | None, week: str) -> str:
    """A line for the summary when this week's last run died mid-job.

    Called only after ``job_latch_refusal`` let this run start, so a
    ``started`` latch for the week here belongs to a run that is gone: it
    never wrote its own summary or final state.
    """
    if not data or str(data.get("week", "")) != week \
            or data.get("state") != "started" or data.get("pid") == os.getpid():
        return ""
    return (f"the previous run (pid {data.get('pid')}, started "
            f"{data.get('at', '?')} TPE) ended without finishing; "
            "its unfinished sleeves are retried now")


# ── copies out of data/live ──────────────────────────────────────────


def _write_bytes(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _copy_shared(src: str, dst: str) -> bool:
    """One share-delete read of ``src`` into ``dst``. False when unreadable."""
    data = fileio.read_bytes(src)
    if data is None:
        return False
    _write_bytes(dst, data)
    return True


def seed_state_dir(plan: SleevePlan, *, changelog_src: str,
                   display_name: str, now: datetime) -> list[str]:
    """Copy the per-bot evolution files into the sleeve's state dir, once.

    Copy only: the sleeve dir is never written. A file that already exists
    in the state dir is never overwritten, and after the first seed the
    marker stops any further copy, so this is idempotent. The global
    changelog's rows for ``display_name`` seed the sleeve's own changelog
    (the retire streak reads them). Returns the copied names.
    """
    state = plan.state_dir
    marker = os.path.join(state, SEED_MARKER_FILENAME)
    os.makedirs(state, exist_ok=True)
    copied: list[str] = []
    seeded_log = _seed_changelog(state, changelog_src, display_name)
    if seeded_log:
        copied.append(seeded_log)
    if os.path.exists(marker):
        return copied
    for name in SEED_FILES:
        src = os.path.join(plan.sleeve_dir, name)
        dst = os.path.join(state, name)
        if os.path.isfile(src) and not os.path.exists(dst):
            if _copy_shared(src, dst):
                copied.append(name)
    src_sources = os.path.join(plan.sleeve_dir, SOURCES_DIRNAME)
    if os.path.isdir(src_sources):
        for entry in sorted(os.listdir(src_sources)):
            if not entry.endswith(".py"):
                continue
            dst = os.path.join(state, SOURCES_DIRNAME, entry)
            if not os.path.exists(dst) and _copy_shared(
                    os.path.join(src_sources, entry), dst):
                copied.append(f"{SOURCES_DIRNAME}/{entry}")
    with open(marker, "w", encoding="utf-8") as f:
        json.dump({"sleeve_dir": plan.sleeve_dir, "strategy": display_name,
                   "copied": copied,
                   "at": _tpe(now).strftime("%Y-%m-%d %H:%M:%S")},
                  f, indent=2, ensure_ascii=False)
    return copied


def _seed_changelog(state: str, changelog_src: str, display_name: str) -> str:
    """Seed the sleeve changelog from the global one, once. ``""`` if not.

    Kept apart from the file marker: while the source is missing nothing
    is recorded, so a later run with ``--changelog`` still seeds it.
    """
    dst_log = os.path.join(state, CHANGELOG_FILENAME)
    if os.path.exists(dst_log) or not changelog_src \
            or not os.path.isfile(changelog_src):
        return ""
    rows = fileio.read_json(changelog_src)
    if not isinstance(rows, list):
        return ""
    mine = [r for r in rows
            if isinstance(r, dict) and r.get("strategy") == display_name]
    _write_bytes(dst_log, json.dumps(mine, indent=2, ensure_ascii=False)
                 .encode("utf-8"))
    return f"{CHANGELOG_FILENAME} ({len(mine)} rows)"


def snapshot_session(sleeve_dir: str, dest_dir: str) -> str:
    """Copy ``session.json`` out of the sleeve dir. ``""`` when absent."""
    src = os.path.join(sleeve_dir, "session.json")
    dst = os.path.join(dest_dir, "session.json")
    if os.path.isfile(src) and _copy_shared(src, dst):
        return dst
    return ""


def snapshot_bars(sleeve_dirs: list[str], dest_dir: str) -> int:
    """Merge the sleeves' ``bars_1m_*.csv`` into ``dest_dir``.

    All sleeves of a symbol see the same feed; their history depth
    differs (a sleeve copied from an older per-bot dir holds months more).
    Per day file the largest copy wins, so the merged series is the
    longest one available. Returns the number of day files written.
    """
    best: dict[str, tuple[int, str]] = {}
    for directory in sleeve_dirs:
        if not os.path.isdir(directory):
            continue
        for entry in os.listdir(directory):
            if not (entry.startswith("bars_1m_") and entry.endswith(".csv")):
                continue
            path = os.path.join(directory, entry)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if size > best.get(entry, (-1, ""))[0]:
                best[entry] = (size, path)
    written = 0
    for entry, (_size, path) in sorted(best.items()):
        if _copy_shared(path, os.path.join(dest_dir, entry)):
            written += 1
    return written


# ── strategy catalog helpers ─────────────────────────────────────────


def strategy_sources(strategies_dir: str) -> dict[str, str]:
    """Class name → source text for ``strategies/*.py`` (catalog order)."""
    from src.ai.code_sandbox import load_strategy_from_source
    out: dict[str, str] = {}
    if not strategies_dir or not os.path.isdir(strategies_dir):
        return out
    for p in sorted(Path(strategies_dir).glob("*.py")):
        if p.name.startswith("_"):
            continue
        try:
            text = p.read_text(encoding="utf-8")
            out[load_strategy_from_source(text).__name__] = text
        except Exception:
            continue
    return out


def display_name_for(cls, store_classes: set[str], strategies: dict) -> str:
    """The name the per-bot bot used for this class (history, changelog).

    A saved AI strategy was ``AI: <Class>``; a built-in is its
    ``STRATEGIES`` key; anything else is its class name.
    """
    name = cls.__name__
    if name in store_classes:
        return f"AI: {name}"
    for key, value in strategies.items():
        if getattr(value, "__name__", "") == name:
            return key
    return getattr(cls, "display_name", "") or name


# ── the offline host ─────────────────────────────────────────────────


class OfflineSleeveRunner:
    """The parts of a LiveRunner the evolution pipeline reads.

    ``bot_dir`` is the sleeve's evolution state dir (history, watermark,
    slot). ``evolution_bars_dir`` is the merged 1-min snapshot that
    ``_fallback_bars`` reads. ``get_bars`` is that series at the
    strategy's timeframe, as a live runner's aggregated bars are.
    """

    def __init__(self, *, strategy, symbol: str, point_value: int,
                 state_dir: str, bars_dir: str, session_path: str,
                 trading_mode: str, bars_1m: list):
        from src.backtest.broker import SimulatedBroker
        from src.backtest.engine import BacktestResult, strategy_primary_interval
        from src.evolution.forward_ledger import bars_for_strategy
        from src.live.live_runner import LiveState
        from src.live.session_store import load_session

        self.state = LiveState.RUNNING
        self.strategy = strategy
        self.symbol = symbol
        self.point_value = int(point_value)
        self.bot_dir = state_dir
        self.evolution_bars_dir = bars_dir
        self._session_path = session_path or None
        self.trading_mode = trading_mode
        self.target_interval = strategy_primary_interval(strategy) or 60
        self._bars = bars_for_strategy(strategy, bars_1m)
        session = load_session(session_path) if session_path else None
        broker_data = (session or {}).get("broker") or {}
        broker = SimulatedBroker.from_dict(broker_data) if broker_data \
            else SimulatedBroker(point_value=self.point_value)
        self._result = BacktestResult(
            strategy_name=strategy.name, broker=broker,
            bars_processed=len(self._bars))

    def get_result(self):
        return self._result

    def get_bars(self) -> list:
        return list(self._bars)


class _Var:
    def __init__(self, value: str):
        self._value = value

    def get(self) -> str:
        return self._value


class _Widget:
    def config(self, **_kwargs) -> None:
        return None


class _InlineRoot:
    """``root.after`` with no Tk: the worker's UI callbacks run inline.

    They only log here, so running them on the worker thread is safe.
    """

    def after(self, _delay, fn, *args):
        fn(*args)


class PortfolioEvolutionHost:
    """The BacktestApp surface ``_bot_evolution`` uses, with no Tk and no COM.

    The evolution methods themselves are BacktestApp's, bound to this
    object (``_BORROWED``), so the pipeline is the per-bot one. What
    differs is only what a GUI would show: chat and status lines go to
    the log, there is no API-key dialog, and the plan-only fallback (a
    payload too large for the auto-pipeline) is not sent to the model,
    because nobody reads a chat window here.
    """

    def __init__(self, *, runner: OfflineSleeveRunner, settings: dict,
                 display_name: str, sleeve_id: str, strategy_store,
                 source_map: dict[str, str], chat_client=None, log=None,
                 roster_strategies: dict[str, type] | None = None,
                 family_overrides: dict[str, str] | None = None):
        import run_backtest as rb
        self._rb = rb
        self._live_runner = runner
        self._settings = settings
        self._chat_client = chat_client
        self._REVIEW_SINGLE_SHOT_CHAR_LIMIT = rb.BacktestApp._REVIEW_SINGLE_SHOT_CHAR_LIMIT
        self._REVIEW_CHUNK_BATCH_SIZE = rb.BacktestApp._REVIEW_CHUNK_BATCH_SIZE
        self._quote_connected = False       # never an API fetch: no COM
        self._live_warmup_mode = False
        self._evo_fetch_cb = None
        self._trading_mode = runner.trading_mode
        self._last_bars: list = []
        self._last_result = None
        self._ai_strategy_source = None
        self._strategy_store = strategy_store
        self._source_map = dict(source_map)
        self._evolution_cancel = False
        self._evo_sample_snapshot = None
        self._evo_roster_strategies = dict(roster_strategies) if roster_strategies else None
        self._evo_family_overrides = dict(family_overrides) if family_overrides else None
        self._evo_regime_history_rows: tuple = ()
        self.strategy_var = _Var(display_name)
        self.root = _InlineRoot()
        self.btn_send = self.btn_api = self.btn_tv = _Widget()
        self.sleeve_id = sleeve_id
        self._log_fn = log or rb._log
        for name in _BORROWED:
            setattr(self, name, types.MethodType(getattr(rb.BacktestApp, name), self))

    def _say(self, text: str) -> None:
        try:
            self._log_fn(f"[{self.sleeve_id}] {text}")
        except Exception:
            pass

    def _append_chat(self, role, text, transient=False, **_kwargs) -> None:
        text = str(text)
        if role == "user":
            text = text.splitlines()[0][:200] + f" … ({len(text)} chars)"
        self._say(f"{role}: {text}")

    def set_status(self, msg) -> None:
        self._say(f"status: {msg}")

    def _on_chat_response(self, plan) -> None:
        self._say(f"model: {str(plan)[:2000]}")

    def _on_chat_error(self, msg) -> None:
        self._say(f"error: {msg}")

    def _remove_last_system_line(self) -> None:
        return None

    def _show_api_key_dialog(self) -> None:
        self._say("no API key for the configured AI provider")

    def _fetch_next_chunk(self) -> None:  # pragma: no cover - guarded off
        raise RuntimeError("the portfolio evolution job never fetches API bars")

    def _dispatch_trade_analysis(self, preamble, trade_lines, source_section,
                                 total_trades, label, call_site) -> None:
        self._say(f"plan-only review not sent ({total_trades} trades): "
                  "nobody reads a chat window in the offline job")

    def _resolve_strategy_source(self, strategy_name, strategy_cls) -> str:
        if strategy_cls is not None:
            text = self._source_map.get(strategy_cls.__name__)
            if text:
                return text
        return self._rb.BacktestApp._resolve_strategy_source(
            self, strategy_name, strategy_cls)


# ── one sleeve ───────────────────────────────────────────────────────


@dataclass
class SleeveOutcome:
    sleeve_id: str
    gate: str
    status: str
    reason_kind: str = ""
    detail: str = ""
    seconds: float = 0.0


def _wait_for_worker(rb, key: str, host, *, expired, poll_s: float,
                     grace_s: float, sleep=time.sleep) -> bool:
    """Block until the pipeline releases ``key``. False when it was aborted.

    When ``expired()`` turns true (the deadline, the real clock near the
    next open, or a STOP file) the grid child is cancelled the
    way the GUI stop does it (``_evolution_cancel``); a worker still busy
    after ``grace_s`` (a model call in flight) is left to die with the
    process. Its weekly slot stays ``started``, so it is retried later.
    """
    while rb._evolution_running(key):
        if expired():
            _cancel_worker(rb, key, host, poll_s=poll_s, grace_s=grace_s,
                           sleep=sleep)
            return False
        sleep(poll_s)
    return True


def _cancel_worker(rb, key: str, host, *, poll_s: float, grace_s: float,
                   sleep=time.sleep) -> None:
    """Cancel the pipeline like the GUI stop, then wait up to ``grace_s``."""
    host._evolution_cancel = True
    end = time.monotonic() + grace_s
    while rb._evolution_running(key) and time.monotonic() < end:
        sleep(poll_s)


def _new_rows(state_dir: str, before: int) -> list[dict]:
    rows = load_evolution_history(evolution_history_path(state_dir))
    return rows[before:]


# ── the job ──────────────────────────────────────────────────────────


@dataclass
class JobOptions:
    config: str
    state_dir: str = ""
    dry_run: bool = False
    discord: bool = True
    sleeves: list[str] = field(default_factory=list)
    changelog: str = ""


def _strategy_store(strategies_dir: str):
    from src.ai.strategy_store import StrategyStore

    class _ReadOnlyStore:
        """StrategyStore's reads, without its makedirs or index writes."""

        def __init__(self, directory: str):
            self._inner = None
            if directory and os.path.isdir(directory):
                self._inner = StrategyStore(directory)

        def list_strategies(self) -> list[dict]:
            return self._inner.list_strategies() if self._inner else []

        def load_source(self, class_name: str):
            return self._inner.load_source(class_name) if self._inner else None

    return _ReadOnlyStore(strategies_dir)


def _make_notifier(settings: dict, sleeve_id: str, symbol: str):
    token = str(settings.get("discord_bot_token") or "").strip()
    channel = str(settings.get("discord_channel_id") or "").strip()
    if not token or not channel:
        return None
    from src.live.discord_notify import DiscordNotifier
    return DiscordNotifier(
        token, channel, bot_name=sleeve_id, symbol=symbol,
        evolution_channel_id=str(
            settings.get("discord_evolution_channel_id") or ""))


def _flush(notifier) -> None:
    if notifier is None:
        return
    try:
        notifier.flush(timeout_s=10.0)
    except Exception:
        pass


def _dry_run_lane(settings: dict, root: str) -> dict:
    """Lane settings whose ledger is a fresh copy under the dry-run root.

    A dry run must not reserve the real monthly structural slot.
    """
    import run_backtest as rb
    real = rb.BacktestApp._structural_ledger_path(types.SimpleNamespace(_settings=settings))
    lane = dict(settings.get("evolution_structural_lane") or {})
    dry = os.path.join(root, "structural_lane.json")
    os.makedirs(root, exist_ok=True)
    if os.path.normcase(os.path.abspath(real)) == os.path.normcase(dry):
        return lane
    if os.path.exists(dry):
        os.remove(dry)
    if os.path.exists(real):
        _copy_shared(str(real), dry)
    lane["ledger_path"] = dry
    return lane


# Changelog redirects left open for a worker that outlived an abort.
_KEPT_REDIRECTS: list = []


def _slot_done(state_dir: str, week: str) -> bool:
    """True when the sleeve's weekly slot is ``done`` for ``week``.

    A ``started`` slot is retried at once: the job latch already keeps a
    second job out, so the per-bot started-guard window is not needed.
    """
    return weekly_slot_taken(state_dir, week, guard_s=0)


def run_job(opts: JobOptions, *, now_fn=None, real_clock=None,
            settings: dict | None = None,
            catalog: dict | None = None, chat_factory=None,
            notifier_factory=None, log=None, sleep=time.sleep,
            poll_s: float = POLL_S, grace_s: float = CANCEL_GRACE_S) -> int:
    """Run the weekly pipeline once per sleeve. Returns a process exit code.

    ``real_clock`` returns real TPE now (default ``rb._taipei_now``). It
    alone drives the market-open refusal and the next-open abort.
    ``now_fn`` (default: the real clock; ``--now`` in a dry run) drives
    only the window, the ISO week and the stamps. ``settings``,
    ``catalog``, ``chat_factory(sleeve_id)`` and
    ``notifier_factory(sleeve_id, symbol)`` default to the install's
    settings.yaml, ``build_strategy_catalog``, the configured model client
    and a DiscordNotifier for ``discord_evolution_channel_id``.
    """
    import run_backtest as rb
    from src.daily_report.changelog import changelog_redirected
    from src.live.headless import stop_requested
    from src.portfolio.config_loader import load_portfolio_config

    log = log or rb._log
    real_clock = real_clock or (lambda: rb._taipei_now())
    now_fn = now_fn or real_clock
    start = _tpe(now_fn())
    real_start = _tpe(real_clock())

    risk_cfg, specs, _regime, ropts = load_portfolio_config(opts.config)
    log_dir = os.path.abspath(ropts.get("log_dir") or os.path.join("data", "live"))
    root = os.path.abspath(opts.state_dir or default_state_root(log_dir))
    if opts.dry_run:
        root = os.path.join(root, DRYRUN_DIRNAME)
    if is_inside(root, log_dir):
        log(f"EVO portfolio: refused — the state dir {root} is inside {log_dir}; "
            "nothing may be written under data/live")
        return EXIT_USAGE

    settings = dict(settings if settings is not None else rb._load_settings())
    if not settings.get("evolution_auto_pipeline", True):
        log("EVO portfolio: evolution.auto_pipeline is off — nothing to do")
        return EXIT_OK
    # Phase 1 records and posts only: a PASS is never applied or promoted.
    settings["evolution_saturday_mode"] = "propose"

    refusal = start_refusal(start, dry_run=opts.dry_run, real_now=real_start)
    if refusal:
        log(f"EVO portfolio: not started — {refusal}")
        return EXIT_REFUSED
    week = weekly_slot_key(start)
    if not opts.dry_run:
        refusal = job_latch_refusal(root, week)
        if refusal:
            log(f"EVO portfolio: not started — {refusal}")
            return EXIT_OK
    last_start, abort_at = job_deadlines(start)
    if opts.dry_run:
        settings["evolution_structural_lane"] = _dry_run_lane(settings, root)

    def _halt_reason() -> str:
        """Why nothing more may run now: real clock, deadline or STOP."""
        if stop_requested(root):
            return "STOP file"
        market = market_refusal(real_clock())
        if market:
            return market
        if _tpe(now_fn()) >= abort_at:
            return f"past the {abort_at:%a %H:%M} TPE abort"
        return ""

    os.makedirs(root, exist_ok=True)
    notes: list[str] = []
    if not opts.dry_run:
        note = dead_run_note(read_job_latch(root), week)
        if note:
            notes.append(note)
            log(f"EVO portfolio: {note}")
        write_job_latch(root, week, "started", start)

    snap_root = os.path.join(root, SNAPSHOT_DIRNAME)
    outcomes: list[SleeveOutcome] = []
    every: list[SleevePlan] | None = None
    aborted = False
    crash = ""
    # Everything from here to the summary runs under one guard: an error
    # outside a sleeve (catalog, plans, snapshot, seeding) must still end
    # with a final latch state and a posted summary, never a week stuck
    # at "started" with nothing said.
    try:
        strategies_dir = ropts.get("strategies_dir", "")
        if catalog is None:
            from src.portfolio.catalog import build_strategy_catalog
            catalog = build_strategy_catalog(strategies_dir)
        store = _strategy_store(strategies_dir)
        store_classes = {e.get("class_name", "") for e in store.list_strategies()}
        sources = strategy_sources(strategies_dir)
        changelog_src = os.path.abspath(
            opts.changelog or os.path.join("data", "changelog.json"))

        every = plan_sleeves(specs, ropts, root)
        plans = plan_sleeves(specs, ropts, root, opts.sleeves)
        unknown = sorted(set(opts.sleeves) - {p.sleeve_id for p in plans})
        if unknown:
            log(f"EVO portfolio: unknown --sleeve {', '.join(unknown)}")
        shutil.rmtree(snap_root, ignore_errors=True)
        bars_dirs: dict[str, str] = {}
        bars_1m_by_symbol: dict[str, list] = {}
        roster_by_symbol: dict[str, dict[str, type]] = {}
        family_overrides_by_symbol: dict[str, dict[str, str]] = {}
        from src.live.live_runner import load_1m_bars_from_csvs
        for symbol in sorted({p.symbol for p in plans if not p.skip}):
            dest = os.path.join(snap_root, f"bars_{symbol}")
            os.makedirs(dest, exist_ok=True)
            # Every configured sleeve of the symbol, not only the selected ones.
            n = snapshot_bars([p.sleeve_dir for p in every if p.symbol == symbol], dest)
            bars_dirs[symbol] = dest
            log(f"EVO portfolio: {symbol} 1-min snapshot: {n} day files")
            sym_bars = load_1m_bars_from_csvs(dest, symbol) if n > 0 else []
            bars_1m_by_symbol[symbol] = sym_bars

            # Layer 1 (zero LLM): portfolio-level family roster, N4 shadow
            # allocations, and deterministic Session Gene (DAY/NIGHT/BOTH).
            sym_roster: dict[str, type] = {}
            sym_fams: dict[str, str] = {}
            sym_sessions: dict[str, tuple[str, ...]] = {}
            sym_kwargs: dict[str, dict] = {}
            for p in every:
                if p.skip or p.symbol != symbol:
                    continue
                scls = catalog.get(p.strategy_name)
                if scls is not None:
                    sym_roster[p.sleeve_id] = scls
                    if p.family:
                        sym_fams[p.sleeve_id] = p.family
                    sym_sessions[p.sleeve_id] = p.allowed_sessions
                    if p.kwargs:
                        sym_kwargs[p.sleeve_id] = dict(p.kwargs)
            roster_by_symbol[symbol] = sym_roster
            family_overrides_by_symbol[symbol] = sym_fams
            if sym_bars and sym_roster:
                try:
                    from src.evolution.family_roster import (
                        build_market_family_brief,
                        score_family_roster,
                    )
                    from src.evolution.paper_gate import DEFAULT_RESEARCH_HOLDOUT_DAYS
                    from src.evolution.session_gene import (
                        evaluate_fleet_session_genes,
                        format_session_gene_summary,
                    )
                    cap_base = int(settings.get("evolution_capital_base_twd", 100_000) or 100_000)
                    rt_holdout = int(
                        settings.get("evolution_research_holdout_days", DEFAULT_RESEARCH_HOLDOUT_DAYS)
                        or DEFAULT_RESEARCH_HOLDOUT_DAYS
                    )
                    roster_rep = score_family_roster(
                        sym_roster,
                        sym_bars,
                        point_value=risk_cfg.point_value,
                        capital_base=cap_base,
                        family_overrides=sym_fams,
                        param_overrides_by_name=sym_kwargs,
                    )
                    trades_map = {
                        e.name: e.trades for e in roster_rep.entries if not e.error
                    }
                    sg_rep = evaluate_fleet_session_genes(
                        trades_map,
                        current_sessions_by_sleeve=sym_sessions,
                        as_of=sym_bars[-1].dt,
                        holdout_days=rt_holdout,
                        capital_base=cap_base,
                    )
                    sg_line = format_session_gene_summary(sg_rep)
                    brief_md = build_market_family_brief(roster_rep) + "\n" + sg_line + "\n"
                    _write_bytes(
                        os.path.join(root, f"portfolio_roster_{symbol}.json"),
                        json.dumps(roster_rep.to_dict(), indent=2, ensure_ascii=False).encode("utf-8"),
                    )
                    _write_bytes(
                        os.path.join(root, f"session_gene_report_{symbol}.json"),
                        json.dumps(sg_rep.to_dict(), indent=2, ensure_ascii=False).encode("utf-8"),
                    )
                    _write_bytes(
                        os.path.join(root, f"market_family_brief_{symbol}.md"),
                        brief_md.encode("utf-8"),
                    )
                    n4_brief = ", ".join(
                        f"{a.family}:{a.recommended_lots}lot({a.trailing_pnl:+,.0f})"
                        for a in roster_rep.family_allocations
                    )
                    if n4_brief:
                        log(f"EVO portfolio Layer 1 [{symbol}] N4 shadow: {n4_brief}")
                    for line in sg_line.splitlines():
                        log(f"EVO portfolio Layer 1 [{symbol}] {line}")
                except Exception as l1_exc:
                    log(f"EVO portfolio Layer 1 [{symbol}] failed (non-fatal): "
                        f"[{type(l1_exc).__name__}] {l1_exc}")

        log(f"EVO portfolio: {week} start {start:%Y-%m-%d %H:%M} TPE, "
            f"{len(plans)} sleeves, last sleeve start {last_start:%a %H:%M}, "
            f"abort {abort_at:%a %H:%M}{' (dry run)' if opts.dry_run else ''}")

        for plan in plans:
            gate = "absolute (real)" if plan.real else "paper"
            if plan.skip:
                outcomes.append(SleeveOutcome(plan.sleeve_id, gate, "skipped", "", plan.skip))
                continue
            now = _tpe(now_fn())
            why = _halt_reason() or (
                f"past the {last_start:%a %H:%M} TPE last start"
                if now >= last_start else "")
            if why:
                outcomes.append(SleeveOutcome(plan.sleeve_id, gate, "not started", "", why))
                continue
            began = time.monotonic()
            notifier = None
            host = None
            key = None
            try:
                cls = catalog.get(plan.strategy_name)
                if cls is None:
                    outcomes.append(SleeveOutcome(
                        plan.sleeve_id, gate, "error", "",
                        f"unknown strategy {plan.strategy_name!r}"))
                    continue
                display = display_name_for(cls, store_classes, rb.STRATEGIES)
                rb.STRATEGIES[display] = cls
                copied = seed_state_dir(plan, changelog_src=changelog_src,
                                        display_name=display, now=now)
                if copied:
                    log(f"[{plan.sleeve_id}] seeded from {plan.sleeve_dir}: "
                        f"{', '.join(copied)}")
                sleeve_log = os.path.join(plan.state_dir, CHANGELOG_FILENAME)
                if not os.path.exists(sleeve_log) and not os.path.isfile(changelog_src):
                    log(f"[{plan.sleeve_id}] changelog not seeded: {changelog_src} is "
                        "missing (pass --changelog <per-bot install>/data/changelog.json)")
                if not opts.dry_run and _slot_done(plan.state_dir, week):
                    outcomes.append(SleeveOutcome(
                        plan.sleeve_id, gate, "already done", "", f"weekly slot {week} done"))
                    continue
                session_path = snapshot_session(
                    plan.sleeve_dir, os.path.join(snap_root, plan.sleeve_id))
                bars_dir = bars_dirs.get(plan.symbol, "")
                bars_1m = bars_1m_by_symbol.get(plan.symbol) or []
                runner = OfflineSleeveRunner(
                    strategy=cls(**plan.kwargs), symbol=plan.symbol,
                    point_value=risk_cfg.point_value, state_dir=plan.state_dir,
                    bars_dir=bars_dir, session_path=session_path,
                    trading_mode=("auto" if plan.real else "paper"),
                    bars_1m=bars_1m)
                host = PortfolioEvolutionHost(
                    runner=runner, settings=settings, display_name=display,
                    sleeve_id=plan.sleeve_id, strategy_store=store,
                    source_map=sources,
                    chat_client=(chat_factory(plan.sleeve_id) if chat_factory else None),
                    log=log,
                    roster_strategies=roster_by_symbol.get(plan.symbol),
                    family_overrides=family_overrides_by_symbol.get(plan.symbol))
                if opts.discord:
                    notifier = (notifier_factory(plan.sleeve_id, plan.symbol)
                                if notifier_factory else
                                _make_notifier(settings, plan.sleeve_id, plan.symbol))
                rb._discord = notifier
                before = len(load_evolution_history(evolution_history_path(plan.state_dir)))
                mark_weekly_slot(plan.state_dir, week, now=now)
                log(f"[{plan.sleeve_id}] {display}: {len(runner.get_result().trades)} "
                    f"trades, {len(bars_1m)} 1-min bars, gate {gate}")
                key = rb._evolution_run_key(host, plan.state_dir)
                redirect = contextlib.ExitStack()
                redirect.enter_context(changelog_redirected(
                    os.path.join(plan.state_dir, CHANGELOG_FILENAME)))
                finished = False
                try:
                    host._bot_evolution(auto_run=True)
                    finished = _wait_for_worker(
                        rb, key, host, expired=lambda: bool(_halt_reason()),
                        poll_s=poll_s, grace_s=grace_s, sleep=sleep)
                finally:
                    if finished or not rb._evolution_running(key):
                        redirect.close()
                    else:
                        # The worker outlived the grace: keep its changelog
                        # writes in the sleeve file until the process exits
                        # (held, or GC would close the generator and restore).
                        _KEPT_REDIRECTS.append(redirect.pop_all())
                rows = _new_rows(plan.state_dir, before)
                if rows:
                    last = rows[-1]
                    outcomes.append(SleeveOutcome(
                        plan.sleeve_id, gate, str(last.get("final_status", "")),
                        str(last.get("reason_kind", "")),
                        seconds=time.monotonic() - began))
                else:
                    outcomes.append(SleeveOutcome(
                        plan.sleeve_id, gate,
                        "aborted" if not finished else "no record", "",
                        "deadline or STOP before the attempt ended",
                        seconds=time.monotonic() - began))
                if not finished:
                    aborted = True
                    msg = (f"🧬 EVO portfolio: {plan.sleeve_id} aborted at "
                           f"{_tpe(real_clock()):%a %H:%M} TPE "
                           f"({_halt_reason() or 'deadline or STOP'}); "
                           "its weekly slot stays open for a retry.")
                    log(msg)
                    if notifier is not None and notifier.enabled:
                        notifier.notify_evolution(msg)
                    break
            except Exception as exc:  # one sleeve never stops the others
                log(f"[{plan.sleeve_id}] EVO portfolio error: "
                    f"[{type(exc).__name__}] {exc}")
                detail = f"[{type(exc).__name__}] {exc}"
                # ...unless its worker is still running: the next sleeve
                # would run beside it. Cancel it and stop here.
                still_running = False
                if key is not None:
                    try:
                        still_running = bool(rb._evolution_running(key))
                    except Exception:
                        still_running = True
                if still_running:
                    if host is not None:
                        try:
                            _cancel_worker(rb, key, host, poll_s=poll_s,
                                           grace_s=grace_s, sleep=sleep)
                        except Exception:
                            host._evolution_cancel = True
                    aborted = True
                    detail += "; its worker was still running, so it was " \
                              "cancelled and later sleeves were not started"
                outcomes.append(SleeveOutcome(
                    plan.sleeve_id, gate, "error", "", detail,
                    seconds=time.monotonic() - began))
                if still_running:
                    break
            finally:
                rb._discord = None
                _flush(notifier)
    except Exception as exc:
        crash = f"[{type(exc).__name__}] {exc}"
        try:
            log(f"EVO portfolio: crashed — {crash}\n{traceback.format_exc()}")
        except Exception:
            pass
    finally:
        shutil.rmtree(snap_root, ignore_errors=True)

    state = ""
    if not opts.dry_run:
        # ``done`` only when an unfiltered run leaves every sleeve's slot
        # done; otherwise a later run this week retries the rest. The
        # latch is written before the post, so a failed post cannot leave
        # the week at "started".
        pending = None
        try:
            if every is not None:
                pending = [p.sleeve_id for p in every
                           if not p.skip and not _slot_done(p.state_dir, week)]
        except Exception as exc:
            crash = crash or f"[{type(exc).__name__}] {exc}"
            notes.append(f"could not list the unfinished sleeves: {crash}")
            log(f"EVO portfolio: could not list pending sleeves: {crash}")
        # A crash after every sleeve finished still leaves the week done.
        state = ("crashed" if pending is None
                 else "done" if not pending and not opts.sleeves and not aborted
                 else "crashed" if crash
                 else "aborted" if aborted
                 else "partial")
        extra = {"pending": pending} if pending is not None else {}
        if crash:
            extra["error"] = crash
        try:
            write_job_latch(root, week, state, _tpe(now_fn()), **extra)
        except Exception as exc:
            log(f"EVO portfolio: could not write the job latch: "
                f"[{type(exc).__name__}] {exc}")
        if state == "partial":
            log(f"EVO portfolio: {week} left partial; not done: "
                f"{', '.join(pending) or '(only --sleeve ran)'}")
    if crash:
        retry = ("; the week stays open for a retry"
                 if state and state != "done" else "")
        notes.insert(0, f"the job crashed: {crash}{retry}")

    summary = format_summary(week, outcomes, dry_run=opts.dry_run, notes=notes)
    for line in summary.splitlines():
        log(line)
    if opts.discord:
        notifier = None
        try:
            notifier = (notifier_factory("portfolio", "") if notifier_factory
                        else _make_notifier(settings, "portfolio", ""))
            if notifier is not None and notifier.enabled:
                notifier.notify_evolution(summary)
        except Exception as exc:
            log(f"EVO portfolio: summary post failed: [{type(exc).__name__}] {exc}")
        _flush(notifier)
    if crash:
        return EXIT_CRASHED
    return EXIT_ABORTED if aborted else EXIT_OK


def format_summary(week: str, outcomes: list[SleeveOutcome], *,
                   dry_run: bool = False, notes: list[str] | None = None) -> str:
    head = (f"🧬 EVO portfolio {week}{' (dry run)' if dry_run else ''}: "
            f"{len(outcomes)} sleeves")
    lines = [head]
    lines.extend(f"⚠️ {n}" for n in (notes or []))
    for o in outcomes:
        kind = f"/{o.reason_kind}" if o.reason_kind else ""
        detail = f" — {o.detail}" if o.detail else ""
        took = f" {o.seconds:.0f}s" if o.seconds else ""
        lines.append(f"- {o.sleeve_id} [{o.gate}]: {o.status}{kind}{took}{detail}")
    return "\n".join(lines)


def main(args) -> int:
    """``run_bot_cli.py evolve-portfolio`` entry (parsed args)."""
    import run_backtest as rb
    if args.now and not args.dry_run:
        print("error: --now needs --dry-run", flush=True)
        return EXIT_USAGE
    now_fn = None
    if args.now:
        fixed = _tpe(datetime.fromisoformat(args.now))
        now_fn = lambda: fixed  # noqa: E731
    opts = JobOptions(
        config=args.config, state_dir=args.state_dir or "",
        dry_run=bool(args.dry_run), discord=not args.no_discord,
        sleeves=list(args.sleeve or []), changelog=args.changelog or "")
    return run_job(opts, now_fn=now_fn, log=rb._log)
