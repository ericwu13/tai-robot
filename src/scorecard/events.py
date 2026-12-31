"""Append-only execution event log. Record-only; never raises to a caller.

Producers ``put_nowait`` onto a bounded queue. One daemon thread parses,
redacts and appends ``<state_dir>/exec_events/YYYY-MM.jsonl``. The first
failure in the process is logged once. A full queue or a writer failure
increments a drop counter that is later written as a ``dropped`` event.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from src.live.fill_report import parse_new_data
from src.runtime_info import process_runtime_info
from src.scorecard.context import empty_context, refresh_context
from src.utils.log_redact import redact_report_text

logger = logging.getLogger(__name__)

_TZ_TPE = timezone(timedelta(hours=8))

QUEUE_MAX = 1024
FLUSH_S = 2.0
CONTEXT_REFRESH_S = 30.0
WRITER_JOIN_S = 2.0

# Field [6] of OnNewData. The repo parser, tests and fixtures do not
# document what it holds, so the raw code is stored and not decoded.
_IDX_SIDE_CODE = 6

_FAILURE_LOGGED = False
_FAILURE_LOCK = threading.Lock()


def _log_failure_once(msg: str, exc: BaseException | None = None) -> None:
    global _FAILURE_LOGGED
    with _FAILURE_LOCK:
        if _FAILURE_LOGGED:
            return
        _FAILURE_LOGGED = True
    try:
        if exc is not None:
            logger.warning("%s: [%s] %s", msg, type(exc).__name__, exc)
        else:
            logger.warning("%s", msg)
    except Exception:
        pass


def reset_failure_log_for_tests() -> None:
    """Allow a test process to observe the once-per-process log again."""
    global _FAILURE_LOGGED
    with _FAILURE_LOCK:
        _FAILURE_LOGGED = False


def _now_tpe() -> datetime:
    return datetime.now(_TZ_TPE)


def _iso(moment: datetime | None = None) -> str:
    stamp = moment or _now_tpe()
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=_TZ_TPE)
    return stamp.isoformat(timespec="milliseconds")


def deal_identity(event: dict) -> tuple:
    """Login-replay key, mirroring ``RealFillTracker`` plus seq.

    ``fill_report.py`` dedupes one order's deals on
    ``(deal_no, date, time, price, qty)``. Readers add ``seq`` so two
    orders that share a deal number stay distinct.
    """
    price = event.get("price")
    try:
        price = int(round(float(price)))
    except (TypeError, ValueError):
        price = 0
    deal_ts = str(event.get("deal_ts") or "")
    date, _, clock = deal_ts.partition(" ")
    return (
        str(event.get("seq") or ""),
        str(event.get("deal_no") or ""),
        date,
        clock,
        price,
        int(event.get("qty") or 0),
    )


def dedupe_broker_fills(events: list[dict]) -> list[dict]:
    """Keep the first row of each deal identity. Later login replays drop."""
    seen: set[tuple] = set()
    out: list[dict] = []
    for event in events:
        if event.get("event") != "broker_fill":
            out.append(event)
            continue
        key = deal_identity(event)
        if key in seen:
            continue
        seen.add(key)
        out.append(event)
    return out


def _side_code(raw: str) -> str:
    if not raw or not isinstance(raw, str):
        return ""
    fields = raw.split(",")
    if len(fields) <= _IDX_SIDE_CODE:
        return ""
    return fields[_IDX_SIDE_CODE].strip()


def parse_broker_fill(raw: str, recv_at: str) -> dict | None:
    """Whitelist a deal row. None when the row is not a fill. Never stores raw."""
    row = parse_new_data(raw)
    if row is None or not row.is_fill:
        return None
    deal_ts = f"{row.date} {row.time}".strip()
    try:
        price = int(round(float(row.price)))
    except (TypeError, ValueError):
        price = 0
    return {
        "event": "broker_fill",
        "seq": row.seq_no,
        "book_no": row.book_no,
        "deal_no": row.deal_no,
        "product": row.product,
        "side_code": _side_code(raw),
        "price": price,
        "qty": int(row.qty or 0),
        "deal_ts": deal_ts,
        "recv_at": recv_at,
    }


def _redact_tree(value: Any) -> Any:
    if isinstance(value, str):
        return redact_report_text(value)
    if isinstance(value, dict):
        return {str(k): _redact_tree(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_tree(v) for v in value]
    return value


def copy_legs(coord, seq: str) -> list[dict]:
    """Snapshot sleeve legs for ``seq``. Never raises."""
    try:
        rec = (getattr(coord, "_order_legs", None) or {}).get(str(seq or "").strip())
        if rec is None:
            return []
        out = []
        for leg in getattr(rec, "legs", ()) or ():
            out.append({
                "sleeve_id": str(getattr(leg, "sleeve_id", "") or ""),
                "action": str(getattr(leg, "action", "") or ""),
                "lots": int(getattr(leg, "lots", 0) or 0),
            })
        return out
    except Exception:
        return []


def fill_time_fell_back(fill_dt: str) -> bool:
    text = str(fill_dt or "").strip()
    try:
        datetime.strptime(text, "%Y%m%d %H:%M:%S")
        return False
    except ValueError:
        return True


class ExecEventRecorder:
    """Bounded queue plus one daemon writer. All public methods swallow errors."""

    def __init__(
        self,
        state_dir: str,
        *,
        queue_max: int = QUEUE_MAX,
        append_fn: Callable[[str, str], None] | None = None,
        context_paths: dict[str, str] | None = None,
        overlay_provider: Callable[[], dict | None] | None = None,
        max_signal_age_sec: int = 900,
    ) -> None:
        self.state_dir = str(state_dir)
        self._queue: queue.Queue = queue.Queue(maxsize=max(1, int(queue_max)))
        self._append_fn = append_fn
        self._context_paths = dict(context_paths or {})
        self._overlay_provider = overlay_provider
        self._max_signal_age_sec = int(max_signal_age_sec or 900)
        self._context = empty_context()
        self._context_lock = threading.Lock()
        self._drops = 0
        self._drops_lock = threading.Lock()
        self._stop = threading.Event()
        self._started = False
        self._thread: threading.Thread | None = None
        self._quote: dict[str, Any] | None = None
        self._block_seen: set[tuple] = set()
        self._rights_day = ""
        self._rights_close_date = ""
        self._last_context_mono = 0.0

    def start(self) -> None:
        if self._started:
            return
        try:
            os.makedirs(os.path.join(self.state_dir, "exec_events"), exist_ok=True)
        except Exception as exc:
            _log_failure_once("exec_events directory", exc)
        self._thread = threading.Thread(
            target=self._run, name="exec-events", daemon=True)
        self._thread.start()
        self._started = True

    def set_context_paths(self, paths: dict[str, str] | None) -> None:
        try:
            self._context_paths = dict(paths or {})
        except Exception:
            pass

    def set_overlay_provider(self, provider: Callable[[], dict | None] | None) -> None:
        self._overlay_provider = provider

    def request_context_refresh(self) -> None:
        """Ask the writer thread to refresh on its next loop. No file I/O."""
        self._last_context_mono = 0.0

    def set_quote(self, quote: dict | None) -> None:
        """Recording-only slot. Plain assignment; the trading path never waits."""
        self._quote = quote

    def cached_context(self) -> dict[str, Any]:
        with self._context_lock:
            return dict(self._context)

    def cached_quote(self) -> dict[str, Any] | None:
        quote = self._quote
        return dict(quote) if isinstance(quote, dict) else None

    def enqueue_fill(self, raw: str, recv_at: str | None = None) -> None:
        try:
            payload = (str(raw) if raw is not None else "", recv_at or _iso())
            self._put(("fill", payload))
        except Exception as exc:
            self._note_drop()
            _log_failure_once("exec_events fill enqueue", exc)

    def enqueue(self, event: str, payload: dict | None = None) -> None:
        try:
            body = dict(payload or {})
            body["event"] = str(event)
            self._put(("event", body))
        except Exception as exc:
            self._note_drop()
            _log_failure_once("exec_events enqueue", exc)

    def note_block(self, reason: str, target: Any, payload: dict) -> None:
        try:
            key = (str(reason), str(target))
            if key in self._block_seen:
                return
            self._block_seen.add(key)
            body = dict(payload)
            body["reason"] = str(reason)
            body["target"] = target
            self.enqueue("block", body)
        except Exception as exc:
            _log_failure_once("exec_events block", exc)

    def note_rights(self, payload: dict, *, day_key: str) -> None:
        try:
            if not day_key or day_key == self._rights_day:
                return
            self._rights_day = day_key
            self.enqueue("rights", payload)
        except Exception as exc:
            _log_failure_once("exec_events rights", exc)

    def note_close_rights(self, payload: dict, *, calendar_date: str) -> None:
        """First close-window reading for one TPE calendar date.

        Separate from the ``trading_day_key`` latch, which rolls at 15:00
        and would otherwise consume the next day's 13:45 slot. Restart
        clears this in-memory latch, so the first post-restart reading
        in the window is recorded again. A duplicate is harmless: the
        close-window selector keeps the last eligible reading.
        """
        try:
            if not calendar_date or calendar_date == self._rights_close_date:
                return
            self._rights_close_date = calendar_date
            self.enqueue("rights", payload)
        except Exception as exc:
            _log_failure_once("exec_events close rights", exc)

    def flush(self, timeout: float = FLUSH_S) -> None:
        deadline = time.monotonic() + max(0.0, float(timeout))
        try:
            while time.monotonic() < deadline:
                if self._queue.empty():
                    break
                time.sleep(0.01)
            self._emit_dropped()
            while time.monotonic() < deadline:
                if self._queue.empty():
                    break
                time.sleep(0.01)
        except Exception as exc:
            _log_failure_once("exec_events flush", exc)

    def stop(self, timeout: float = WRITER_JOIN_S) -> None:
        try:
            self.flush(timeout=min(FLUSH_S, timeout))
            self._stop.set()
            thread = self._thread
            if thread is not None and thread.is_alive():
                thread.join(timeout=max(0.0, float(timeout)))
        except Exception as exc:
            _log_failure_once("exec_events stop", exc)

    def _put(self, item: tuple) -> None:
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            self._note_drop()
        except Exception as exc:
            self._note_drop()
            _log_failure_once("exec_events queue", exc)

    def _note_drop(self) -> None:
        with self._drops_lock:
            self._drops += 1

    def _take_drops(self) -> int:
        with self._drops_lock:
            n = self._drops
            self._drops = 0
            return n

    def _emit_dropped(self) -> None:
        n = self._take_drops()
        if n <= 0:
            return
        try:
            self._write_event({
                "event": "dropped",
                "count": int(n),
                "recv_at": _iso(),
            })
        except Exception as exc:
            with self._drops_lock:
                self._drops += n
            _log_failure_once("exec_events dropped write", exc)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._refresh_context_if_due()
                try:
                    item = self._queue.get(timeout=0.2)
                except queue.Empty:
                    self._emit_dropped()
                    continue
                try:
                    self._handle(item)
                except Exception as exc:
                    self._note_drop()
                    _log_failure_once("exec_events writer", exc)
                finally:
                    try:
                        self._queue.task_done()
                    except Exception:
                        pass
                self._emit_dropped()
            except Exception as exc:
                _log_failure_once("exec_events writer", exc)
        try:
            while True:
                item = self._queue.get_nowait()
                try:
                    self._handle(item)
                except Exception as exc:
                    self._note_drop()
                    _log_failure_once("exec_events writer drain", exc)
                finally:
                    try:
                        self._queue.task_done()
                    except Exception:
                        pass
        except queue.Empty:
            pass
        except Exception as exc:
            _log_failure_once("exec_events writer drain", exc)
        self._emit_dropped()

    def _refresh_context_if_due(self) -> None:
        now = time.monotonic()
        if self._last_context_mono and (now - self._last_context_mono) < CONTEXT_REFRESH_S:
            if self._last_context_mono > 0:
                return
        self._last_context_mono = now
        overlay = None
        provider = self._overlay_provider
        if callable(provider):
            try:
                overlay = provider()
            except Exception:
                overlay = None
        try:
            snap = refresh_context(
                self._context_paths,
                overlay=overlay,
                max_signal_age_sec=self._max_signal_age_sec,
            )
        except Exception:
            snap = empty_context(status="error")
        with self._context_lock:
            self._context = snap

    def _handle(self, item: tuple) -> None:
        kind = item[0]
        if kind == "fill":
            raw, recv_at = item[1]
            parsed = parse_broker_fill(raw, recv_at)
            if parsed is None:
                return
            parsed["context"] = self.cached_context()
            self._write_event(parsed)
            return
        if kind == "event":
            body = dict(item[1])
            event = str(body.get("event") or "")
            if event in ("signal", "send"):
                quote = self.cached_quote()
                if quote is not None:
                    body["quote"] = quote
            body["context"] = self.cached_context()
            self._write_event(body)

    def _write_event(self, event: dict) -> None:
        safe = _redact_tree(event)
        line = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
        month = _now_tpe().strftime("%Y-%m")
        path = os.path.join(self.state_dir, "exec_events", f"{month}.jsonl")
        if self._append_fn is not None:
            self._append_fn(path, line)
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()


def start_recorder(state_dir: str, **kwargs) -> ExecEventRecorder | None:
    """Create and start a recorder. None when start itself fails."""
    try:
        rec = ExecEventRecorder(state_dir, **kwargs)
        rec.start()
        return rec
    except Exception as exc:
        _log_failure_once("exec_events start", exc)
        return None


def recorder_of(obj) -> ExecEventRecorder | None:
    rec = getattr(obj, "_exec_events", None)
    return rec if isinstance(rec, ExecEventRecorder) else None


def enqueue_fill(obj, raw: str) -> None:
    try:
        rec = recorder_of(obj)
        if rec is not None:
            rec.enqueue_fill(raw)
    except Exception as exc:
        _log_failure_once("exec_events fill hook", exc)


def enqueue_event(obj, event: str, payload: dict | None = None) -> None:
    try:
        rec = recorder_of(obj)
        if rec is None:
            rec = recorder_of(getattr(obj, "_exec_events_owner", None))
        if rec is not None:
            rec.enqueue(event, payload)
    except Exception as exc:
        _log_failure_once("exec_events event hook", exc)


def attach_coordinator(coord, recorder: ExecEventRecorder | None) -> None:
    """Point the coordinator and its sleeves at ``recorder``. Never raises."""
    if coord is None or recorder is None:
        return
    try:
        coord._exec_events = recorder
        recorder.set_overlay_provider(
            lambda: getattr(getattr(coord, "overlay", None), "to_dict", lambda: None)()
        )
        for sid, runner in (getattr(coord, "sleeves", None) or {}).items():
            _bind_signal_listener(recorder, sid, runner)
        runtime = process_runtime_info()
        sleeves = []
        for spec in getattr(coord, "specs", ()) or ():
            sleeves.append({
                "sleeve_id": getattr(spec, "sleeve_id", ""),
                "strategy": getattr(spec, "strategy_name", ""),
                "mode": getattr(spec, "execution_mode", ""),
            })
        recorder.enqueue("run_start", {
            "version": runtime.version,
            "commit": runtime.commit,
            "execution_mode": getattr(coord, "execution_mode", ""),
            "sleeves": sleeves,
        })
    except Exception as exc:
        _log_failure_once("exec_events attach", exc)


def _bind_signal_listener(recorder: ExecEventRecorder, sleeve_id: str, runner) -> None:
    def _on_decision(decision) -> None:
        try:
            body = dict(decision or {})
            bar_dt = body.get("bar_dt")
            if hasattr(bar_dt, "strftime"):
                body["bar_dt"] = bar_dt.strftime("%Y-%m-%d %H:%M:%S")
            dt = body.get("dt")
            if hasattr(dt, "isoformat"):
                body["dt"] = dt.isoformat(timespec="seconds")
            reason = str(body.get("reason") or "")
            action = str(body.get("action") or "")
            sim_fill_src = ""
            if reason.startswith("filled at "):
                sim_fill_src = reason[len("filled at "):]
            force_reason = reason if action == "FORCE_CLOSE" else ""
            recorder.enqueue("signal", {
                "sleeve": sleeve_id,
                "action": action,
                "side": body.get("side", ""),
                "tag": body.get("tag", ""),
                "price": body.get("price", 0),
                "bar_dt": body.get("bar_dt", ""),
                "sim_fill_src": sim_fill_src,
                "exit_type": body.get("exit_type", ""),
                "force_reason": force_reason,
                "reason": reason,
                "strategy": body.get("strategy", ""),
            })
        except Exception as exc:
            _log_failure_once("exec_events signal", exc)

    try:
        runner.on("on_decision", _on_decision)
    except Exception as exc:
        _log_failure_once("exec_events signal bind", exc)


def record_send(coord, intent, seq: str, *, sent_at: str, ack_at: str,
                decline: tuple[str, str] | None) -> None:
    try:
        rec = recorder_of(coord)
        if rec is None:
            return
        legs = copy_legs(coord, seq)
        if not legs:
            try:
                planned, _after = coord._plan_legs(intent)
                legs = [{
                    "sleeve_id": str(getattr(leg, "sleeve_id", "") or ""),
                    "action": str(getattr(leg, "action", "") or ""),
                    "lots": int(getattr(leg, "lots", 0) or 0),
                } for leg in planned]
            except Exception:
                legs = []
        s_new_close = None
        try:
            from scripts.run_portfolio import portfolio_order_new_close
            s_new_close = portfolio_order_new_close(
                intent.current_net_qty, intent.target_net_qty)
        except Exception:
            s_new_close = None
        contract = ""
        try:
            import run_backtest as rb
            contract = str(rb.resolve_order_symbol(intent.symbol) or "")
        except Exception:
            contract = str(getattr(intent, "symbol", "") or "")
        decline_key, decline_detail = ("", "")
        if decline:
            decline_key, decline_detail = decline
        rec.enqueue("send", {
            "seq": str(seq or "") or None,
            "intent_ts": str(getattr(intent, "ts", "") or ""),
            "sent_at": sent_at,
            "ack_at": ack_at,
            "contract": contract,
            "side": str(getattr(intent, "buy_sell", "") or ""),
            "qty": int(getattr(intent, "qty", 0) or 0),
            "sNewClose": s_new_close,
            "net_from": int(getattr(intent, "current_net_qty", 0) or 0),
            "net_to": int(getattr(intent, "target_net_qty", 0) or 0),
            "legs": legs,
            "decline_key": decline_key,
            "decline_detail": decline_detail,
        })
    except Exception as exc:
        _log_failure_once("exec_events send", exc)


def record_booking(coord, intent, seq_no: str, *, fill_price, price_source: str,
                   fill_dt: str, qty: int) -> None:
    try:
        rec = recorder_of(coord)
        if rec is None:
            return
        rec.enqueue("booking", {
            "seq": str(seq_no or ""),
            "qty": int(qty),
            "price": int(fill_price or 0),
            "price_source": str(price_source or ""),
            "fill_dt": str(fill_dt or ""),
            "fill_time_fallback": fill_time_fell_back(fill_dt),
            "legs": copy_legs(coord, seq_no),
        })
    except Exception as exc:
        _log_failure_once("exec_events booking", exc)


def record_quote(coord, *, last: int, bid: int, ask: int, quote_ts: str,
                 tick_symbol: str) -> None:
    try:
        slot = {
            "last": int(last),
            "bid": int(bid or 0),
            "ask": int(ask or 0),
            "quote_ts": str(quote_ts or ""),
            "tick_symbol": str(tick_symbol or ""),
        }
        coord._record_quote = slot
        rec = recorder_of(coord)
        if rec is not None:
            rec.set_quote(slot)
    except Exception:
        pass
