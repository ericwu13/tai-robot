"""Tests for bug_reporter — debug zip creation and admin submission instructions."""

from __future__ import annotations

import json
import os
import zipfile
from datetime import datetime

import pytest

from src.live.bug_reporter import build_bug_report, BugReport


@pytest.fixture
def bot_dir(tmp_path):
    """Create a fake bot directory with sample files."""
    d = tmp_path / "TMF1_test_bot"
    d.mkdir()
    (d / "session.json").write_text('{"strategy": "test"}')
    (d / "decisions.csv").write_text("time,action\n12:00,ENTRY\n")
    (d / "bars_1m_20260325.csv").write_text("time,o,h,l,c,v\n")
    (d / "debug.log").write_text("line1\nline2\n")
    # Should be excluded
    (d / "bug_report_old.zip").write_bytes(b"old zip")
    (d / "notes.txt").write_text("not collected")
    return str(d)


class TestBuildBugReport:

    def test_collects_files(self, bot_dir, tmp_path):
        report = build_bug_report(
            bot_dir=bot_dir,
            strategy="SMA Cross",
            symbol="TMF00",
            mode="semi_auto",
            position=1,
            app_version="2.4.1",
            now=datetime(2026, 3, 25, 13, 30, 0),
        )
        assert report is not None
        assert report.files_added == 4  # .json, .csv, .csv, .log
        assert os.path.exists(report.zip_path)

        with zipfile.ZipFile(report.zip_path) as zf:
            names = zf.namelist()
            assert "session.json" in names
            assert "decisions.csv" in names
            assert "debug.log" in names
            # Excluded files
            assert "bug_report_old.zip" not in names
            assert "notes.txt" not in names

    def test_includes_strategy_code(self, bot_dir):
        report = build_bug_report(
            bot_dir=bot_dir,
            strategy="Test",
            symbol="TX00",
            mode="paper",
            position=0,
            strategy_code="class MyStrategy: pass",
            now=datetime(2026, 3, 25, 13, 30, 0),
        )
        assert report.files_added == 5  # 4 files + strategy_code.py
        with zipfile.ZipFile(report.zip_path) as zf:
            assert "strategy_code.py" in zf.namelist()
            assert zf.read("strategy_code.py") == b"class MyStrategy: pass"

    def test_no_files_returns_none(self, tmp_path):
        empty_dir = tmp_path / "empty_bot"
        empty_dir.mkdir()
        report = build_bug_report(
            bot_dir=str(empty_dir),
            strategy="Test",
            symbol="TX00",
            mode="paper",
            position=0,
            now=datetime(2026, 3, 25, 13, 30, 0),
        )
        assert report is None
        # Zip should be cleaned up
        assert not any(f.endswith(".zip") for f in os.listdir(str(empty_dir)))

    def test_no_bot_dir(self, tmp_path, monkeypatch):
        """No bot dir → zip goes to data/ folder."""
        monkeypatch.chdir(tmp_path)
        report = build_bug_report(
            bot_dir=None,
            strategy="Test",
            symbol="TX00",
            mode="paper",
            position=0,
            strategy_code="code = True",
            now=datetime(2026, 3, 25, 13, 30, 0),
        )
        assert report is not None
        assert "data" in report.zip_path
        assert report.files_added == 1  # only strategy_code.py

    def test_issue_url_format(self, bot_dir):
        report = build_bug_report(
            bot_dir=bot_dir,
            strategy="AI: TrendFollower",
            symbol="TMF00",
            mode="semi_auto",
            position=-1,
            app_version="2.4.1",
            now=datetime(2026, 3, 25, 13, 30, 0),
        )
        blob = " ".join([
            report.issue_url or "",
            getattr(report, "submit_instructions", "") or "",
            report.title or "",
        ])
        assert "ericwu13/tai-robot/issues/new" not in blob
        assert "github.com/ericwu13/tai-robot/issues" not in blob
        assert "TrendFollower" in report.title
        instructions = getattr(report, "submit_instructions", "") or report.issue_url
        lowered = instructions.lower()
        assert "administrator" in lowered or "maintainer" in lowered
        assert "zip" in lowered
        assert os.path.basename(report.zip_path) in instructions

    def test_url_not_too_long(self, bot_dir):
        """Instructions should stay compact (no log dump)."""
        report = build_bug_report(
            bot_dir=bot_dir,
            strategy="A" * 200,  # long strategy name
            symbol="TMF00",
            mode="semi_auto",
            position=0,
            app_version="2.4.1",
            now=datetime(2026, 3, 25, 13, 30, 0),
        )
        instructions = getattr(report, "submit_instructions", "") or report.issue_url
        assert len(instructions) < 8000
        assert "ericwu13/tai-robot/issues/new" not in (report.issue_url or "")

    def test_custom_repo(self, bot_dir):
        report = build_bug_report(
            bot_dir=bot_dir,
            strategy="Test",
            symbol="TX00",
            mode="paper",
            position=0,
            repo="myuser/myrepo",
            now=datetime(2026, 3, 25, 13, 30, 0),
        )
        blob = " ".join([
            report.issue_url or "",
            getattr(report, "submit_instructions", "") or "",
        ])
        assert "issues/new" not in blob
        assert "myuser/myrepo/issues" not in blob

    def test_zip_timestamp(self, bot_dir):
        now = datetime(2026, 3, 25, 14, 5, 30)
        report = build_bug_report(
            bot_dir=bot_dir,
            strategy="Test",
            symbol="TX00",
            mode="paper",
            position=0,
            now=now,
        )
        assert "20260325_140530" in os.path.basename(report.zip_path)

    def test_excludes_subdirectories(self, bot_dir):
        """Subdirectories in bot_dir should not cause errors."""
        os.makedirs(os.path.join(bot_dir, "subdir"))
        report = build_bug_report(
            bot_dir=bot_dir,
            strategy="Test",
            symbol="TX00",
            mode="paper",
            position=0,
            now=datetime(2026, 3, 25, 13, 30, 0),
        )
        assert report is not None
        assert report.files_added == 4  # same as before, subdir ignored


