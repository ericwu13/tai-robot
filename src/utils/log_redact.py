"""Redact sensitive identifiers from log output.

Capital API log payloads embed the futures account ID (``F`` prefix) and
client/order ID (``L`` prefix) in multiple fields. Naively logging the
raw payloads leaks these to the debug log, which users sometimes share
when reporting issues.

This module provides:

- :func:`redact_acct` — fixed redaction for a known-single ID string
  (returns ``***<last-4>`` keeping the last 4 digits).
- :func:`scrub_ids` — regex-based scrubber that masks any L-prefix or
  F-prefix long numeric token anywhere in a string. Used on raw
  broker payload blobs.
- :func:`redact_open_interest` — structured redaction of the
  ``TF,<acct>,<product>,...`` OpenInterest payload.
- :func:`redact_future_rights` — structured redaction of the
  ``,...,<client>,<acct>`` FutureRights payload (account at the end).
- :func:`redact_report_text` — bug-report zip redaction that keeps no
  trailing ID digits and also masks TW-shaped user IDs, webhooks,
  API keys, tokens, and Discord snowflakes.

All functions return a new string; inputs are never mutated.
"""

from __future__ import annotations

import re
from collections.abc import Iterable


# L-prefix = client/order ID
# F-prefix = futures account ID
# Require >= 5 trailing digits to avoid matching words like "LIVE" or
# tickers. Anchored to word boundaries so substrings inside other tokens
# are left alone.
_ID_LEAK_RE = re.compile(r"\b([LF])\d{5,}\b")


def redact_acct(s: str | None) -> str:
    """Redact a known identifier string, keeping only the last 4 digits.

    Examples (using synthetic placeholders — do NOT paste real IDs
    into source code, including docstrings)::

        "F1111111112222" -> "***2222"
        "A12345"         -> "***2345"
        "abc"            -> "***" (too short to keep any)
        ""               -> ""
    """
    if not s:
        return ""
    s = str(s)
    if len(s) <= 4:
        return "***"
    return f"***{s[-4:]}"


def scrub_ids(text: str | None) -> str:
    """Mask any L- or F-prefix long numeric IDs anywhere in ``text``.

    Keeps the prefix + last 4 digits for correlation (e.g.
    ``L11112222`` -> ``L***2222``).  Tokens with fewer than 5 digits
    after the prefix are not matched (avoids masking short words).
    """
    if not text or not isinstance(text, str):
        return str(text) if text is not None else ""

    def _mask(m: re.Match[str]) -> str:
        token = m.group(0)
        # token is "L" or "F" + >=5 digits, so always length >= 6
        return f"{token[0]}***{token[-4:]}"

    return _ID_LEAK_RE.sub(_mask, text)


def redact_open_interest(data: str | None) -> str:
    """Redact IDs in raw OnOpenInterest callback data.

    Payload shape: ``TF,<acct>,<product>,<side>,<qty>,...,<client_id>``.
    The account ID sits at field index 1; the client ID can appear in a
    later field. Uses structured redaction for the account (reliable)
    and the regex scrubber for anywhere else.
    """
    if not data or not isinstance(data, str):
        return str(data) if data is not None else ""
    parts = data.split(",")
    if len(parts) >= 2 and parts[0] in ("TF", "TS"):
        parts[1] = redact_acct(parts[1])
        data = ",".join(parts)
    return scrub_ids(data)


def redact_future_rights(data: str | None) -> str:
    """Redact IDs in raw OnFutureRights callback data.

    Payload is ``,``-delimited with the client ID and futures account
    as the last two fields. Uses ``scrub_ids`` so field positions do
    not matter — both IDs get masked wherever they are.
    """
    if not data or not isinstance(data, str):
        return str(data) if data is not None else ""
    return scrub_ids(data)


