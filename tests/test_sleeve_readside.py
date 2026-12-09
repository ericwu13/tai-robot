"""Read-side coordinator sleeve labels.

session.json on a sleeve stays paper with real_entry_price 0. Readers
take mode and, when the sleeve is the only matching holder, the real
entry from portfolio_state.json. Per-bot directories and a missing or
corrupt book stay on the session values.
"""

from __future__ import annotations

import json
import os
from datetime import datetime

import pytest

from scripts.dashboard import snapshot
from scripts.monitor import daily_review
from scripts.monitor.common import TZ_TPE
from src.live import headless as hl
from src.utils import sleeve_book
from src.utils.sleeve_book import sleeve_view

NOW = datetime(2026, 11, 6, 10, 0, tzinfo=TZ_TPE)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def _alive(_pid):
    return False


def _sleeve(sid, mode, virt, *, name="Demo", trades=0, pnl=0.0):
    return {
        "sleeve_id": sid,
        "strategy_name": name,
        "family": "short_other",
        "execution_mode": mode,
        "role": "static",
        "virtual_position": virt,
        "trades": trades,
        "virtual_pnl": pnl,
        "news_idle": False,
        "regime_idle": False,
    }


def _session(path, *, mode="paper", side="SHORT", size=1, sim=45100, real=0,
             trades=None, symbol="TMF00", bot_name="short_core", saved_at=None,
             cum=0):
    path.mkdir(parents=True, exist_ok=True)
    data = {
        "strategy": "Demo",
        "symbol": symbol,
        "bot_name": bot_name,
        "point_value": 10,
        "target_interval": 60,
        "trading_mode": mode,
        "broker": {
            "position_size": size,
            "position_side": side if size else None,
            "entry_price": sim,
            "real_entry_price": real,
            "trades": trades or [],
            "_cumulative_pnl": cum,
            "point_value": 10,
        },
    }
    if saved_at is not None:
        data["saved_at"] = saved_at
    (path / "session.json").write_text(json.dumps(data), encoding="utf-8")
    (path / "bars_1m_20261106.csv").write_text(
        "datetime,open,high,low,close,volume\n"
        "2026/11/06 09:30,45000,45010,44990,45000,1\n",
        encoding="utf-8")
    (path / ".lock").write_text("4242")
    return path


def _state(directory, sleeves, *, symbol="TMF00", net=-1, avg=44000,
           portfolio_mode="auto", include_avg=True, stats_avg=None,
           updated_at=None):
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "symbol": symbol,
        "execution_mode": portfolio_mode,
        "current_real_net_qty": net,
        "sleeves": sleeves,
        "stats": {},
    }
    if updated_at is not None:
        payload["updated_at"] = updated_at
    if include_avg:
        payload["avg_real_entry_price"] = avg
    if stats_avg is not None:
        payload["stats"]["avg_real_entry_price"] = stats_avg
    elif include_avg:
        payload["stats"]["avg_real_entry_price"] = avg
    path = directory / "portfolio_state.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _summary(bot_dir):
    return snapshot.bot_summary(NOW, str(bot_dir), pid_alive_fn=_alive)


def _book(base, sleeves, **kwargs):
    return _state(base / "_portfolio", sleeves, **kwargs)


def test_real_sleeve_sole_holder_shows_auto_and_avg(tmp_path, monkeypatch):
    """The sleeve holding the whole real book shows auto and the average."""
    short = _session(tmp_path / "TMF00_short_core", side="SHORT", sim=45100, real=0)
    paper = _session(
        tmp_path / "TMF00_paper_shadow", side="LONG", size=0, sim=45100, real=0,
        bot_name="paper_shadow")
    _book(tmp_path, [
        _sleeve("short_core", "real", -1),
        _sleeve("paper_shadow", "paper", 0),
    ], net=-1, avg=44000, portfolio_mode="auto")
    before = (tmp_path / "_portfolio" / "portfolio_state.json").read_bytes()

    got = _summary(short)
    assert got["trading_mode"] == "auto"
    assert got["position"]["real_entry_price"] == 44000
    assert got["position"]["entry_price"] == 45100
    assert got["position"]["unrealized"] == (45000 - 44000) * -1 * 10
    assert _summary(paper)["trading_mode"] == "paper"
    assert _summary(paper)["position"] is None

    info = hl.bot_info(str(tmp_path), "TMF00", "short_core")
    assert info.trading_mode == "auto"
    assert info.position == "SHORT @ 44,000"

    monkeypatch.setattr(daily_review, "pid_alive", lambda pid: True)
    lines, idle = daily_review._bot_one_liners(str(tmp_path))
    assert idle == 0
    assert "• TMF00_short_core: -/Demo | auto | pnl +0 | lock pid 4242" in lines
    assert "• TMF00_paper_shadow: -/Demo | paper | pnl +0 | lock pid 4242" in lines
    assert (tmp_path / "_portfolio" / "portfolio_state.json").read_bytes() == before


