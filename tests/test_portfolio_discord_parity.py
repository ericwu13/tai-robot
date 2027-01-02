"""Portfolio Discord notices back to per-bot parity (#436).

Until 12/07 each real bot posted priority bilingual order sent / fill /
order failed / price correction / deployed / stopped messages. The
coordinator posted one-line ``[PORTFOLIO]`` text without the sleeve,
nothing on a failed order or a clean STOP, and never ran the TAIFEX
margin sync.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from scripts.run_portfolio import (
    bind_portfolio_order_notices,
    place_portfolio_net_order,
    portfolio_margin_sync,
    post_portfolio_deployed,
    post_portfolio_stopped,
)
from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.portfolio.models import NetOrderIntent
from src.portfolio.notices import format_order_notice
from tests.test_portfolio_sleeve_records import _ShortOnce, _at, _bar, _coord

TEXT = Path("scripts/run_portfolio.py")


class _LongLater(BacktestStrategy):
    """Goes long once ``go`` is set, and holds."""

    display_name = "LongLater"
    kline_type = 0
    kline_minute = 1

    def __init__(self) -> None:
        self.go = False

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if self.go and broker.position_size == 0:
            broker.entry("LongEntry", OrderSide.LONG, qty=1)
            self.go = False


class _Exec:
    """Executor stand-in: declines with ``decline`` set, else returns a seq."""

    def __init__(self) -> None:
        self.coord = None
        self.decline: tuple[str, str] | None = None
        self.sent: list[NetOrderIntent] = []

    def __call__(self, intent: NetOrderIntent):
        self.sent.append(intent)
        if self.decline is not None:
            self.coord.note_executor_decline(*self.decline)
            return None
        return f"23156274{len(self.sent):05d}"


def _wired(tmp_path, strategies, *, real, alert=None):
    ex = _Exec()
    coord = _coord(tmp_path, strategies, real=real, executor=ex)
    ex.coord = coord
    posted: list[tuple[str, bool]] = []
    bind_portfolio_order_notices(
        coord, alert or (lambda msg, priority=False: posted.append((msg, priority))))
    coord.start_all()
    return coord, ex, posted


class TestOrderFailed:
    def test_one_priority_alert_per_reason_until_an_order_is_accepted(self, tmp_path):
        coord, ex, posted = _wired(tmp_path, {"short": _ShortOnce()}, real=("short",))
        ex.decline = ("margin", "保證金不足 Margin block (cache): insufficient margin: "
                                "available 1,000 < required 3,000")
        assert coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45)) is None
        assert len(posted) == 1
        text, priority = posted[0]
        assert priority is True
        assert text.startswith("❌ **委託失敗 Order Failed**\n")
        assert "策略 Strategy: `short` (_ShortOnce) 進場 entry" in text
        assert "方向: **SELL**" in text and "數量 Qty: 1" in text
        assert "淨部位 Net: +0 → -1" in text
        assert "原因 Reason: 保證金不足 Margin block" in text
        assert coord._pending_order is None and coord.current_real_net_qty == 0

        # The rebalance retries every bar. Same reason (other numbers): silent.
        ex.decline = ("margin", "保證金不足 Margin block (cache): available 900")
        coord.rebalance(now=_at(9, 46))
        coord.rebalance(now=_at(9, 47))
        assert len(ex.sent) == 3 and len(posted) == 1

        # A different reason posts once.
        ex.decline = ("code:1001", "錯誤碼 code 1001 | rejected")
        coord.rebalance(now=_at(9, 48))
        coord.rebalance(now=_at(9, 49))
        assert len(posted) == 2 and "錯誤碼 code 1001" in posted[-1][0]

        # Accepted: the order-sent post, and the de-dup re-arms.
        ex.decline = None
        sent = coord.rebalance(now=_at(9, 50))
        assert sent is not None and "Order Sent" in posted[-1][0]
        seq = coord._pending_order["seq"]
        assert coord.note_order_rejected(seq, now=_at(9, 50))   # IOC killed, nothing filled
        # #603: the reject posts one Order Failed and does not re-send.
        assert posted[-1][0].startswith("❌ **委託失敗 Order Failed**")
        assert "nothing filled" in posted[-1][0]
        posted_after_reject = len(posted)
        ex.decline = ("code:1001", "錯誤碼 code 1001 | rejected")
        coord.rebalance(now=_at(9, 51))
        assert len(posted) == posted_after_reject
        assert coord._pending_order is None

    def test_a_raising_notifier_stays_off_the_order_path(self, tmp_path):
        calls: list[str] = []

        def _down(msg, priority=False):
            calls.append(msg)
            raise RuntimeError("discord down")

        coord, ex, _posted = _wired(tmp_path, {"short": _ShortOnce()}, real=("short",),
                                    alert=_down)
        ex.decline = ("no_com", "COM 或期貨帳號不可用 COM or futures account unavailable")
        assert coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45)) is None
        assert coord._stats["blocked_orders"] == 1
        # Not latched after a failed send: the next decline tries again.
        coord.rebalance(now=_at(9, 46))
        assert len(calls) == 2
        ex.decline = None
        assert coord.rebalance(now=_at(9, 47)) is not None
        assert coord._pending_order is not None

    def test_stop_flatten_decline_alerts_too(self, tmp_path):
        coord, ex, posted = _wired(tmp_path, {"short": _ShortOnce()}, real=("short",))
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        assert coord.note_seq_fill(coord._pending_order["seq"], 39310, qty=1, now=_at(9, 46))
        ex.decline = ("exception:OSError", "委託例外 Order exception: [OSError] boom")
        assert coord.flatten_for_operator_stop(now=_at(10, 0)) is None
        assert posted[-1][0].startswith("❌ **委託失敗 Order Failed**")
        assert "淨部位 Net: -1 → +0" in posted[-1][0] and "[OSError] boom" in posted[-1][0]

    def test_no_reason_given_still_alerts(self, tmp_path):
        coord, ex, posted = _wired(tmp_path, {"short": _ShortOnce()}, real=("short",))
        ex.coord = None

        def _bare(intent):
            return None

        coord._executor = _bare
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        assert len(posted) == 1 and "executor returned no order seq" in posted[0][0]


class TestExecutorDeclineReasons:
    @staticmethod
    def _intent(entry: bool = True) -> NetOrderIntent:
        return NetOrderIntent(
            symbol="TMF00", current_net_qty=0, target_net_qty=1, delta_qty=1,
            buy_sell="BUY", qty=1, is_risk_reducing=not entry, price_hint=41000,
        )

    @staticmethod
    def _send(intent, **kw):
        from tests.test_portfolio_live_fills import _Order

        notes: list[tuple[str, str]] = []
        kw.setdefault("broker", None)
        seq = place_portfolio_net_order(
            intent, futures_account=kw.pop("account", "TF123"), user_id="u",
            max_net_lots=3, order_factory=_Order,
            on_decline=lambda key, detail: notes.append((key, detail)), **kw)
        return seq, notes

    def test_no_com(self):
        seq, notes = self._send(self._intent(), com_available=False)
        assert seq is None and notes and notes[0][0] == "no_com"

    def test_margin_block(self):
        from tests.test_portfolio_live_fills import _Broker

        class _Monitor:
            rights = {"available": "100"}

        seq, notes = self._send(self._intent(), broker=_Broker(), account_monitor=_Monitor())
        assert seq is None
        assert notes[0][0] == "margin" and "insufficient margin" in notes[0][1]

    def test_broker_code(self):
        class _Rejecting:
            def place_order(self, user, order, flag):
                return "bad order", 1001

        seq, notes = self._send(self._intent(), broker=_Rejecting())
        assert seq is None and notes[0][0] == "code:1001" and "bad order" in notes[0][1]

    def test_exception(self):
        class _Raising:
            def place_order(self, user, order, flag):
                raise OSError("com gone")

        seq, notes = self._send(self._intent(), broker=_Raising())
        assert seq is None and notes == [
            ("exception:OSError", "委託例外 Order exception: [OSError] com gone")]

    def test_broker_text_is_scrubbed_and_capped(self):
        long_msg = "rejected for F1234567890 " + "x" * 1000

        class _Rejecting:
            def place_order(self, user, order, flag):
                return long_msg, 1001

        seq, notes = self._send(self._intent(), broker=_Rejecting())
        detail = notes[0][1]
        assert seq is None and "F1234567890" not in detail and "F***7890" in detail
        assert len(detail) <= 300 and detail.endswith("…")

    def test_a_raising_decline_callback_does_not_change_the_result(self):
        def _boom(key, detail):
            raise RuntimeError("note failed")

        seq = place_portfolio_net_order(
            self._intent(), futures_account="", user_id="u", max_net_lots=3,
            broker=None, order_factory=object, on_decline=_boom)
        assert seq is None

    def test_live_executor_passes_the_coordinator_seam(self):
        text = TEXT.read_text(encoding="utf-8")
        body = text[text.find("def send_portfolio_net_order"):text.find("def _on_new_data")]
        assert 'on_decline=getattr(self._portfolio_coord, "note_executor_decline", None)' in body


class TestOrderSentAndFillFormat:
    def test_netted_entry_on_a_reducing_order_reads_netted(self, tmp_path):
        """12/09 10:01: DEPV2's long entry was the BUY that closed ShortOnly's short."""
        depv2 = _LongLater()
        coord, ex, posted = _wired(
            tmp_path, {"ShortOnly": _ShortOnce(), "DEPV2": depv2},
            real=("ShortOnly", "DEPV2"))
        coord.on_1m_bar(_bar(_at(9, 45), 38535), now=_at(9, 45))
        first = coord._pending_order["seq"]
        assert "`ShortOnly` (_ShortOnce) 進場 entry\n" in posted[-1][0]
        assert "對沖" not in posted[-1][0]
        assert coord.note_seq_fill(first, 38531, qty=1, now=_at(9, 46))
        assert coord.current_real_net_qty == -1

        depv2.go = True
        sent = coord.on_1m_bar(_bar(_at(10, 1), 38530), now=_at(10, 1))
        assert sent is not None and (sent.buy_sell, sent.target_net_qty) == ("BUY", 0)
        text, priority = posted[-1]
        assert priority is True
        assert text.startswith("📤 **委託送出 Order Sent**\n")
        assert "策略 Strategy: `DEPV2` (_LongLater) 進場 entry 對沖 netted\n" in text
        assert "方向: **BUY**" in text and "價格: MKT" in text and "模擬價: 38,530" in text
        assert "淨部位 Net: -1 → +0" in text
        seq = coord._pending_order["seq"]
        assert f"委託編號: `{seq}`" in text

        assert coord.note_seq_fill(seq, 38530, qty=1, now=_at(10, 1))
        text, priority = posted[-1]
        assert priority is True
        assert text.startswith("✅ **成交確認 Fill Confirmed** (帳戶平倉 account close) @**38,530**\n")
        assert "`DEPV2` (_LongLater) 進場 entry 對沖 netted" in text
        assert "淨部位 Net: -1 → +0" in text

    def test_exit_on_a_growing_order_reads_netted(self):
        text, _ = format_order_notice({
            "kind": "order_sent", "seq": "1", "side": "SELL", "qty": 1, "symbol": "TMF00",
            "from_net": 0, "to_net": -1, "price_hint": 1,
            "legs": [{"sleeve": "L", "strategy": "L", "action": "exit", "netted": True}],
        })
        assert "策略 Strategy: `L` 出場 exit 對沖 netted" in text

    def test_coordinator_marks_netted_by_account_effect(self, tmp_path):
        from src.portfolio.sleeve_fills import SleeveLeg

        coord = _coord(tmp_path, {"a": _ShortOnce()}, real=("a",))
        grow = NetOrderIntent(symbol="TMF00", current_net_qty=0, target_net_qty=-1,
                              delta_qty=-1, buy_sell="SELL", qty=1,
                              is_risk_reducing=False, price_hint=1)
        shrink = NetOrderIntent(symbol="TMF00", current_net_qty=-1, target_net_qty=0,
                                delta_qty=1, buy_sell="BUY", qty=1,
                                is_risk_reducing=True, price_hint=1)
        entry, exit_ = SleeveLeg("a", "entry", 1, "x"), SleeveLeg("a", "exit", 1, "x", 2)
        assert [n["netted"] for n in coord._leg_notes(grow, [entry, exit_])] == [False, True]
        assert [n["netted"] for n in coord._leg_notes(shrink, [entry, exit_])] == [True, False]

    def test_stop_flatten_without_legs_names_the_reason(self):
        text, _ = format_order_notice({
            "kind": "order_sent", "seq": "9", "side": "BUY", "qty": 1, "symbol": "TMF00",
            "from_net": -1, "to_net": 0, "price_hint": 1,
            "reason": "coordinator_stop_flatten", "legs": [],
        })
        assert "策略 Strategy: — 無單一策略歸屬 no sleeve leg (coordinator_stop_flatten)" in text

    def test_paper_sleeve_trades_post_nothing(self, tmp_path):
        coord, ex, posted = _wired(tmp_path, {"paper": _ShortOnce()}, real=())
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        assert ex.sent == [] and posted == []


class TestDeployedLine:
    def test_version_mode_real_names_paper_count_and_book(self, tmp_path):
        from version import APP_VERSION

        coord = _coord(tmp_path, {"ShortOnly": _ShortOnce(), "DEPV2": _LongLater(),
                                  "shadow": _ShortOnce()}, real=("ShortOnly", "DEPV2"))
        lines: list[str] = []
        post_portfolio_deployed(coord, mode="auto", alert=lines.append)
        assert len(lines) == 1
        text = lines[0]
        assert text.startswith(f"🚀 **投資組合啟動 Portfolio Deployed** v{APP_VERSION}\n")
        assert "模式 Mode: auto" in text
        assert "實單 Real (2): `ShortOnly`, `DEPV2`" in text
        assert "紙上 Paper: 1" in text and "部位 Book: +0" in text
        assert "HALTED" not in text

    def test_paper_portfolio_lists_no_real_sleeve_and_shows_a_halt(self, tmp_path):
        coord = _coord(tmp_path, {"ShortOnly": _ShortOnce()}, real=("ShortOnly",),
                       mode="paper")
        coord.guard.on_position_unknown("test halt")
        lines: list[str] = []
        post_portfolio_deployed(coord, mode="paper", alert=lines.append, version="9.9.9")
        assert "v9.9.9" in lines[0] and "實單 Real (0): —" in lines[0]
        assert "紙上 Paper: 1" in lines[0]
        assert "⛔ 停止交易中 HALTED: test halt" in lines[0]

    def test_live_start_uses_it(self):
        text = TEXT.read_text(encoding="utf-8")
        assert "[PORTFOLIO] started mode=" not in text
        start = text[text.find("def _start_portfolio"):text.find("def _start_auto_after_book")]
        assert "post_portfolio_deployed(" in start


class _Driver:
    def __init__(self, code):
        self.exit_code = code


class _App:
    _pending_restart_cmd = None


class TestStopNotice:
    @staticmethod
    def _traded(tmp_path):
        coord, ex, _posted = _wired(
            tmp_path, {"ShortOnly": _ShortOnce(), "shadow": _ShortOnce()},
            real=("ShortOnly",))
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        assert coord.note_seq_fill(coord._pending_order["seq"], 39310, qty=1, now=_at(9, 46))
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        assert coord.note_seq_fill(coord._pending_order["seq"], 38942, qty=1, now=_at(13, 43))
        coord.stop_all(keep_position=True)
        return coord

    def test_clean_stop_posts_one_stop_message(self, tmp_path):
        from src.live.headless import EXIT_OK

        coord = self._traded(tmp_path)
        lines: list[str] = []
        assert post_portfolio_stopped(coord, _Driver(EXIT_OK), _App(), {"started": True},
                                      alert=lines.append, log=lambda m: None)
        assert len(lines) == 1
        text = lines[0]
        assert text.startswith("🛑 **機器人停止 Bot Stopped** (portfolio)\n")
        assert "模式 Mode: auto | 部位 Book: +0" in text
        real_pnl = int(sum(t.pnl for t in coord.sleeves["ShortOnly"].broker.trades))
        paper_pnl = int(sum(t.pnl for t in coord.sleeves["shadow"].broker.trades))
        assert f"• `ShortOnly` (_ShortOnce): 交易 1 筆 (實單 real 1) | P&L: {real_pnl:+,}" in text
        assert f"紙上 Paper (1 sleeves, 模擬 sim): 交易 1 筆 | P&L: {paper_pnl:+,}" in text

    @pytest.mark.parametrize("case", ["restart", "refused", "crash", "not_started"])
    def test_other_exits_post_nothing(self, tmp_path, case):
        from src.live.headless import EXIT_DEPLOY_REFUSED, EXIT_OK

        coord = _coord(tmp_path, {"ShortOnly": _ShortOnce()}, real=("ShortOnly",))
        app, code, life = _App(), EXIT_OK, {"started": True}
        if case == "restart":
            app = _App()
            app._pending_restart_cmd = ["tai", "portfolio"]
        elif case == "refused":
            code = EXIT_DEPLOY_REFUSED
        elif case == "crash":
            code = None
        else:
            life = {"started": False}
        lines: list[str] = []
        assert not post_portfolio_stopped(coord, _Driver(code), app, life,
                                          alert=lines.append, log=lambda m: None)
        assert lines == []

    def test_a_failing_post_is_logged_not_raised(self, tmp_path):
        from src.live.headless import EXIT_OK

        coord = _coord(tmp_path, {"ShortOnly": _ShortOnce()}, real=("ShortOnly",))
        logs: list[str] = []

        def _down(msg):
            raise RuntimeError("discord down")

        assert not post_portfolio_stopped(coord, _Driver(EXIT_OK), _App(), {"started": True},
                                          alert=_down, log=logs.append)
        assert logs and "stop notice failed" in logs[0]

    def test_exit_path_queues_it_before_the_flush(self):
        text = TEXT.read_text(encoding="utf-8")
        body = text[text.find("root.mainloop()"):text.find("HALT_CLEAR_LOG")]
        assert -1 < body.find("end_portfolio(coord, lifecycle)") < body.find(
            "post_portfolio_stopped(") < body.find("flush_portfolio_discord()")


class TestBilingualAlerts:
    def test_halt_keeps_english_and_adds_zh(self, tmp_path):
        coord = _coord(tmp_path, {"a": _ShortOnce()}, real=("a",))
        coord.guard.on_position_unknown("fill timeout")
        msg = coord.alerts[-1]
        assert msg.startswith("[PORTFOLIO] HALT: broker position is UNCONFIRMED (book +0).")
        assert "Check the account and close by hand if needed." in msg
        assert "停止交易：券商部位未確認" in msg

    def test_stop_unconfirmed_keeps_the_text_the_deploy_skill_greps(self):
        text = TEXT.read_text(encoding="utf-8")
        body = text[text.find("def finish_operator_stop"):text.find("def begin_portfolio")]
        assert "STOP exit with the broker position UNCONFIRMED (" in body
        assert "停止時券商部位未確認" in body


class TestMarginSync:
    def test_slow_tick_helper_calls_it_and_contains_a_raise(self):
        calls: list[str] = []
        logs: list[str] = []

        class _App:
            def _check_margin_sync(self):
                calls.append("sync")
                raise RuntimeError("download bug")

        portfolio_margin_sync(_App(), logs.append)
        assert calls == ["sync"]
        assert logs == ["[PORTFOLIO] margin sync failed: [RuntimeError] download bug"]

    def test_check_margin_sync_needs_no_live_runner(self, monkeypatch):
        import run_backtest as rb

        polls: list[int] = []

        class _Sync:
            def __init__(self, path, *, notify, log):
                self.notify = notify

            def poll(self):
                polls.append(1)

        monkeypatch.setattr(rb._margin_table, "MarginSync", _Sync)

        class _Bare:      # no _live_runner, as in the portfolio process
            _settings = {}

        app = _Bare()
        rb.BacktestApp._check_margin_sync(app)
        rb.BacktestApp._check_margin_sync(app)
        assert polls == [1, 1] and isinstance(app._margin_sync, _Sync)
        assert not hasattr(app, "_live_runner")

    def test_slow_tick_runs_it_last_in_a_finally(self):
        text = TEXT.read_text(encoding="utf-8")
        slow = text[text.find("def _slow_tick"):text.find("def _restart_tick")]
        guard = slow.find('if stop_wait["active"]:')
        reports = slow.find("coord.maybe_session_end_reports()")
        sync = slow.find("portfolio_margin_sync(app, rb._log)")
        assert -1 < guard < reports < sync
        assert "finally:" in slow[reports:sync]