# Bug-report copies of webhook / key / token / TW-ID / snowflake patterns.
# Copied from scripts/ on purpose: src/ cannot import scripts/ in the EXE
# bundle. These keep no trailing digits and stop before JSON/CSV delimiters.
_RE_REPORT_WEBHOOK = re.compile(
    r"https://(?:\w+\.)?(?:discord|discordapp)\.com/api/(?:v\d+/)?webhooks/[^\s\"',;})\]]+",
    re.IGNORECASE,
)
_RE_REPORT_KEY = re.compile(r"\b(?:sk-ant-|AIza)[^\s\"',;})\]]+")
_RE_REPORT_BOT_BEARER = re.compile(r"\b(Bot|Bearer)\s+[A-Za-z0-9._\-]{20,}")
_RE_REPORT_KV_SECRET = re.compile(
    r"(?i)\b(password|passwd|pwd|api[_-]?key|secret|token|bot_token)"
    r"([\"']?\s*[:=]\s*[\"']?)([^\s\"',;}&]+)"
)
_RE_REPORT_LONG_TOKEN = re.compile(r"[A-Za-z0-9._\-]{50,}")
# ASCII alnum lookaround, not \b: CJK letters are \w in Python re, so \b
# never matches between a Chinese character and F/L (e.g. 錯誤F123456789).
_RE_REPORT_MASKED_LF = re.compile(r"(?<![A-Za-z0-9])([LF])\*{3}\d{4}(?!\d)")
_RE_REPORT_LAST4_MASK = re.compile(r"\*{3,}\d{4}(?!\d)")
_RE_REPORT_RAW_LF = re.compile(r"(?<![A-Za-z0-9])([LF])\d{5,}(?!\d)")
# After L/F ids are normalized to L***/F***, strip the bare account that
# still sits in two log shapes mask_new_data_row does not cover.
_RE_REPORT_LF_ACCOUNT_SUFFIX = re.compile(
    r"(?<![A-Za-z0-9])([LF])\*{3}-\d{5,}(?!\d)")
_RE_REPORT_ONNEWDATA_ACCOUNT = re.compile(
    r"(,(?:TF|TS|OF|OS),[^,\n]*,[^,\n]*,(?:[LF]?\*{3}),)\d{5,}(?=,)")
_RE_REPORT_TW_ID = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][1289]\d{8}(?!\d)")
_RE_REPORT_SNOWFLAKE = re.compile(r"(?<!\d)\d{17,20}(?!\d)")


def redact_report_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Redact identifiers and secrets for a bug-report zip member.

    Unlike :func:`redact_acct` / :func:`scrub_ids`, replacements keep no
    trailing digits. Substitutions contain no quotes, commas, or newlines
    so JSON and CSV stay parseable. ``extra_secrets`` are exact strings
    (length >= 4) replaced longest-first.
    """
    out = text
    secrets = [s for s in extra_secrets if s and len(s) >= 4]
    secrets.sort(key=len, reverse=True)
    for secret in secrets:
        out = out.replace(secret, "***")
    out = _RE_REPORT_WEBHOOK.sub("<webhook>", out)
    out = _RE_REPORT_KEY.sub("<key>", out)
    out = _RE_REPORT_BOT_BEARER.sub(r"\1 <token>", out)
    out = _RE_REPORT_KV_SECRET.sub(r"\1\2***", out)
    out = _RE_REPORT_LONG_TOKEN.sub("<token>", out)
    out = _RE_REPORT_MASKED_LF.sub(r"\1***", out)
    out = _RE_REPORT_LAST4_MASK.sub("***", out)
    out = _RE_REPORT_RAW_LF.sub(r"\1***", out)
    out = _RE_REPORT_LF_ACCOUNT_SUFFIX.sub(r"\1***-***", out)
    out = _RE_REPORT_ONNEWDATA_ACCOUNT.sub(r"\1***", out)
    out = _RE_REPORT_TW_ID.sub("<id>", out)
    out = _RE_REPORT_SNOWFLAKE.sub("<id>", out)
    return out
