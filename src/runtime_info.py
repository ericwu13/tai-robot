"""Process startup metadata: app version, short git commit, TPE start time.

Captured once per process. Git is never consulted after that, and a
missing, slow, or failed ``git`` never raises: the commit is then ``""``.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from version import APP_VERSION

TZ_TPE = timezone(timedelta(hours=8))
GIT_TIMEOUT_S = 2.0
_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")


@dataclass(frozen=True)
class RuntimeInfo:
    version: str
    commit: str
    started_at: str


_CAPTURED: RuntimeInfo | None = None


def _started_at(now: datetime | None) -> str:
    moment = now if now is not None else datetime.now(TZ_TPE)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=TZ_TPE)
    else:
        moment = moment.astimezone(TZ_TPE)
    return moment.isoformat(timespec="seconds")


def _short_commit(*, repo_root: str, frozen: bool) -> str:
    if frozen:
        return ""
    git_marker = os.path.join(repo_root, ".git")
    if not os.path.exists(git_marker):
        return ""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, TimeoutError):
        return ""
    if result.returncode != 0:
        return ""
    commit = (result.stdout or "").strip()
    if not _COMMIT_RE.fullmatch(commit):
        return ""
    return commit.lower()


def capture_runtime_info(
    *,
    now: datetime | None = None,
    repo_root: str | None = None,
    frozen: bool | None = None,
) -> RuntimeInfo:
    """Read version + git commit + start stamp. Never raises."""
    try:
        from src.paths import project_root
        root = repo_root if repo_root is not None else project_root()
    except Exception:  # noqa: BLE001 — metadata must not break startup
        root = repo_root or os.getcwd()
    is_frozen = bool(getattr(sys, "frozen", False) if frozen is None else frozen)
    try:
        commit = _short_commit(repo_root=root, frozen=is_frozen)
    except Exception:  # noqa: BLE001
        commit = ""
    try:
        started = _started_at(now)
    except Exception:  # noqa: BLE001
        started = datetime.now(TZ_TPE).isoformat(timespec="seconds")
    return RuntimeInfo(version=str(APP_VERSION), commit=commit, started_at=started)


def process_runtime_info() -> RuntimeInfo:
    """The stamp captured on first call in this process."""
    global _CAPTURED
    if _CAPTURED is None:
        _CAPTURED = capture_runtime_info()
    return _CAPTURED
