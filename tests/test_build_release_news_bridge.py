"""package() stages the W1–W4 news-bridge closure as plain source.

The copy runs against a temp payload dir. No EXE is built and nothing
is published.
"""
from __future__ import annotations

import inspect
import os
import subprocess
import sys
from pathlib import Path

import pytest

import build_release

REPO = Path(build_release.__file__).resolve().parent
ENTRY_SCRIPTS = (
    "calendar_bridge.py",
    "crossmarket_monitor.py",
    "rss_scorer.py",
    "chips_monitor.py",
)
HELPERS = ("rss_feeds.py", "rss_news_log.py", "calendar_source.json")

# Imported from the staged tree only. Third-party packages stay on the
# interpreter; the repo checkout must not satisfy a missing file.
_CLOSURE_PROBE = r"""
import importlib.util
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

root = Path(sys.argv[1]).resolve()
repo = Path(sys.argv[2]).resolve()

def _outside(entry: str) -> bool:
    candidate = Path.cwd() if entry in ("", ".") else Path(entry)
    try:
        resolved = candidate.resolve()
    except OSError:
        return True
    return resolved != repo and repo not in resolved.parents

sys.path = [p for p in sys.path if _outside(p)]
sys.path.insert(0, str(root))
sys.path.insert(0, str(root / "scripts" / "news_bridge"))

import calendar_bridge
import chips_monitor
import crossmarket_monitor
import rss_feeds
import rss_news_log
import rss_scorer

for mod in (
    calendar_bridge, chips_monitor, crossmarket_monitor,
    rss_scorer, rss_feeds, rss_news_log,
):
    path = Path(mod.__file__).resolve()
    if root not in path.parents:
        raise SystemExit(f"imported {mod.__name__} from outside the staged tree: {path}")

if "feedparser" in sys.modules or "curl_cffi" in sys.modules:
    raise SystemExit("entry import should not pull feedparser or curl_cffi")

import src.news.calendar_fetchers as cal
import src.news.pipeline.config as pconf
from src.market_data.holidays import is_taifex_holiday, settlement_day
from src.news.pipeline import NewsSignalPipeline, load_pipeline_config
from src.regime.switch_logic import holiday_calendar_degraded, upcoming_night_session

for mod in (cal, pconf):
    path = Path(mod.__file__).resolve()
    if root not in path.parents:
        raise SystemExit(f"{mod.__name__} loaded from {path}")

cal_path = cal.DEFAULT_CALENDAR_CONFIG_PATH.resolve()
expect_cal = (root / "config" / "calendar_sources.yaml").resolve()
if cal_path != expect_cal:
    raise SystemExit(f"calendar config path {cal_path}")
cfg = cal.load_calendar_config()
if not cfg.tickers:
    raise SystemExit("calendar config did not load tickers from the staged yaml")

filt = pconf.DEFAULT_CONFIG_PATH.resolve()
expect_filt = (root / "config" / "news_filter.yaml").resolve()
if filt != expect_filt:
    raise SystemExit(f"filter config path {filt}")
loaded = load_pipeline_config()
if loaded is None or NewsSignalPipeline is None:
    raise SystemExit("pipeline config failed")

if not is_taifex_holiday(date(2026, 1, 1)):
    raise SystemExit("2026-01-01 should be a TAIFEX holiday")
settlement_day(2026, 3)
now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone(timedelta(hours=8)))
if holiday_calendar_degraded(now):
    raise SystemExit("holiday calendar degraded; staged holidays module failed")
upcoming_night_session(now)

# Same file-path load the bridges use. regime_vote is registered before
# exec because its dataclass looks the module up in sys.modules.
for name, attr, register in (
    ("regime_vote", "write_regime_vote", True),
    ("bridge_runs", "run_recorder", False),
):
    path = root / "src" / "news" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    if register:
        sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    if not hasattr(mod, attr):
        raise SystemExit(f"{name} missing {attr}")

print("closure-ok")
"""


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    env.pop("PYTHONSAFEPATH", None)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


@pytest.mark.parametrize("rel", [
    "scripts/news_bridge/__pycache__/calendar_bridge.cpython-313.pyc",
    "scripts/news_bridge/calendar_bridge.pyc",
    "scripts/news_bridge/data/events.json",
    "scripts/news_bridge/live/state.json",
    "scripts/news_bridge/n8n/W1_calendar_daily.json",
    "scripts/news_bridge/n8n",
    "scripts/news_bridge/settings.yaml",
    "config/taifex_closures.yaml",
])
def test_news_bridge_rel_skipped(rel):
    assert build_release.news_bridge_rel_skipped(rel)


@pytest.mark.parametrize("rel", [
    "scripts/news_bridge/calendar_bridge.py",
    "scripts/news_bridge/rss_feeds.py",
    "scripts/news_bridge/calendar_source.json",
    "src/news/calendar_fetchers.py",
    "src/news/pipeline/config.py",
    "config/news_filter.yaml",
])
def test_news_bridge_rel_kept(rel):
    assert not build_release.news_bridge_rel_skipped(rel)


