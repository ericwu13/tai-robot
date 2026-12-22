"""Startup metadata: APP_VERSION, short git commit, TPE started_at.

Captured once. Git missing, failing, or slow must never raise, and the
commit is then the empty string.
"""
from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone

from version import APP_VERSION

TZ_TPE = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 22, 16, 0, 0, tzinfo=TZ_TPE)


class _Ok:
    returncode = 0
    stdout = "8d32332\n"
    stderr = ""


class _Fail:
    returncode = 128
    stdout = ""
    stderr = "fatal: not a git repository"


def _checkout(tmp_path):
    (tmp_path / ".git").mkdir()
    return str(tmp_path)


def test_capture_returns_version_and_short_commit_when_git_succeeds(monkeypatch, tmp_path):
    from src.runtime_info import capture_runtime_info

    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = list(cmd)
        seen["timeout"] = kwargs.get("timeout")
        seen["cwd"] = kwargs.get("cwd")
        return _Ok()

    monkeypatch.setattr(subprocess, "run", fake_run)
    root = _checkout(tmp_path)
    info = capture_runtime_info(now=NOW, frozen=False, repo_root=root)
    assert info.version == APP_VERSION
    assert info.commit == "8d32332"
    assert info.started_at == "2026-12-22T16:00:00+08:00"
    assert seen["cmd"][:3] == ["git", "rev-parse", "--short"]
    assert seen["timeout"] is not None and 0 < float(seen["timeout"]) <= 5
    parsed = datetime.fromisoformat(info.started_at)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timedelta(hours=8)


def test_capture_returns_empty_commit_when_git_is_missing(monkeypatch, tmp_path):
    from src.runtime_info import capture_runtime_info

    def missing(*_a, **_k):
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", missing)
    info = capture_runtime_info(now=NOW, frozen=False, repo_root=_checkout(tmp_path))
    assert info.version == APP_VERSION
    assert info.commit == ""
    assert info.started_at.endswith("+08:00")


def test_capture_returns_empty_commit_when_git_fails(monkeypatch, tmp_path):
    from src.runtime_info import capture_runtime_info

    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: _Fail())
    info = capture_runtime_info(now=NOW, frozen=False, repo_root=_checkout(tmp_path))
    assert info.version == APP_VERSION
    assert info.commit == ""


def test_capture_returns_empty_commit_when_git_times_out(monkeypatch, tmp_path):
    from src.runtime_info import capture_runtime_info

    def slow(*_a, **_k):
        raise subprocess.TimeoutExpired(cmd=["git", "rev-parse", "--short", "HEAD"],
                                        timeout=2)

    monkeypatch.setattr(subprocess, "run", slow)
    info = capture_runtime_info(now=NOW, frozen=False, repo_root=_checkout(tmp_path))
    assert info.version == APP_VERSION
    assert info.commit == ""


def test_capture_skips_git_when_frozen_or_no_git_dir(monkeypatch, tmp_path):
    from src.runtime_info import capture_runtime_info

    calls = []

    def boom(*_a, **_k):
        calls.append(1)
        raise AssertionError("git must not run")

    monkeypatch.setattr(subprocess, "run", boom)
    frozen = capture_runtime_info(now=NOW, frozen=True, repo_root=str(tmp_path))
    assert frozen.version == APP_VERSION and frozen.commit == ""
    bare = capture_runtime_info(now=NOW, frozen=False, repo_root=str(tmp_path))
    assert bare.version == APP_VERSION and bare.commit == ""
    assert calls == []


def test_process_runtime_info_captures_once(monkeypatch):
    import src.runtime_info as ri

    calls = []
    real = ri.capture_runtime_info

    def wrapped(**kwargs):
        calls.append(1)
        return real(now=NOW, frozen=True, repo_root="/no-such")

    monkeypatch.setattr(ri, "capture_runtime_info", wrapped)
    monkeypatch.setattr(ri, "_CAPTURED", None)
    first = ri.process_runtime_info()
    second = ri.process_runtime_info()
    assert first is second
    assert first.version == APP_VERSION
    assert first.commit == ""
    assert calls == [1]
