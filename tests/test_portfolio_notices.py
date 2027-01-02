"""Portfolio order-failed notices: first alert, 15-minute reminder, reset.

Issue #486. ``notices.py`` used to say the same reason is not posted
again until an order is accepted, so 15 rejected 1038 orders produced
one Discord line. The first alert stays immediate; while the same
reason repeats, a reminder goes out every 15 minutes with the count
and the first and last timestamps. An accepted order clears the state.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.portfolio import notices
from src.portfolio.notices import format_order_notice
from tests.test_portfolio_discord_parity import _wired
from tests.test_portfolio_sleeve_records import _ShortOnce, _at, _bar

TPE = timezone(timedelta(hours=8))
T0 = datetime(2026, 12, 23, 9, 16, tzinfo=TPE).timestamp()


class _Clock:
    def __init__(self, now=T0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


def _failed_payload(**extra):
    payload = {
        "kind": "order_failed",
        "side": "BUY",
        "qty": 1,
        "symbol": "TMF00",
        "from_net": 0,
        "to_net": 1,
        "failure": "錯誤碼 code 1038 SK_ERROR_CERT_NOT_VERIFIED",
        "legs": [{"sleeve": "DEPV2", "strategy": "DEPV2", "action": "entry"}],
    }
    payload.update(extra)
    return payload


def _gate(clock):
    cls = getattr(notices, "OrderFailedNoticeGate")
    return cls(clock=clock)


def test_reminder_interval_is_fifteen_minutes():
    assert getattr(notices, "ORDER_FAILED_REMINDER_S", None) == 15 * 60


def test_first_alert_is_immediate_and_repeats_under_15m_are_silent():
    clock = _Clock()
    gate = _gate(clock)
    first = gate.consider("code:1038")
    assert first is not None
    assert first["reminder"] is False
    assert first["count"] == 1
    gate.mark_posted()

    clock.advance(60)
    assert gate.consider("code:1038") is None
    clock.advance(13 * 60)
    assert gate.consider("code:1038") is None
    assert gate.count == 3


def test_fifteen_minute_reminder_includes_count_and_first_last_timestamps():
    clock = _Clock()
    gate = _gate(clock)
    first = gate.consider("code:1038")
    gate.mark_posted()
    first_at = first["first_at"]

    clock.advance(5 * 60)
    assert gate.consider("code:1038") is None
    clock.advance(10 * 60)
    reminder = gate.consider("code:1038")
    assert reminder is not None
    assert reminder["reminder"] is True
    assert reminder["count"] == 3
    assert reminder["first_at"] == first_at
    assert reminder["last_at"] == clock.now
    gate.mark_posted()

    text, priority = format_order_notice(_failed_payload(
        reminder=True,
        repeat_count=reminder["count"],
        first_at=reminder["first_at"],
        last_at=reminder["last_at"],
    ))
    assert priority is True
    assert text.startswith("❌ **委託失敗 Order Failed**\n")
    assert "3" in text
    assert "09:16" in text
    assert "09:31" in text
    assert "同一原因不再重複通知" not in text


def test_accepted_order_clears_reminder_state():
    clock = _Clock()
    gate = _gate(clock)
    assert gate.consider("code:1038") is not None
    gate.mark_posted()
    clock.advance(60)
    assert gate.consider("code:1038") is None
    gate.note_accepted()
    again = gate.consider("code:1038")
    assert again is not None
    assert again["reminder"] is False
    assert again["count"] == 1


def test_failed_post_does_not_latch_the_first_alert():
    clock = _Clock()
    gate = _gate(clock)
    assert gate.consider("code:1038") is not None
    retry = gate.consider("code:1038")
    assert retry is not None
    assert retry["reminder"] is False


def test_coordinator_posts_first_alert_then_15m_reminder_then_clears(tmp_path):
    clock = _Clock()
    coord, ex, posted = _wired(tmp_path, {"short": _ShortOnce()}, real=("short",))
    coord._order_failed_gate = _gate(clock)
    ex.decline = ("code:1038", "錯誤碼 code 1038 | Cert Not Verified")

    assert coord.on_1m_bar(_bar(_at(9, 16)), now=_at(9, 16)) is None
    assert len(posted) == 1
    assert posted[0][0].startswith("❌ **委託失敗 Order Failed**")
    assert "1038" in posted[0][0]

    clock.advance(60)
    coord.rebalance(now=_at(9, 17))
    coord.rebalance(now=_at(9, 18))
    assert len(posted) == 1

    clock.advance(14 * 60)
    coord.rebalance(now=_at(9, 31))
    assert len(posted) == 2
    reminder = posted[-1][0]
    assert reminder.startswith("❌ **委託失敗 Order Failed**")
    assert "1038" in reminder
    assert "09:16" in reminder
    assert "09:31" in reminder

    ex.decline = None
    sent = coord.rebalance(now=_at(9, 32))
    assert sent is not None
    seq = coord._pending_order["seq"]
    assert coord.note_order_rejected(seq, now=_at(9, 32))
    # #603: the reject itself posts one Order Failed. The sleeve stays
    # flat, so the next rebalance does not send and cannot decline again.
    assert posted[-1][0].startswith("❌ **委託失敗 Order Failed**")
    assert "nothing filled" in posted[-1][0]
    assert len([text for text, _p in posted if text.startswith("❌")]) == 3
    clock.advance(60)
    ex.decline = ("code:1038", "錯誤碼 code 1038 | Cert Not Verified")
    posted_after_reject = len(posted)
    coord.rebalance(now=_at(9, 33))
    assert len(posted) == posted_after_reject
    assert coord._pending_order is None