# Synthetic IDs/secrets for zip redaction tests. Last-4 groups are unique
# so a leftover fragment cannot hide in a timestamp or price.
_RAW_TW = "A123456789"
_RAW_F = "F1111111112222"
_RAW_L = "L3333344444"
_MASK_F = "F***2222"
_MASK_L = "L***4444"
_MASK_ACCT = "***6789"
_ENV_USER = "A123456789"
_ENV_TAI_PWD = "tai-env-password-xyz"
_ENV_CAPITAL_PWD = "capital-env-password-xyz"
_WEBHOOK = (
    "https://discord.com/api/webhooks/123456789012345678/"
    "synthetictokenvalue_notreal"
)
_SK_KEY = "sk-ant-api03-SYNTHETICKEYVALUE0001"
_STRATEGY = (
    "class Leak:\n"
    f"    user = '{_RAW_TW}'\n"
    f"    hook = '{_WEBHOOK}'\n"
    f"    key = '{_SK_KEY}'\n"
)
_FAIL_MSG = "[bug_reporter] redaction failed; content omitted"


def _secret_bot_dir(tmp_path):
    d = tmp_path / "TMF1_secret_bot"
    d.mkdir()
    (d / "session.json").write_text(
        '{"strategy": "test", "user": "%s", "acct": "%s", "hook": "%s"}'
        % (_RAW_TW, _RAW_F, _WEBHOOK),
        encoding="utf-8",
    )
    (d / "decisions.csv").write_text(
        "time,action,note\n"
        f"12:00,ENTRY,{_RAW_L} {_MASK_L} {_MASK_ACCT}\n",
        encoding="utf-8",
    )
    (d / "debug.log").write_text(
        f"login {_RAW_TW} last4 {_MASK_ACCT} acct {_RAW_F} {_MASK_F} "
        f"pwd {_ENV_TAI_PWD} cap {_ENV_CAPITAL_PWD} key {_SK_KEY}\n",
        encoding="utf-8",
    )
    (d / "notes.txt").write_text("not collected", encoding="utf-8")
    (d / "bug_report_old.zip").write_bytes(b"old zip")
    return d


def _zip_texts(zip_path):
    with zipfile.ZipFile(zip_path) as zf:
        return {name: zf.read(name).decode("utf-8") for name in zf.namelist()}


