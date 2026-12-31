"""Order notices say which sleeve holds what.

Real sleeves share one account. When a short sleeve is stopped out while a
long one still holds, the account goes from 0 to +1. The notice said "exit"
and the broker showed a new long, so it looked like a wrong order. The lot
is the long sleeve's.
"""

from __future__ import annotations

import pytest

from src.portfolio.notices import format_order_notice
from tests.test_portfolio_internal_cross import _build, _fill, _go

AFTER, NOW = "成交後持有 Holding after: ", "目前持有 Holding now: "


def _last(posted, n=1):
    """The last line of each of the last ``n`` notices."""
    return [text.splitlines()[-1] for text, _ in posted[-n:]]


def test_a_stopped_short_shows_whose_long_is_left(tmp_path):
    """A long holds, a short offsets it, and the short is stopped out."""
    coord, ex, posted = _build(tmp_path, a={1: "long"}, c={2: "short", 4: "exit"})
    _go(coord, [0])
    assert _last(posted) == [AFTER + "`A` 多 long 1"]
    _fill(coord, 39000)
    assert _last(posted) == [NOW + "`A` 多 long 1 @39,000"]

    _go(coord, [1])
    assert _last(posted) == [AFTER + "`A` 多 long 1 @39,000 · `C` 空 short 1"]
    _fill(coord, 38940)
    assert _last(posted) == [NOW + "`A` 多 long 1 @39,000 · `C` 空 short 1 @38,940"]
    assert coord.current_real_net_qty == 0

    _go(coord, [2, 3])
    sent = posted[-1][0]
    assert "`C` (ShortC) 出場 exit 對沖 netted" in sent and "Net: +0 → +1" in sent
    assert _last(posted) == [AFTER + "`A` 多 long 1 @39,000"]
    _fill(coord, 39070)
    assert "(帳戶開倉 account open) @**39,070**" in posted[-1][0]
    assert _last(posted) == [NOW + "`A` 多 long 1 @39,000"]
    assert len(ex.sent) == 3


def test_a_flat_account_says_so(tmp_path):
    coord, _, posted = _build(tmp_path, c={1: "short", 3: "exit"})
    _go(coord, [0])
    _fill(coord)
    _go(coord, [1, 2])
    _fill(coord)
    assert _last(posted, 2) == [AFTER + "無 none", NOW + "無 none"]


def test_no_line_when_the_sleeves_do_not_add_up_to_the_account(tmp_path, monkeypatch):
    """The order's sleeve could not be recorded: say nothing, not something wrong."""
    coord, ex, posted = _build(tmp_path, c={1: "short"})
    with monkeypatch.context() as patch:
        patch.setattr(coord, "_plan_legs", lambda _intent: 1 / 0)
        _go(coord, [0])
    _fill(coord)
    assert len(ex.sent) == 1 and len(posted) == 2
    assert not any("Holding" in text for text, _ in posted)


@pytest.mark.parametrize("fail", [False, True])
def test_a_failure_in_the_line_keeps_the_notice_and_the_order(tmp_path, monkeypatch, fail):
    coord, ex, posted = _build(tmp_path, a={1: "long", 3: "exit"})
    if fail:
        monkeypatch.setattr(coord, "_real_brokers", _Once(coord._real_brokers))
    for m in range(4):
        _go(coord, [m])
        if coord._pending_order is not None:
            _fill(coord)
    assert [(i.buy_sell, i.qty) for i in ex.sent] == [("BUY", 1), ("SELL", 1)]
    assert [text.split("**")[1] for text, _ in posted] == [
        "委託送出 Order Sent", "成交確認 Fill Confirmed"] * 2
    assert sum("Holding" in text for text, _ in posted) == (0 if fail else 4)


class _Once:
    """Raises only while the holders line is built."""

    def __init__(self, real):
        self.real = real

    def __call__(self):
        import sys
        if sys._getframe(1).f_code.co_name == "_add_holders":
            raise RuntimeError("bug in the line")
        return self.real()


@pytest.mark.parametrize("kind", ["order_failed", "fill_price_correction"])
def test_other_notices_have_no_line(kind):
    text, _ = format_order_notice({
        "kind": kind, "seq": "1", "side": "BUY", "qty": 1, "symbol": "TMF00",
        "holders": [{"sleeve": "A", "lots": 1, "price": 100}]})
    assert "Holding" not in text