def test_fleet_trade_row_uses_the_sleeve_mode(tmp_path):
    trade = {
        "side": "SHORT", "qty": 1, "entry_price": 45100, "exit_price": 45000,
        "entry_dt": "2026-11-06 09:00", "exit_dt": "2026-11-06 09:30",
        "pnl": 1000, "exit_tag": "tp", "source": "paper", "real_entry_price": 0,
    }
    plain_trade = {
        "side": "LONG", "qty": 1, "entry_price": 25000, "exit_price": 25010,
        "entry_dt": "2026-11-06 09:00", "exit_dt": "2026-11-06 09:30",
        "pnl": 100, "exit_tag": "tp", "source": "paper",
    }
    _session(tmp_path / "TMF00_short_core", trades=[trade])
    _session(
        tmp_path / "TX00_plain", mode="semi_auto", side="LONG", sim=25000,
        real=123, symbol="TX00", bot_name="plain", trades=[plain_trade])
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=44000)
    got = snapshot.fleet_trades(NOW, str(tmp_path), pid_alive_fn=_alive)
    rows = {(r["bot_id"], r["trading_mode"], r["real_status"]) for r in got["trades"]}
    assert ("TMF00_short_core", "auto", "") in rows
    assert ("TX00_plain", "semi_auto", "") in rows


def test_long_sole_holder_uses_the_signed_book(tmp_path):
    bot = _session(tmp_path / "TMF00_long_core", side="LONG", sim=45100, real=0,
                   bot_name="long_core")
    _book(tmp_path, [_sleeve("long_core", "Real", 1)], net=1, avg=44000.0)
    got = _summary(bot)
    assert got["trading_mode"] == "auto"
    assert got["position"]["side"] == "LONG"
    assert got["position"]["real_entry_price"] == 44000
    assert got["position"]["unrealized"] == (45000 - 44000) * 10


@pytest.mark.parametrize("virt,net", [(-1, 1), (-1, -2)])
def test_direction_or_qty_mismatch_keeps_the_session_entry(tmp_path, virt, net):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", virt)], net=net, avg=44000)
    got = _summary(bot)
    assert got["trading_mode"] == "auto"
    assert got["session_stale"] is False
    assert got["position"]["real_entry_price"] == 0
    assert got["position"]["unrealized"] == (45000 - 45100) * -1 * 10


def test_book_size_replaces_the_session_size_without_inventing_an_entry(tmp_path):
    # Sleeve -2 against a net of -1: the book's size wins, its average is
    # not this sleeve's, and the session's sim entry belongs to a 1-lot
    # position. No entry, no unrealized P&L.
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -2)], net=-1, avg=44000)
    got = _summary(bot)
    assert got["session_stale"] is True
    assert got["sleeve"]["stale"] == ["position"]
    pos = got["position"]
    assert (pos["side"], pos["size"], pos["source"]) == ("SHORT", 2, "book")
    assert (pos["entry_price"], pos["real_entry_price"], pos["unrealized"]) == (0, 0, None)


def test_overlapping_real_holders_keep_the_session_entry(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [
        _sleeve("short_core", "real", -1),
        _sleeve("other", "real", -1),
    ], net=-1, avg=44000)
    got = _summary(bot)
    assert got["trading_mode"] == "auto"
    assert got["position"]["real_entry_price"] == 0
    assert hl.bot_info(str(tmp_path), "TMF00", "short_core").position == "SHORT @ 45,100"


def test_a_paper_holder_is_not_in_the_real_book(tmp_path):
    # The coordinator sends no order for a paper sleeve, so its sim
    # position is not part of current_real_net_qty.
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [
        _sleeve("short_core", "real", -1),
        _sleeve("other", "paper", -1),
    ], net=-1, avg=44000)
    got = _summary(bot)
    assert got["position"]["real_entry_price"] == 44000
    assert hl.bot_info(str(tmp_path), "TMF00", "short_core").position == "SHORT @ 44,000"


def test_avg_zero_keeps_the_session_entry(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=0)
    got = _summary(bot)
    assert got["trading_mode"] == "auto"
    assert got["position"]["real_entry_price"] == 0


def test_top_level_zero_does_not_use_the_stats_average(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=0,
          stats_avg=44000)
    assert _summary(bot)["position"]["real_entry_price"] == 0


def test_stats_average_when_the_top_level_key_is_absent(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1,
          include_avg=False, stats_avg=44000)
    assert _summary(bot)["position"]["real_entry_price"] == 44000
    raw = json.loads((tmp_path / "_portfolio" / "portfolio_state.json").read_text())
    raw["avg_real_entry_price"] = None
    (tmp_path / "_portfolio" / "portfolio_state.json").write_text(
        json.dumps(raw), encoding="utf-8")
    assert _summary(bot)["position"]["real_entry_price"] == 44000