def test_source_paths_cover_shipped_bridge():
    assert "scripts/news_bridge" in build_release.SOURCE_PATHS
    assert "config" in build_release.SOURCE_PATHS
    assert "src" in build_release.SOURCE_PATHS
    assert list(build_release.SOURCE_PATHS) == list(dict.fromkeys(build_release.SOURCE_PATHS))
    assert "stage_news_bridge(" in inspect.getsource(build_release.package)


def test_stage_refuses_untracked_support(tmp_path, monkeypatch):
    monkeypatch.setattr(
        build_release, "_tracked_news_bridge_files",
        lambda _root: ["scripts/news_bridge/calendar_bridge.py"],
    )
    with pytest.raises(RuntimeError, match="not tracked"):
        build_release.stage_news_bridge(str(tmp_path / "out"), str(tmp_path))


def test_stage_skips_cache_data_n8n_and_settings(tmp_path, monkeypatch):
    project = tmp_path / "proj"
    junk = {
        "scripts/news_bridge/calendar_bridge.py": "print('w1')\n",
        "scripts/news_bridge/__pycache__/calendar_bridge.cpython-313.pyc": "nope",
        "scripts/news_bridge/data/events.json": "{}\n",
        "scripts/news_bridge/live/state.json": "{}\n",
        "scripts/news_bridge/n8n/W1_calendar_daily.json": "{}\n",
        "scripts/news_bridge/settings.yaml": "credentials:\n",
    }
    for rel, text in junk.items():
        path = project.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for rel in build_release.BRIDGE_SUPPORT_PATHS:
        src = REPO.joinpath(*rel.split("/"))
        dst = project.joinpath(*rel.split("/"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
    tracked = list(junk) + list(build_release.BRIDGE_SUPPORT_PATHS)
    monkeypatch.setattr(
        build_release, "_tracked_news_bridge_files", lambda _root: tracked,
    )

    dest = tmp_path / "tai_backtest"
    copied = build_release.stage_news_bridge(str(dest), str(project))

    assert "scripts/news_bridge/calendar_bridge.py" in copied
    assert (dest / "scripts/news_bridge/calendar_bridge.py").is_file()
    assert not (dest / "scripts/news_bridge/__pycache__").exists()
    assert not (dest / "scripts/news_bridge/data").exists()
    assert not (dest / "scripts/news_bridge/live").exists()
    assert not (dest / "scripts/news_bridge/n8n").exists()
    assert not (dest / "scripts/news_bridge/settings.yaml").exists()
    for rel in build_release.BRIDGE_SUPPORT_PATHS:
        assert (dest / rel).is_file(), rel
    for dirpath, dirnames, filenames in os.walk(dest):
        assert "__pycache__" not in dirnames
        assert "data" not in dirnames
        assert "n8n" not in dirnames
        assert "settings.yaml" not in filenames
        assert not any(name.endswith(".pyc") for name in filenames)


def test_stage_real_tree_and_import_closure(tmp_path):
    dest = tmp_path / "tai_backtest"
    copied = build_release.stage_news_bridge(str(dest), str(REPO))
    copied_set = set(copied)

    listed = subprocess.check_output(
        ["git", "-C", str(REPO), "ls-files", "-z", "--", "scripts/news_bridge"],
        text=True,
    )
    tracked = [p for p in listed.split("\0") if p]
    assert tracked
    n8n = [p for p in tracked if "/n8n/" in p.replace("\\", "/")]
    assert n8n
    assert copied_set.isdisjoint(n8n)

    for rel in tracked:
        norm = rel.replace("\\", "/")
        parts = norm.split("/")
        banned = build_release.news_bridge_rel_skipped(norm) or "n8n" in parts
        if banned:
            assert norm not in copied_set
            assert not (dest / norm).exists()
        else:
            assert (dest / norm).is_file(), norm

    bridge = dest / "scripts" / "news_bridge"
    for name in ENTRY_SCRIPTS + HELPERS:
        assert (bridge / name).is_file(), name
    for rel in build_release.BRIDGE_SUPPORT_PATHS:
        assert rel in copied_set
        assert (dest / rel).is_file()
    # Minimum: modules the four scripts do not import stay out of the zip.
    assert not (dest / "src/news/fire_scoring.py").exists()
    assert not (dest / "src/news/vote_status.py").exists()
    assert not (dest / "src/regime/manager.py").exists()
    for rel in copied:
        parts = rel.split("/")
        assert "settings.yaml" not in parts
        assert not rel.endswith(".pyc")
        # The zip walk drops these directory names. Staged paths must not use them.
        assert not (set(parts) & build_release.EXCLUDE_DIRS)

    for dirpath, dirnames, filenames in os.walk(dest):
        assert "__pycache__" not in dirnames
        assert "data" not in dirnames
        assert "n8n" not in dirnames
        assert "settings.yaml" not in filenames

    outside = tmp_path / "outside"
    outside.mkdir()
    env = _clean_env()
    for name in ENTRY_SCRIPTS:
        proc = subprocess.run(
            [sys.executable, str(bridge / name), "--help"],
            cwd=outside,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        assert proc.returncode == 0, (name, proc.stderr)

    probe = subprocess.run(
        [sys.executable, "-c", _CLOSURE_PROBE, str(dest), str(REPO)],
        cwd=outside,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert probe.returncode == 0, probe.stderr
    assert "closure-ok" in probe.stdout
