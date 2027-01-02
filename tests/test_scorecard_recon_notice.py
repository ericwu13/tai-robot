"""Discord notice when daily scorecard reconciliation mismatches (#605).

Fixtures go through the real ``generate_due`` path. The notice is alert
only: scorecard JSON and fills stay byte-identical to a run that skips
the notice.
"""

from __future__ import annotations

import ast
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

try:
    import time_machine
except ImportError:  # CI installs no time_machine; freeze inline instead.
    time_machine = None

from src.scorecard.generate import (
    closed_days_to_generate,
    generate_due,
    resolve_runtime_paths,
    scorecard_paths,
)
from src.scorecard.recon_notice import posted_marker
from tests.test_scorecard_reconcile import (
    DAY,
    _generate,
    _install,
    _one_round_trip,
    _rights_payload,
    _tpe,
)

TZ = timezone(timedelta(hours=8))
REPO = Path(__file__).resolve().parents[1]

# Wall clocks named in the issue. 13:44 is before the 13:45 close, so
# that day's scorecard is not due yet. The others can write DAY.
CLOCKS = (
    datetime(2026, 12, 21, 14, 59, tzinfo=TZ),
    datetime(2026, 12, 21, 15, 1, tzinfo=TZ),
    datetime(2026, 12, 22, 6, 30, tzinfo=TZ),
    datetime(2026, 12, 22, 4, 59, tzinfo=TZ),
    datetime(2026, 12, 21, 13, 44, tzinfo=TZ),
)


def _settings(tmp_path: Path) -> Path:
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({
        "notifications": {
            "discord_bot_token": "tok",
            "discord_channel_id": "main",
            "discord_daily_report_channel_id": "daily-report",
        },
    }), encoding="utf-8")
    return path


def _mismatch_install(tmp_path: Path):
    fx = _one_round_trip()
    rights = _rights_payload(
        fx["gross"], fx["fee"], fx["tax"] + 21,
        read_at=f"{DAY}T13:50:00+08:00")
    inst = _install(
        tmp_path, sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=fx["fills"], rights=rights)
    _settings(tmp_path)
    return inst, fx


def _match_install(tmp_path: Path):
    fx = _one_round_trip()
    inst = _install(
        tmp_path, sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=fx["fills"], rights=fx["rights"])
    _settings(tmp_path)
    return inst, fx


def _capture(monkeypatch, sent):
    def fake_deliver(self, content, target):
        sent.append((content, target))
        return True

    monkeypatch.setattr(
        "src.live.discord_notify.DiscordNotifier._deliver", fake_deliver)


def _day_notices(sent, day=DAY):
    return [row for row in sent if day in row[0] and "mismatch" in row[0]]