def test_fractional_average_truncates_like_other_prices(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=44000.9)
    assert _summary(bot)["position"]["real_entry_price"] == 44000


def test_paper_sleeve_sole_holder_is_unchanged(tmp_path):
    paper = _session(tmp_path / "TMF00_paper_shadow", bot_name="paper_shadow")
    real = _session(tmp_path / "TMF00_short_core", size=0, bot_name="short_core")
    _book(tmp_path, [
        _sleeve("paper_shadow", "paper", -1),
        _sleeve("short_core", "real", 0),
    ], net=-1, avg=44000)
    got = _summary(paper)
    assert got["trading_mode"] == "paper"
    assert got["position"]["real_entry_price"] == 0
    assert got["position"]["unrealized"] == (45000 - 45100) * -1 * 10
    assert _summary(real)["trading_mode"] == "auto"
    assert _summary(real)["position"] is None
    assert hl.bot_info(str(tmp_path), "TMF00", "paper_shadow").position == "SHORT @ 45,100"


def test_per_bot_dir_is_unchanged_beside_a_portfolio(tmp_path):
    plain = _session(
        tmp_path / "TX00_plain", mode="semi_auto", side="LONG", sim=25000,
        real=123, symbol="TX00", bot_name="plain")
    _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=44000)
    got = _summary(plain)
    assert got["trading_mode"] == "semi_auto"
    assert got["position"]["real_entry_price"] == 123
    assert got["position"]["entry_price"] == 25000
    assert got["position"]["unrealized"] == (45000 - 123) * 10
    info = hl.bot_info(str(tmp_path), "TX00", "plain")
    assert info.trading_mode == "semi_auto"
    assert info.position == "LONG @ 25,000"


def test_missing_portfolio_state_keeps_the_session(tmp_path, monkeypatch):
    bot = _session(tmp_path / "TMF00_short_core", mode="paper", real=0)
    assert sleeve_view(str(bot)) is None
    got = _summary(bot)
    assert got["trading_mode"] == "paper"
    assert got["position"]["real_entry_price"] == 0
    info = hl.bot_info(str(tmp_path), "TMF00", "short_core")
    assert info.trading_mode == "paper"
    assert info.position == "SHORT @ 45,100"
    monkeypatch.setattr(daily_review, "pid_alive", lambda pid: True)
    lines, _idle = daily_review._bot_one_liners(str(tmp_path))
    assert lines == ["• TMF00_short_core: -/Demo | paper | pnl +0 | lock pid 4242"]