class TestBugReportRedaction:
    def test_zip_members_redact_ids_and_secrets(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TAI_USER_ID", _ENV_USER)
        monkeypatch.setenv("TAI_PASSWORD", _ENV_TAI_PWD)
        monkeypatch.setenv("CAPITAL_API_PASSWORD", _ENV_CAPITAL_PWD)
        bot_dir = _secret_bot_dir(tmp_path)
        report = build_bug_report(
            bot_dir=str(bot_dir),
            strategy="Test",
            symbol="TMF00",
            mode="paper",
            position=0,
            strategy_code=_STRATEGY,
            now=datetime(2026, 3, 25, 13, 30, 0),
        )
        assert report is not None
        members = _zip_texts(report.zip_path)
        combined = "\n".join(members.values())
        leaks = (
            _RAW_TW, _RAW_F, _RAW_L, _MASK_F, _MASK_L, _MASK_ACCT,
            "6789", "2222", "4444",
            _ENV_TAI_PWD, _ENV_CAPITAL_PWD, _WEBHOOK, _SK_KEY,
            "synthetictokenvalue_notreal",
        )
        for leak in leaks:
            assert leak not in combined, f"{leak!r} leaked in zip: {combined}"
        parsed = json.loads(members["session.json"])
        assert parsed["strategy"] == "test"
        assert "strategy_code.py" in members

    def test_source_files_byte_identical_after_build(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TAI_USER_ID", _ENV_USER)
        monkeypatch.setenv("TAI_PASSWORD", _ENV_TAI_PWD)
        monkeypatch.setenv("CAPITAL_API_PASSWORD", _ENV_CAPITAL_PWD)
        bot_dir = _secret_bot_dir(tmp_path)
        before = {
            name: (bot_dir / name).read_bytes()
            for name in os.listdir(bot_dir)
            if (bot_dir / name).is_file()
        }
        report = build_bug_report(
            bot_dir=str(bot_dir),
            strategy="Test",
            symbol="TMF00",
            mode="paper",
            position=0,
            now=datetime(2026, 3, 25, 13, 30, 0),
        )
        assert report is not None
        after_names = [
            name for name in os.listdir(bot_dir)
            if (bot_dir / name).is_file() and not name.startswith("bug_report_")
        ]
        for name, data in before.items():
            if name.startswith("bug_report_"):
                continue
            assert (bot_dir / name).read_bytes() == data
        assert set(after_names) == {
            name for name in before if not name.startswith("bug_report_")
        }

    def test_member_names_and_count_match_master_collection(self, bot_dir):
        report = build_bug_report(
            bot_dir=bot_dir,
            strategy="SMA Cross",
            symbol="TMF00",
            mode="semi_auto",
            position=1,
            strategy_code="class MyStrategy: pass",
            now=datetime(2026, 3, 25, 13, 30, 0),
        )
        assert report is not None
        assert report.files_added == 5
        with zipfile.ZipFile(report.zip_path) as zf:
            names = set(zf.namelist())
        assert names == {
            "session.json",
            "decisions.csv",
            "bars_1m_20260325.csv",
            "debug.log",
            "strategy_code.py",
        }

    def test_invalid_utf8_does_not_crash(self, tmp_path):
        d = tmp_path / "TMF1_bad_utf8"
        d.mkdir()
        (d / "debug.log").write_bytes(b"ok\xff\xfe line\n")
        report = build_bug_report(
            bot_dir=str(d),
            strategy="Test",
            symbol="TX00",
            mode="paper",
            position=0,
            now=datetime(2026, 3, 25, 13, 30, 0),
        )
        assert report is not None
        with zipfile.ZipFile(report.zip_path) as zf:
            text = zf.read("debug.log").decode("utf-8")
        assert "ok" in text
        assert "line" in text

    def test_redaction_failure_omits_raw_bytes(self, tmp_path, monkeypatch):
        d = tmp_path / "TMF1_fail_closed"
        d.mkdir()
        raw = f"SECRETLEAK {_RAW_TW} {_RAW_F}\n"
        (d / "debug.log").write_text(raw, encoding="utf-8")

        def _boom(text, extra_secrets=()):
            raise RuntimeError("synthetic redaction failure")

        monkeypatch.setattr(
            "src.live.bug_reporter.redact_report_text", _boom)
        report = build_bug_report(
            bot_dir=str(d),
            strategy="Test",
            symbol="TX00",
            mode="paper",
            position=0,
            strategy_code=f"password = '{_ENV_TAI_PWD}'",
            now=datetime(2026, 3, 25, 13, 30, 0),
        )
        assert report is not None
        assert report.files_added == 2
        members = _zip_texts(report.zip_path)
        assert members["debug.log"] == _FAIL_MSG
        assert members["strategy_code.py"] == _FAIL_MSG
        combined = "\n".join(members.values())
        assert "SECRETLEAK" not in combined
        assert _RAW_TW not in combined
        assert _RAW_F not in combined
        assert _ENV_TAI_PWD not in combined
        assert raw not in combined

    def test_cjk_adjacent_futures_id_redacted_in_zip(self, tmp_path):
        d = tmp_path / "TMF1_cjk_id"
        d.mkdir()
        (d / "debug.log").write_text(
            "999,系統發生錯誤F020000-7654321\n"
            "2315551234567,TF,N,N,F020000,7654321,BNIDD,TW,TMF2026\n",
            encoding="utf-8",
        )
        report = build_bug_report(
            bot_dir=str(d),
            strategy="Test",
            symbol="TX00",
            mode="paper",
            position=0,
            now=datetime(2026, 3, 25, 13, 30, 0),
        )
        assert report is not None
        members = _zip_texts(report.zip_path)
        text = members["debug.log"]
        assert "F020000" not in text
        assert "0000" not in text
        assert "7654321" not in text
        assert "4321" not in text
        assert "F***" in text
        assert "系統發生錯誤F***-***" in text
        assert ",TF,N,N,F***,***,BNIDD," in text
