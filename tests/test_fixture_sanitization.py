"""CI guard: committed portfolio fixtures stay on the allowlist and leak nothing."""

from __future__ import annotations

import json
from pathlib import Path

from tests.helpers.fixture_sanitize import (
    FIXTURE_ALLOWLIST,
    extract_event,
    extract_events,
    scan_fixture_tree,
)
from tests.helpers.portfolio_replay import FIXTURE_ROOT


def test_committed_portfolio_fixtures_are_sanitized():
    findings = scan_fixture_tree(FIXTURE_ROOT)
    assert findings == [], findings


def test_extractor_strips_forbidden_fields_and_remaps_seq():
    raw = {
        "t": "2026-12-18T17:00",
        "e": "fill",
        "seq_no": "2315600000099",
        "p": 41005,
        "q": 1,
        "account": "F000000001",
        "bot_id": "TMF00_sleeve",
        "reason": "bar: sleeve moved",
        "hostname": "example-host",
        "path": "X:\\unused\\state",
        "version": "v0",
        "commit": "deadbeef",
    }
    cleaned = extract_event(raw)
    assert set(cleaned) <= FIXTURE_ALLOWLIST
    assert cleaned["seq"] == "S1"
    assert "account" not in cleaned
    assert "bot_id" not in cleaned
    assert "seq_no" not in cleaned
    assert "reason" not in cleaned
    second = extract_events([
        {"e": "fill", "seq": "2315600000099", "p": 41005},
        {"e": "fill", "seq": "2315600000100", "p": 40940},
        {"e": "late_fill", "seq_no": "2315600000099", "p": 41012},
    ])
    assert [row["seq"] for row in second] == ["S1", "S2", "S1"]


def _write_case(root: Path, name: str, payload: str, filename: str = "events.jsonl") -> Path:
    case = root / name
    case.mkdir(parents=True)
    (case / filename).write_text(payload, encoding="utf-8")
    return root


def test_guard_rejects_injected_leaks(tmp_path):
    samples = {
        "broker_id": '{"t":"2026-12-18T17:00","e":"fill","seq":"F000000001"}\n',
        "account7": '{"t":"2026-12-18T17:00","e":"fill","status":"acct 1234567"}\n',
        "webhook": '{"t":"2026-12-18T17:00","e":"bar","status":"https://discord.com/api/webhooks/1/abc"}\n',
        "password": '{"t":"2026-12-18T17:00","e":"bar","status":"password=hidden"}\n',
        "token": '{"t":"2026-12-18T17:00","e":"bar","status":"token=hidden"}\n',
        "secret": '{"t":"2026-12-18T17:00","e":"bar","status":"secret=hidden"}\n',
        "win_path": '{"t":"2026-12-18T17:00","e":"bar","status":"C:\\\\tmp\\\\state"}\n',
        "hostname": '{"t":"2026-12-18T17:00","e":"bar","status":"host STEVEN"}\n',
        "unknown_key": '{"t":"2026-12-18T17:00","e":"bar","account":""}\n',
    }
    for name, payload in samples.items():
        root = tmp_path / name
        _write_case(root, "case", payload)
        findings = scan_fixture_tree(root)
        assert findings, f"guard missed {name}: {payload}"


def test_allowlist_is_the_documented_set():
    assert FIXTURE_ALLOWLIST == {
        "t", "e", "o", "h", "l", "c", "v", "p", "q", "seq",
        "net", "oi", "sleeve", "side", "status", "w2",
    }
    row = json.loads('{"t":"2026-12-18T17:00","e":"bar","o":1,"h":1,"l":1,"c":1,"v":1}')
    assert set(row) <= FIXTURE_ALLOWLIST