def test_corrupt_portfolio_state_keeps_the_session(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    state = tmp_path / "_portfolio"
    state.mkdir()
    (state / "portfolio_state.json").write_text("{not json", encoding="utf-8")
    assert sleeve_view(str(bot)) is None
    got = _summary(bot)
    assert got["trading_mode"] == "paper"
    assert got["position"]["real_entry_price"] == 0


def test_non_object_portfolio_state_keeps_the_session(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    state = tmp_path / "_portfolio"
    state.mkdir()
    (state / "portfolio_state.json").write_text("[]", encoding="utf-8")
    assert sleeve_view(str(bot)) is None
    assert _summary(bot)["trading_mode"] == "paper"


def test_two_state_files_are_not_guessed(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    sleeves = [_sleeve("short_core", "real", -1)]
    _state(tmp_path / "_portfolio", sleeves, net=-1, avg=44000)
    _state(tmp_path / "_other", sleeves, net=-1, avg=43000)
    assert sleeve_view(str(bot)) is None
    got = _summary(bot)
    assert got["trading_mode"] == "paper"
    assert got["position"]["real_entry_price"] == 0


def test_symbol_or_id_mismatch_is_not_a_sleeve(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], symbol="MTX00",
          net=-1, avg=44000)
    assert sleeve_view(str(bot)) is None
    assert _summary(bot)["trading_mode"] == "paper"
    _book(tmp_path, [_sleeve("other_core", "real", -1)], symbol="TMF00",
          net=-1, avg=44000)
    assert sleeve_view(str(bot)) is None


def test_unreadable_position_does_not_invent_an_entry(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    row = _sleeve("short_core", "real", -1)
    del row["virtual_position"]
    _book(tmp_path, [row, _sleeve("other", "paper", 0)], net=-1, avg=44000)
    got = _summary(bot)
    assert got["trading_mode"] == "auto"
    assert got["position"]["real_entry_price"] == 0

    frac = _session(tmp_path / "TMF00_frac_core", bot_name="frac_core")
    _book(tmp_path, [_sleeve("frac_core", "real", 1.5)], net=1, avg=44000)
    assert _summary(frac)["trading_mode"] == "auto"
    assert _summary(frac)["position"]["real_entry_price"] == 0


def test_fleet_snapshot_reads_the_book_once(tmp_path, monkeypatch):
    """N sleeve directories in one fleet snapshot open the file once."""
    _session(tmp_path / "TMF00_short_core")
    _session(tmp_path / "TMF00_paper_shadow", size=0, bot_name="paper_shadow")
    _session(tmp_path / "TMF00_other_core", size=0, side="LONG", bot_name="other_core")
    _book(tmp_path, [
        _sleeve("short_core", "real", -1),
        _sleeve("paper_shadow", "paper", 0),
        _sleeve("other_core", "paper", 0),
    ], net=-1, avg=44000)
    calls = []
    real = sleeve_book._read_book_bytes

    def counting(path):
        calls.append(os.path.abspath(path))
        return real(path)

    monkeypatch.setattr(sleeve_book, "_read_book_bytes", counting)
    got = snapshot.fleet(NOW, str(tmp_path), pid_alive_fn=_alive)
    assert len(calls) == 1
    modes = {bot["id"]: bot["trading_mode"] for bot in got["bots"]}
    assert modes["TMF00_short_core"] == "auto"
    assert modes["TMF00_paper_shadow"] == "paper"
    assert modes["TMF00_other_core"] == "paper"
    short = next(bot for bot in got["bots"] if bot["id"] == "TMF00_short_core")
    assert short["position"]["real_entry_price"] == 44000


def test_failed_read_is_not_stuck(tmp_path, monkeypatch):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=44000)
    real = sleeve_book._open_book
    calls = {"n": 0}

    def flaky(path, share):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError("busy")
        return real(path, share)

    monkeypatch.setattr(sleeve_book, "_open_book", flaky)
    assert sleeve_view(
        str(bot), session_side="SHORT", session_size=1) is None
    got = sleeve_view(str(bot), session_side="SHORT", session_size=1)
    assert got is not None and got.mode == "auto" and got.real_entry == 44000
    assert calls["n"] == 2


def test_opposite_session_side_shows_the_book_side(tmp_path):
    # Reed's P3 on #431: the average must not land on a stale session's
    # side. The book's side is shown instead, with its own average.
    bot = _session(tmp_path / "TMF00_short_core", side="LONG", size=1)
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=44000)
    got = _summary(bot)
    assert got["trading_mode"] == "auto"
    assert got["session_stale"] is True
    assert got["position"]["side"] == "SHORT"
    assert got["position"]["entry_price"] == 0
    assert got["position"]["real_entry_price"] == 44000
    assert got["position"]["unrealized"] == (45000 - 44000) * -1 * 10
    info = hl.bot_info(str(tmp_path), "TMF00", "short_core")
    assert info.position == "SHORT @ 44,000 (session stale)"
    assert info.session_stale is True


def test_different_session_size_shows_the_book_size(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core", side="SHORT", size=2)
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=44000)
    got = _summary(bot)
    assert got["trading_mode"] == "auto"
    assert got["position"]["size"] == 1
    assert got["position"]["real_entry_price"] == 44000
    assert got["position"]["unrealized"] == (45000 - 44000) * -1 * 10


def test_bot_info_corrupt_state_keeps_the_session(tmp_path, monkeypatch):
    _session(tmp_path / "TMF00_short_core")
    state = tmp_path / "_portfolio"
    state.mkdir()
    (state / "portfolio_state.json").write_text("{not json", encoding="utf-8")
    info = hl.bot_info(str(tmp_path), "TMF00", "short_core")
    assert info.trading_mode == "paper"
    assert info.position == "SHORT @ 45,100"

    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=44000)

    def denied(path, share):
        raise PermissionError(5, "access denied", path)

    monkeypatch.setattr(sleeve_book, "_open_book", denied)
    info = hl.bot_info(str(tmp_path), "TMF00", "short_core")
    assert info.trading_mode == "paper"
    assert info.position == "SHORT @ 45,100"


def test_nondict_sleeves_and_bad_numbers_do_not_raise(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    path = _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=44000)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["sleeves"] = [None, "nope", 3]
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert sleeve_view(str(bot), session_side="SHORT", session_size=1) is None

    raw["sleeves"] = [_sleeve("short_core", "real", "nope")]
    path.write_text(json.dumps(raw), encoding="utf-8")
    got = sleeve_view(str(bot), session_side="SHORT", session_size=1)
    assert got is not None and got.mode == "auto" and got.real_entry is None

    row = _sleeve("short_core", "real", -1)
    raw["sleeves"] = [row]
    raw["avg_real_entry_price"] = "nope"
    raw["stats"] = {"avg_real_entry_price": "nope"}
    path.write_text(json.dumps(raw), encoding="utf-8")
    got = sleeve_view(str(bot), session_side="SHORT", session_size=1)
    assert got is not None and got.mode == "auto" and got.real_entry is None


