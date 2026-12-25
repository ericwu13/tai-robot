"""Allowlist-only fixture extraction and sanitization for portfolio replay."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable

from src.utils import log_redact

# Documented keys for tests/fixtures/portfolio/** JSON / JSONL files.
FIXTURE_ALLOWLIST = frozenset({
    "t", "e", "o", "h", "l", "c", "v", "p", "q", "seq",
    "net", "oi", "sleeve", "side", "status", "w2",
})

_SEQ_ALIAS = re.compile(r"^S\d+$")
_ACCOUNT7 = re.compile(r"(?<!\d)\d{7}(?!\d)")
_WEBHOOK_HOST = re.compile(r"discord(?:app)?\.com/api/webhooks", re.IGNORECASE)
_SECRET_WORD = re.compile(r"password|token|secret", re.IGNORECASE)
_WIN_PATH = re.compile(r"[A-Za-z]:\\")
_HOSTNAME = re.compile(r"steven|traderbot|oreopie", re.IGNORECASE)

_REPORT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("webhook", log_redact._RE_REPORT_WEBHOOK),
    ("api_key", log_redact._RE_REPORT_KEY),
    ("bearer", log_redact._RE_REPORT_BOT_BEARER),
    ("kv_secret", log_redact._RE_REPORT_KV_SECRET),
    ("long_token", log_redact._RE_REPORT_LONG_TOKEN),
    ("masked_lf", log_redact._RE_REPORT_MASKED_LF),
    ("last4_mask", log_redact._RE_REPORT_LAST4_MASK),
    ("raw_lf", log_redact._RE_REPORT_RAW_LF),
    ("lf_account", log_redact._RE_REPORT_LF_ACCOUNT_SUFFIX),
    ("onnewdata_account", log_redact._RE_REPORT_ONNEWDATA_ACCOUNT),
    ("tw_id", log_redact._RE_REPORT_TW_ID),
    ("snowflake", log_redact._RE_REPORT_SNOWFLAKE),
)


def remap_seq(seq: Any, mapping: dict[str, str]) -> str:
    """Map a broker seq onto S1..Sn, keeping an existing S-alias stable."""
    raw = str(seq or "").strip()
    if not raw:
        return ""
    if raw in mapping:
        return mapping[raw]
    if _SEQ_ALIAS.fullmatch(raw):
        mapping[raw] = raw
        return raw
    alias = f"S{len(mapping) + 1}"
    mapping[raw] = alias
    return alias


def extract_event(raw: dict[str, Any], seq_map: dict[str, str] | None = None) -> dict[str, Any]:
    """Keep only allowlisted keys. Drop account, bot_id, seq_no, reason, paths."""
    mapping = seq_map if seq_map is not None else {}
    out: dict[str, Any] = {}
    for key in FIXTURE_ALLOWLIST:
        if key not in raw:
            continue
        value = raw[key]
        out[key] = remap_seq(value, mapping) if key == "seq" else value
    if "seq" not in out and raw.get("seq_no"):
        out["seq"] = remap_seq(raw.get("seq_no"), mapping)
    return out


def extract_events(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    mapping: dict[str, str] = {}
    return [extract_event(row, mapping) for row in rows]


def _json_objects(path: Path) -> list[Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".jsonl":
        rows = []
        for line in text.splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows
    if path.suffix == ".json":
        return [json.loads(text)]
    return []


def _walk_keys(obj: Any) -> Iterable[str]:
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield str(key)
            yield from _walk_keys(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk_keys(item)


def _string_fields(obj: Any) -> Iterable[str]:
    if isinstance(obj, dict):
        for value in obj.values():
            yield from _string_fields(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _string_fields(item)
    elif isinstance(obj, str):
        yield obj


def scan_text(text: str, *, source: str) -> list[str]:
    """Return sanitization findings in one fixture file's raw text."""
    findings: list[str] = []
    for name, pattern in _REPORT_PATTERNS:
        if pattern.search(text):
            findings.append(f"{source}: redaction pattern {name}")
    if _WEBHOOK_HOST.search(text):
        findings.append(f"{source}: discord webhook URL")
    if _SECRET_WORD.search(text):
        findings.append(f"{source}: password/token/secret")
    if _WIN_PATH.search(text):
        findings.append(f"{source}: Windows drive path")
    if _HOSTNAME.search(text):
        findings.append(f"{source}: hostname")
    return findings


def scan_json_obj(obj: Any, *, source: str) -> list[str]:
    findings: list[str] = []
    extra = sorted({key for key in _walk_keys(obj) if key not in FIXTURE_ALLOWLIST})
    if extra:
        findings.append(f"{source}: keys outside allowlist: {extra}")
    for field in _string_fields(obj):
        if _ACCOUNT7.search(field):
            findings.append(f"{source}: 7-digit account-like run in string field")
            break
    return findings


def scan_fixture_tree(root: Path) -> list[str]:
    """Scan committed portfolio fixtures. Empty list means the tree is clean."""
    findings: list[str] = []
    if not root.is_dir():
        return [f"{root}: missing fixture directory"]
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.as_posix()
        text = path.read_text(encoding="utf-8")
        findings.extend(scan_text(text, source=rel))
        if path.suffix in {".json", ".jsonl"}:
            try:
                objects = _json_objects(path)
            except json.JSONDecodeError as exc:
                findings.append(f"{rel}: invalid JSON ({exc})")
                continue
            for obj in objects:
                findings.extend(scan_json_obj(obj, source=rel))
        elif _ACCOUNT7.search(text):
            findings.append(f"{rel}: 7-digit account-like run")
    return findings