def _run_clock(when, fn):
    if when is None:
        return fn(None)
    if time_machine is not None:
        with time_machine.travel(when, tick=False):
            return fn(when)
    # Inline freeze: pin datetime.now on the scorecard modules this path uses.
    import datetime as dt

    class _Frozen(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            stamp = when
            if tz is None:
                return stamp.replace(tzinfo=None)
            if stamp.tzinfo is None:
                return stamp.replace(tzinfo=tz)
            return stamp.astimezone(tz)

    import src.scorecard.build as build
    import src.scorecard.events as events
    import src.scorecard.generate as generate
    import src.scorecard.reconcile as reconcile

    saved = (
        build.datetime, events.datetime, generate.datetime, reconcile.datetime,
    )
    build.datetime = events.datetime = generate.datetime = reconcile.datetime = _Frozen
    try:
        return fn(when)
    finally:
        (build.datetime, events.datetime, generate.datetime,
         reconcile.datetime) = saved


@pytest.mark.parametrize("wall", CLOCKS, ids=lambda t: t.strftime("%H:%M"))
def test_mismatch_day_posts_once_across_reruns_restart_and_cli(
        tmp_path, monkeypatch, wall):
    inst, fx = _mismatch_install(tmp_path)
    sent = []
    _capture(monkeypatch, sent)
    due = DAY in closed_days_to_generate(wall)

    def body(_frozen):
        logs = []
        written = generate_due(inst["runtime"], now=wall, log=logs.append)
        json_path, fills_path = scorecard_paths(inst["runtime"]["log_dir"], DAY)
        if not due:
            assert DAY not in written
            assert _day_notices(sent) == []
            return
        assert DAY in written
        doc = json.loads(Path(json_path).read_text(encoding="utf-8"))
        recon = doc["reconciliation"]
        assert recon["status"] == "mismatch", recon
        notices = _day_notices(sent)
        assert len(notices) == 1
        text, target = notices[0]
        assert target == "daily-report"
        assert DAY in text
        assert f"{DAY}.json" in text
        fees = recon["checked"]["fees_tax"]
        assert str(fees["rights"]) in text
        assert str(fees["scorecard"]) in text
        assert Path(posted_marker(inst["runtime"]["log_dir"], DAY)).is_file()

        generate_due(inst["runtime"], now=wall, log=logs.append)
        assert len(_day_notices(sent)) == 1

        restarted = resolve_runtime_paths(str(inst["config"]))
        generate_due(restarted, now=wall, log=logs.append)
        assert len(_day_notices(sent)) == 1

        import run_bot_cli
        code = run_bot_cli.main([
            "scorecard", "--config", str(inst["config"]), "--day", DAY,
        ])
        assert code == 0
        generate_due(restarted, now=wall, log=logs.append)
        assert len(_day_notices(sent)) == 1
        # CLI overwrite rebuilds the file; the notice still stays at one.
        assert Path(json_path).is_file() and Path(fills_path).is_file()
        assert fx["seq_in"]

    _run_clock(wall, body)


def test_mismatch_day_posts_once_unfrozen(tmp_path, monkeypatch):
    inst, _fx = _mismatch_install(tmp_path)
    sent = []
    _capture(monkeypatch, sent)
    now = _tpe(f"{DAY} 14:00")
    generate_due(inst["runtime"], now=now)
    assert len(_day_notices(sent)) == 1
    generate_due(inst["runtime"], now=now)
    restarted = resolve_runtime_paths(str(inst["config"]))
    generate_due(restarted, now=now)
    import run_bot_cli
    assert run_bot_cli.main([
        "scorecard", "--config", str(inst["config"]), "--day", DAY,
    ]) == 0
    generate_due(restarted, now=now)
    assert len(_day_notices(sent)) == 1


def test_matching_day_and_missing_reconcile_send_no_notice(tmp_path, monkeypatch):
    sent = []
    _capture(monkeypatch, sent)
    match, _fx = _match_install(tmp_path / "match")
    written, doc = _generate(match)
    assert DAY in written
    assert doc["reconciliation"]["status"] == "ok", doc["reconciliation"]
    assert sent == []
    assert not Path(posted_marker(match["runtime"]["log_dir"], DAY)).is_file()

    missing = _install(
        tmp_path / "missing",
        sleeves=_one_round_trip()["sleeves"],
        trades=_one_round_trip()["trades"],
        orders=_one_round_trip()["orders"],
        fills=_one_round_trip()["fills"],
        rights=_one_round_trip()["rights"],
        skip_events=True,
    )
    _settings(tmp_path / "missing")
    written = generate_due(missing["runtime"], now=_tpe(f"{DAY} 14:00"))
    json_path, _fills = scorecard_paths(missing["runtime"]["log_dir"], DAY)
    if DAY in written:
        doc = json.loads(Path(json_path).read_text(encoding="utf-8"))
        assert doc["reconciliation"]["status"] != "mismatch"
    assert _day_notices(sent) == []
    assert not Path(posted_marker(missing["runtime"]["log_dir"], DAY)).is_file()


def test_discord_failure_is_logged_and_scorecard_stays(tmp_path, monkeypatch):
    inst, _fx = _mismatch_install(tmp_path)
    def boom(*_a, **_k):
        raise RuntimeError("discord down")

    monkeypatch.setattr(
        "src.live.discord_notify.DiscordNotifier._deliver", boom)
    logs = []
    written = generate_due(inst["runtime"], now=_tpe(f"{DAY} 14:00"), log=logs.append)
    assert DAY in written
    json_path, fills_path = scorecard_paths(inst["runtime"]["log_dir"], DAY)
    assert Path(json_path).is_file() and Path(fills_path).is_file()
    doc = json.loads(Path(json_path).read_text(encoding="utf-8"))
    assert doc["reconciliation"]["status"] == "mismatch"
    assert any("recon mismatch notice failed" in line for line in logs)
    assert not Path(posted_marker(inst["runtime"]["log_dir"], DAY)).is_file()

    fail_dir = tmp_path / "false"
    fail_inst, _fx = _mismatch_install(fail_dir)
    monkeypatch.setattr(
        "src.live.discord_notify.DiscordNotifier._deliver",
        lambda *a, **k: False)
    logs = []
    written = generate_due(
        fail_inst["runtime"], now=_tpe(f"{DAY} 14:00"), log=logs.append)
    assert DAY in written
    fail_json, _fills = scorecard_paths(fail_inst["runtime"]["log_dir"], DAY)
    assert Path(fail_json).is_file()
    assert any("recon mismatch notice failed" in line for line in logs)
    assert not Path(posted_marker(fail_inst["runtime"]["log_dir"], DAY)).is_file()


def test_non_writing_tick_does_not_read_marker_or_notify(tmp_path, monkeypatch):
    inst, _fx = _mismatch_install(tmp_path)
    sent = []
    _capture(monkeypatch, sent)
    now = _tpe(f"{DAY} 14:00")
    generate_due(inst["runtime"], now=now)
    assert len(_day_notices(sent)) == 1

    def boom(*_a, **_k):
        raise AssertionError("notice path called on a non-writing tick")

    monkeypatch.setattr("src.scorecard.recon_notice.posted_marker", boom)
    monkeypatch.setattr("src.scorecard.recon_notice.post_notice", boom)
    monkeypatch.setattr("src.scorecard.recon_notice.maybe_post_mismatch", boom)
    monkeypatch.setattr("src.scorecard.recon_notice.fileio.open_shared_text", boom)
    monkeypatch.setattr("src.live.discord_notify.DiscordNotifier._deliver", boom)
    written = generate_due(inst["runtime"], now=now)
    assert written == []
    assert len(_day_notices(sent)) == 1


def test_scorecard_bytes_match_notice_disabled_run(tmp_path, monkeypatch):
    now = _tpe(f"{DAY} 14:00")
    enabled, _fx = _mismatch_install(tmp_path / "on")
    sent = []
    _capture(monkeypatch, sent)
    generate_due(enabled["runtime"], now=now)
    on_json, on_fills = scorecard_paths(enabled["runtime"]["log_dir"], DAY)
    enabled_json = Path(on_json).read_bytes()
    enabled_fills = Path(on_fills).read_bytes()
    assert len(_day_notices(sent)) == 1

    disabled, _fx = _mismatch_install(tmp_path / "off")
    monkeypatch.setattr(
        "src.scorecard.recon_notice.maybe_post_mismatch",
        lambda *a, **k: None)
    generate_due(disabled["runtime"], now=now)
    off_json, off_fills = scorecard_paths(disabled["runtime"]["log_dir"], DAY)
    assert Path(off_json).read_bytes() == enabled_json
    assert Path(off_fills).read_bytes() == enabled_fills


def test_unknown_delivery_writes_marker_like_monthly(tmp_path, monkeypatch):
    inst, _fx = _mismatch_install(tmp_path)

    def slow(*_a, **_k):
        import time
        time.sleep(11)
        return True

    monkeypatch.setattr("src.live.discord_notify.DiscordNotifier._deliver", slow)
    logs = []
    generate_due(inst["runtime"], now=_tpe(f"{DAY} 14:00"), log=logs.append)
    assert Path(posted_marker(inst["runtime"]["log_dir"], DAY)).is_file()
    assert any("unconfirmed" in line for line in logs)
    generate_due(inst["runtime"], now=_tpe(f"{DAY} 14:00"), log=logs.append)
    assert Path(posted_marker(inst["runtime"]["log_dir"], DAY)).is_file()


def test_notice_module_reads_no_wall_clock():
    source = (REPO / "src" / "scorecard" / "recon_notice.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    banned = {"datetime.now", "date.today", "time.time"}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            name = f"{node.value.id}.{node.attr}"
            if name in banned:
                found.append(name)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name):
                name = f"{node.func.value.id}.{node.func.attr}"
                if name in banned:
                    found.append(name)
    assert found == []
    assert "datetime.now" not in source
    assert "time.time" not in source
    assert "date.today" not in source