def _windows_replace(holders, src, dst):
    """Stand-in for Windows ``os.replace`` against open handles.

    Real Windows is not required. A holder blocks the replace unless its
    share mask is ``FILE_SHARE_READ|FILE_SHARE_WRITE|FILE_SHARE_DELETE``.
    ``fileio.open_shared`` uses that same mask and, while the handle is
    still open, ``os.replace`` still fails on Windows; this reader asks
    for the mask and closes before it returns. A narrower mask must fail
    the stand-in so the check is not vacuous.
    """
    for share in holders:
        if (int(share) & sleeve_book.SHARE_ALL) != sleeve_book.SHARE_ALL:
            raise PermissionError(32, "sharing violation", str(dst))
    os.replace(src, dst)


def test_share_all_read_does_not_block_replace(tmp_path, monkeypatch):
    target = tmp_path / "portfolio_state.json"
    target.write_bytes(b'{"symbol":"TMF00","sleeves":[]}')
    nxt = tmp_path / "next.json"
    nxt.write_bytes(b'{"symbol":"TMF00","sleeves":[],"replaced":1}')
    holders: list[int] = []
    real_open = sleeve_book._open_book

    def wrapped(path, share):
        assert share == sleeve_book.SHARE_ALL == 0x1 | 0x2 | 0x4
        holders.append(share)
        # The stand-in models the open handle with ``holders``. The bytes
        # are taken now and the OS handle closed, so the real os.replace
        # below behaves the same on Windows (where any open handle blocks
        # it) and POSIX.
        with real_open(path, share) as raw:
            data = raw.read()

        class _Proxy:
            def read(self, *args, **kwargs):
                _windows_replace(holders, nxt, target)
                return data

            def close(self):
                if share in holders:
                    holders.remove(share)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()
                return False

        return _Proxy()

    monkeypatch.setattr(sleeve_book, "_open_book", wrapped)
    parsed = sleeve_book._parse_book(str(target))
    assert parsed == {"symbol": "TMF00", "sleeves": []}
    assert json.loads(target.read_text(encoding="utf-8"))["replaced"] == 1
    assert holders == []
    fresh = tmp_path / "again.json"
    fresh.write_bytes(b"{}")
    os.replace(fresh, target)
    assert target.read_bytes() == b"{}"
    with pytest.raises(PermissionError):
        _windows_replace([sleeve_book.SHARE_READ | sleeve_book.SHARE_WRITE],
                         nxt, target)


def test_windows_opener_requests_share_all_and_swallows_permission_error(
        monkeypatch):
    from src.utils import fileio
    monkeypatch.setattr(sleeve_book.os, "name", "nt")
    seen = {}

    def fake(path, share):
        seen["share"] = share
        raise PermissionError(5, "access denied", path)

    monkeypatch.setattr(sleeve_book, "_open_book_nt", fake)
    assert sleeve_book._read_book_bytes("portfolio_state.json") is None
    assert seen["share"] == sleeve_book.SHARE_ALL == fileio._FILE_SHARE_ALL


