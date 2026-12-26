"""Two installs on one PC: an account keeps its folder, and one live portfolio trades it."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.run_portfolio import begin_portfolio, end_portfolio
from src.live.live_runner import LiveRunner
from src.portfolio.account_claim import (
    ACCOUNT_ID_FILENAME, AccountClaim, folder_refusal, keep_folder,
)
from tests.test_portfolio_live_fills import _coord

OURS, OTHER = "TEST0011111111", "TEST0012222222"      # made-up account numbers
windows_only = pytest.mark.skipif(os.name != "nt", reason="named mutex, like SKCOM, is Windows only")


def _stopped_coord(tmp_path, mode="auto"):
    """A portfolio that is not running, with its folders in place."""
    coord = _coord(tmp_path, None)
    coord.stop_all(keep_position=True)
    coord.execution_mode = mode
    return coord


def _stamp(coord) -> Path:
    return Path(coord.state_dir) / ACCOUNT_ID_FILENAME


def _locked(coord) -> bool:
    return os.path.exists(coord.sleeves["sleeve"]._lock_path)


def test_the_first_account_keeps_the_folder(tmp_path):
    assert folder_refusal(tmp_path, OURS) == ""                # a folder from before this check
    keep_folder(tmp_path, OURS)
    stamp = tmp_path / ACCOUNT_ID_FILENAME
    first = stamp.read_text(encoding="utf-8")
    keep_folder(tmp_path, OTHER)
    assert stamp.read_text(encoding="utf-8") == first
    assert folder_refusal(tmp_path, OURS) == ""
    refusal = folder_refusal(tmp_path, OTHER)
    assert "belongs to another account" in refusal and str(stamp) in refusal
    for number in (OURS, OTHER):
        assert number not in first + refusal


def test_an_unknown_account_or_an_unreadable_file_refuses_nothing(tmp_path):
    keep_folder(tmp_path, "")
    assert not (tmp_path / ACCOUNT_ID_FILENAME).exists()
    keep_folder(tmp_path / "missing", OURS)
    assert folder_refusal(tmp_path / "missing", OURS) == ""
    keep_folder(tmp_path, OURS)
    assert folder_refusal(tmp_path, "") == ""
    (tmp_path / ACCOUNT_ID_FILENAME).write_bytes(b"\xff\xfe\xff")
    assert folder_refusal(tmp_path, OTHER) == ""


@pytest.mark.parametrize("mode", ["paper", "auto"])
def test_another_account_does_not_start_in_this_folder(tmp_path, mode):
    coord, lifecycle = _stopped_coord(tmp_path, mode), {"started": False}
    assert begin_portfolio(coord, lifecycle, account=OURS) == ""
    end_portfolio(coord, lifecycle)
    session = Path(coord.sleeves["sleeve"]._session_path)
    before, lifecycle = session.read_bytes(), {"started": False}
    assert "belongs to another account" in begin_portfolio(coord, lifecycle, account=OTHER)
    end_portfolio(coord, lifecycle)
    assert lifecycle["started"] is False and not _locked(coord)
    assert session.read_bytes() == before
    assert begin_portfolio(coord, lifecycle, account=OURS) == ""      # still free for its own account
    end_portfolio(coord, lifecycle)


def test_a_refused_start_does_not_mark_the_folder(tmp_path, monkeypatch):
    """The other set's paths, while this set runs: its next start must not be refused."""
    coord = _stopped_coord(tmp_path)
    Path(coord.sleeves["sleeve"]._lock_path).write_text("616161", encoding="utf-8")
    monkeypatch.setattr(LiveRunner, "_pid_alive", staticmethod(lambda pid: int(pid) == 616161))
    assert "616161" in begin_portfolio(coord, {"started": False}, account=OTHER)
    assert not _stamp(coord).exists()
    claim = AccountClaim()
    assert claim.take(OTHER) == ""                                    # and frees the account
    claim.release()


@windows_only
def test_one_live_portfolio_per_account(tmp_path):
    first, second = _stopped_coord(tmp_path / "a"), _stopped_coord(tmp_path / "b")
    one, two = {"started": False}, {"started": False}
    assert begin_portfolio(first, one, account=OURS) == ""
    assert "already trades this account" in begin_portfolio(second, two, account=OURS)
    assert not _locked(second) and not _stamp(second).exists()
    end_portfolio(second, two)                                        # the refused one frees nothing
    assert "already trades this account" in AccountClaim().take(OURS)
    end_portfolio(first, one)
    assert begin_portfolio(second, two, account=OURS) == ""           # free after a normal stop
    end_portfolio(second, two)


@windows_only
def test_two_accounts_and_paper_runs_do_not_block_each_other(tmp_path):
    runs = [(_stopped_coord(tmp_path / "ours"), OURS), (_stopped_coord(tmp_path / "other"), OTHER),
            (_stopped_coord(tmp_path / "smoke", "paper"), OURS)]
    lives = [{"started": False} for _ in runs]
    assert [begin_portfolio(c, life, account=a) for (c, a), life in zip(runs, lives)] == ["", "", ""]
    for (coord, _account), life in zip(runs, lives):
        end_portfolio(coord, life)


@windows_only
def test_a_killed_process_frees_the_account():
    code = ("import sys, time\n"
            "from src.portfolio.account_claim import AccountClaim\n"
            "c = AccountClaim()\n"
            "print(repr(c.take(sys.argv[1])), flush=True)\n"
            "time.sleep(60)\n")
    other = subprocess.Popen([sys.executable, "-c", code, OURS], stdout=subprocess.PIPE, text=True,
                             cwd=Path(__file__).resolve().parents[1])
    claim = AccountClaim()
    try:
        assert other.stdout.readline().strip() == "''"
        assert "already trades this account" in claim.take(OURS)
    finally:
        # /T: a venv python.exe starts the real interpreter as a child.
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(other.pid)], capture_output=True)
        other.wait(timeout=20)
    assert claim.take(OURS) == ""
    claim.release()