def test_unknown_execution_mode_keeps_the_session(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core", mode="paper")
    _book(tmp_path, [_sleeve("short_core", "shadow", -1)], net=-1, avg=44000)
    assert sleeve_view(str(bot)) is None
    assert _summary(bot)["trading_mode"] == "paper"
    assert _summary(bot)["position"]["real_entry_price"] == 0


# ── #432: a stale sleeve session.json, the book wins ──
#
# 2026-12-07: ShortOnly (real, auto portfolio) shorted at 09:46, which
# saved session.json, and the 13:43 session-end close did not save it.
# At 14:10 the book said flat, 38 trades, +4,500 today; the session said
# SHORT 1, 37 trades. DEPV2's session agreed with the book.

NOW_1207 = datetime(2026, 12, 7, 14, 10, tzinfo=TZ_TPE)
BOOK_AT = "2026-12-07T14:10:00+08:00"


def _old_trades(n, pnl_each=950):
    return [{
        "side": "SHORT", "qty": 1, "entry_price": 40000, "exit_price": 39905,
        "entry_dt": "2026-12-01 09:00", "exit_dt": "2026-12-01 10:00",
        "pnl": pnl_each, "exit_tag": "tp", "source": "paper",
    } for _ in range(n)]


def _incident(base, *, short_saved="2026-12-07T09:46:00", portfolio_mode="auto",
              book_at=BOOK_AT):
    short = _session(
        base / "TMF00_ShortOnly", side="SHORT", size=1, sim=39392,
        trades=_old_trades(37), cum=37 * 950, saved_at=short_saved,
        bot_name="ShortOnly")
    depv2 = _session(
        base / "TMF00_DEPV2", mode="auto", size=0, trades=_old_trades(5),
        cum=5 * 950, saved_at="2026-12-07T07:26:03", bot_name="DEPV2")
    _book(base, [
        _sleeve("ShortOnly", "real", 0, trades=38, pnl=37 * 950 + 4500.0),
        _sleeve("DEPV2", "real", 0, trades=5, pnl=5 * 950.0),
    ], net=0, avg=0, portfolio_mode=portfolio_mode, updated_at=book_at)
    return short, depv2


def test_incident_stale_short_shows_the_book(tmp_path, monkeypatch):
    short, depv2 = _incident(tmp_path)
    got = snapshot.bot_summary(NOW_1207, str(short), pid_alive_fn=_alive)
    assert got["trading_mode"] == "auto"
    assert got["position"] is None                    # was SHORT 1 @ 39,392
    assert got["session_stale"] is True
    assert got["sleeve"]["stale"] == ["position", "trades"]
    assert (got["sleeve"]["session_position"], got["sleeve"]["book_position"]) == (-1, 0)
    assert (got["sleeve"]["added_trades"], got["sleeve"]["added_pnl"]) == (1, 4500)
    assert got["sleeve"]["added_today"] is True
    assert (got["trades"], got["pnl_total"]) == (38, 37 * 950 + 4500)
    assert (got["trades_today"], got["pnl_today"]) == (1, 4500)

    info = hl.bot_info(str(tmp_path), "TMF00", "ShortOnly")
    assert info.trading_mode == "auto"
    assert info.position == "Flat (session stale)"
    assert (info.trades, info.pnl) == (38, 37 * 950 + 4500)

    monkeypatch.setattr(daily_review, "pid_alive", lambda pid: True)
    lines, _idle = daily_review._bot_one_liners(str(tmp_path))
    assert (f"• TMF00_ShortOnly: -/Demo | auto | pnl +{37 * 950 + 4500} | "
            "lock pid 4242 | session stale") in lines


def test_session_that_agrees_with_the_book_is_unchanged(tmp_path):
    _short, depv2 = _incident(tmp_path)
    got = snapshot.bot_summary(NOW_1207, str(depv2), pid_alive_fn=_alive)
    assert got["trading_mode"] == "auto"
    assert got["session_stale"] is False
    assert got["sleeve"]["stale"] == []
    assert got["sleeve"]["added_trades"] == 0
    assert got["position"] is None
    assert (got["trades"], got["pnl_total"], got["pnl_today"]) == (5, 5 * 950, 0)
    info = hl.bot_info(str(tmp_path), "TMF00", "DEPV2")
    assert (info.position, info.session_stale) == ("Flat", False)


def test_agreeing_open_position_keeps_session_values(tmp_path):
    # The write side fixed: the session saved the 09:46 entry and the book
    # agrees. Sim entry, entry time and source stay the session's.
    bot = _session(tmp_path / "TMF00_ShortOnly", side="SHORT", sim=39392,
                   saved_at="2026-12-07T09:46:00", bot_name="ShortOnly")
    _book(tmp_path, [_sleeve("ShortOnly", "real", -1)], net=-1, avg=39309,
          updated_at=BOOK_AT)
    got = snapshot.bot_summary(NOW_1207, str(bot), pid_alive_fn=_alive)
    assert got["session_stale"] is False
    pos = got["position"]
    assert (pos["side"], pos["size"], pos["source"]) == ("SHORT", 1, "session")
    assert (pos["entry_price"], pos["real_entry_price"]) == (39392, 39309)


def test_session_saved_after_the_book_is_kept(tmp_path):
    # The book is rewritten on every rebalance. A session saved after it
    # is the fresher one and must not be overridden or flagged.
    short, _depv2 = _incident(tmp_path, short_saved="2026-12-07T14:10:30")
    got = snapshot.bot_summary(NOW_1207, str(short), pid_alive_fn=_alive)
    assert got["trading_mode"] == "auto"
    assert got["session_stale"] is False
    assert got["sleeve"]["stale"] == []
    assert got["position"]["side"] == "SHORT" and got["position"]["source"] == "session"
    assert got["trades"] == 37
    view = sleeve_view(str(short), session_side="SHORT", session_size=1,
                       session_saved_at="2026-12-07T14:10:30",
                       session_trades=37)
    assert view.position is None and view.stale == ()


def test_session_saved_before_the_trading_day_adds_totals_only(tmp_path):
    short, _depv2 = _incident(tmp_path, short_saved="2026-12-03T10:00:00")
    got = snapshot.bot_summary(NOW_1207, str(short), pid_alive_fn=_alive)
    assert got["session_stale"] is True
    assert (got["trades"], got["pnl_total"]) == (38, 37 * 950 + 4500)
    assert (got["trades_today"], got["pnl_today"]) == (0, 0)
    assert got["sleeve"]["added_today"] is False


def test_paper_portfolio_shows_every_sleeve_as_paper(tmp_path, monkeypatch):
    bot = _session(tmp_path / "TMF00_short_core", mode="auto")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=44000,
          portfolio_mode="paper")
    got = _summary(bot)
    assert got["trading_mode"] == "paper"
    assert got["position"]["real_entry_price"] == 0      # no real fills in paper
    fleet = snapshot.fleet(NOW, str(tmp_path), pid_alive_fn=_alive)
    assert [b["trading_mode"] for b in fleet["bots"]] == ["paper"]
    assert hl.bot_info(str(tmp_path), "TMF00", "short_core").trading_mode == "paper"
    monkeypatch.setattr(daily_review, "pid_alive", lambda pid: True)
    lines, _idle = daily_review._bot_one_liners(str(tmp_path))
    assert lines == ["• TMF00_short_core: -/Demo | paper | pnl +0 | lock pid 4242"]


def test_flat_session_with_a_book_position_shows_the_book(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core", size=0)
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=44000)
    got = _summary(bot)
    assert got["session_stale"] is True
    pos = got["position"]
    assert (pos["side"], pos["size"], pos["source"]) == ("SHORT", 1, "book")
    assert (pos["entry_price"], pos["real_entry_price"]) == (0, 44000)
    assert pos["unrealized"] == (45000 - 44000) * -1 * 10


def test_unreadable_book_trades_or_pnl_add_nothing(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core", trades=_old_trades(2), cum=1900)
    row = _sleeve("short_core", "real", -1, trades=3, pnl=None)
    _book(tmp_path, [row], net=-1, avg=44000)
    got = _summary(bot)
    assert got["sleeve"]["stale"] == ["trades"]
    assert (got["trades"], got["pnl_total"], got["sleeve"]["added_trades"]) == (2, 1900, 0)
    row = _sleeve("short_core", "real", -1, trades=1, pnl=950.0)
    _book(tmp_path, [row], net=-1, avg=44000)
    got = _summary(bot)                                   # book behind: no subtraction
    assert (got["trades"], got["pnl_total"]) == (2, 1900)


def test_saved_at_is_read_as_tpe_against_an_aware_book_stamp():
    assert sleeve_book._after("2026-12-07T14:10:01", "2026-12-07T14:10:00+08:00")
    assert not sleeve_book._after("2026-12-07T14:10:00", "2026-12-07T14:10:00+08:00")
    assert not sleeve_book._after("2026-12-07T14:10:01", "2026-12-07T06:10:30+00:00")
    assert not sleeve_book._after("garbage", BOOK_AT)
    assert not sleeve_book._after("2026-12-07T14:10:01", None)


def test_check_bots_reports_the_book_and_grades_its_position(tmp_path):
    from scripts.monitor import check_bots
    short, _depv2 = _incident(tmp_path)
    _findings, lines = check_bots.check_bots(NOW_1207, str(tmp_path), pid_alive_fn=_alive)
    text = "\n".join(lines)
    assert "  session: Demo | auto | saved 2026-12-07T09:46:00" in text
    assert ("  portfolio_state: position +0 | trades 38 | updated "
            f"{BOOK_AT} — session.json stale (position, trades)") in text
    # A flat session whose book holds a lot still grades as holding.
    flat = _session(tmp_path / "TMF00_late", size=0, bot_name="late")
    _book(tmp_path, [_sleeve("late", "real", -1)], net=-1, avg=44000)
    assert check_bots._session_position_open(str(flat)) is True
    assert check_bots._session_position_open(str(short)) is True   # session side
    plain = _session(tmp_path / "TX00_plain", size=0, symbol="TX00", bot_name="plain")
    assert check_bots._session_position_open(str(plain)) is False


def test_pnl_history_puts_missing_trades_on_the_current_session(tmp_path):
    from scripts.dashboard import pnl_history
    short, _depv2 = _incident(tmp_path)
    points = pnl_history.bot_history(NOW_1207, str(short))
    current = [p for p in points if p["is_current"]]
    assert len(current) == 1
    assert (current[0]["trades"], current[0]["sim_pnl"]) == (1, 4500)
    assert current[0]["real_pnl"] == 0
    assert points[-1]["sim_cumulative"] == 37 * 950 + 4500
    fleet = pnl_history.fleet_history(
        NOW_1207, str(tmp_path), include_retired=True)
    assert [p for p in fleet if p["is_current"]][0]["sim_pnl"] == 4500


# ── Production layout and the stat cache ──
#
# portfolio.yaml on the portfolio machine: log_dir <root>/data/live (sleeve
# dirs TMF00_<sleeve_id>), state_dir <root>/data/portfolio_state. The
# state dir is a sibling of data/live, not under it.


def _production(tmp_path):
    live = tmp_path / "data" / "live"
    short = _session(live / "TMF00_short_core")
    paper = _session(live / "TMF00_paper_shadow", size=0, bot_name="paper_shadow")
    state = _state(tmp_path / "data" / "portfolio_state", [
        _sleeve("short_core", "real", -1),
        _sleeve("paper_shadow", "paper", 0),
    ], net=-1, avg=44000)
    return live, short, paper, state


def test_production_state_dir_beside_data_live_is_found(tmp_path, monkeypatch):
    live, short, paper, _state_path = _production(tmp_path)
    view = sleeve_view(str(short), session_side="SHORT", session_size=1)
    assert view is not None
    assert (view.mode, view.real_entry, view.position) == ("auto", 44000, -1)
    assert sleeve_view(str(paper)).mode == "paper"

    got = snapshot.fleet(NOW, str(live), pid_alive_fn=_alive)
    modes = {bot["id"]: bot["trading_mode"] for bot in got["bots"]}
    assert modes == {"TMF00_short_core": "auto", "TMF00_paper_shadow": "paper"}
    info = hl.bot_info(str(live), "TMF00", "short_core")
    assert info.trading_mode == "auto"
    monkeypatch.setattr(daily_review, "pid_alive", lambda pid: True)
    lines, _idle = daily_review._bot_one_liners(str(live))
    assert any(line.startswith("• TMF00_short_core:") and "| auto |" in line
               for line in lines)


def test_production_layout_still_needs_exactly_one_state_file(tmp_path):
    live, short, _paper, _state_path = _production(tmp_path)
    # A second matching file anywhere the reader looks: no guess.
    _state(tmp_path / "data" / "portfolio_state_copy",
           [_sleeve("short_core", "real", -1)], net=-1, avg=43000)
    assert sleeve_view(str(short)) is None
    assert _summary(short)["trading_mode"] == "paper"


def test_production_layout_does_not_look_higher(tmp_path):
    live = tmp_path / "data" / "live"
    short = _session(live / "TMF00_short_core")
    # <root>/portfolio_state/ is a child of the data dir's parent: not read.
    _state(tmp_path / "portfolio_state", [_sleeve("short_core", "real", -1)],
           net=-1, avg=44000)
    assert sleeve_view(str(short)) is None


def test_unchanged_book_is_not_reopened(tmp_path, monkeypatch):
    live, short, paper, state = _production(tmp_path)
    opens: list[str] = []
    real = sleeve_book._open_book

    def counting(path, share):
        opens.append(os.path.abspath(path))
        return real(path, share)

    monkeypatch.setattr(sleeve_book, "_open_book", counting)
    assert sleeve_view(str(short), session_side="SHORT", session_size=1).real_entry == 44000
    assert len(opens) == 1
    # Later polls of an unchanged file only stat it.
    assert sleeve_view(str(short), session_side="SHORT", session_size=1).real_entry == 44000
    assert sleeve_view(str(paper)).mode == "paper"
    snapshot.fleet(NOW, str(live), pid_alive_fn=_alive)
    hl.bot_info(str(live), "TMF00", "short_core")
    assert len(opens) == 1

    # The coordinator replaces the file: the next poll opens it once more.
    raw = json.loads(state.read_text(encoding="utf-8"))
    raw["avg_real_entry_price"] = 43000
    nxt = state.with_name("portfolio_state.json.tmp.1")
    nxt.write_text(json.dumps(raw), encoding="utf-8")
    os.replace(nxt, state)
    assert sleeve_view(str(short), session_side="SHORT", session_size=1).real_entry == 43000
    assert sleeve_view(str(short), session_side="SHORT", session_size=1).real_entry == 43000
    assert len(opens) == 2

    # Gone: no stale copy.
    state.unlink()
    assert sleeve_view(str(short)) is None


def test_a_failed_read_of_a_changed_book_is_not_cached(tmp_path, monkeypatch):
    _live, short, _paper, state = _production(tmp_path)
    assert sleeve_view(str(short), session_side="SHORT", session_size=1).real_entry == 44000
    raw = json.loads(state.read_text(encoding="utf-8"))
    raw["avg_real_entry_price"] = 43000
    nxt = state.with_name("portfolio_state.json.tmp.1")
    nxt.write_text(json.dumps(raw), encoding="utf-8")
    os.replace(nxt, state)

    real = sleeve_book._open_book
    calls = {"n": 0}

    def busy_once(path, share):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(32, "sharing violation", path)
        return real(path, share)

    monkeypatch.setattr(sleeve_book, "_open_book", busy_once)
    assert sleeve_view(str(short), session_side="SHORT", session_size=1) is None
    assert sleeve_view(str(short), session_side="SHORT", session_size=1).real_entry == 43000
    assert calls["n"] == 2
