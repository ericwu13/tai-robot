"""Tests for src.utils.log_redact — mask account/client IDs in logs.

All account/client IDs used in these tests are synthetic placeholders
(all-9 / repeating patterns). Never paste real broker-issued IDs into
source code.
"""

from __future__ import annotations

import csv
import io
import json

import pytest

from src.utils.log_redact import (
    redact_acct,
    scrub_ids,
    redact_open_interest,
    redact_future_rights,
    redact_report_text,
)


# Synthetic fixtures. Keep last-4-digits predictable so assertions are clear.
FAKE_ACCT = "F1111111112222"   # ends in 2222
FAKE_CLIENT = "L3333344444"    # ends in 4444


class TestRedactAcct:
    def test_long_id_keeps_last_4(self):
        assert redact_acct(FAKE_ACCT) == "***2222"

    def test_short_id_fully_masked(self):
        assert redact_acct("abc") == "***"

    def test_exactly_5_chars_keeps_4(self):
        assert redact_acct("12345") == "***2345"

    def test_empty_returns_empty(self):
        assert redact_acct("") == ""

    def test_none_returns_empty(self):
        assert redact_acct(None) == ""


class TestScrubIds:
    def test_masks_f_prefix(self):
        assert scrub_ids(f"acct={FAKE_ACCT} open") == "acct=F***2222 open"

    def test_masks_l_prefix(self):
        assert scrub_ids(f"client={FAKE_CLIENT} sent") == "client=L***4444 sent"

    def test_masks_multiple_ids_in_same_string(self):
        text = f"client={FAKE_CLIENT}, acct={FAKE_ACCT}"
        out = scrub_ids(text)
        assert FAKE_CLIENT not in out
        assert FAKE_ACCT not in out
        assert "L***4444" in out
        assert "F***2222" in out

    def test_does_not_mask_short_numeric_tokens(self):
        """5 digits minimum — words like LIVE, F4, L12 should not match."""
        assert scrub_ids("LIVE mode F4 L12") == "LIVE mode F4 L12"

    def test_does_not_mask_plain_words(self):
        assert scrub_ids("LONG position at 37200") == "LONG position at 37200"

    def test_preserves_prefix_letter(self):
        """Prefix L vs F must be kept so user can distinguish types."""
        assert scrub_ids("L12345678").startswith("L***")
        assert scrub_ids("F12345678").startswith("F***")

    def test_empty_returns_empty(self):
        assert scrub_ids("") == ""

    def test_none_returns_empty(self):
        assert scrub_ids(None) == ""


class TestRedactOpenInterest:
    def test_masks_account_field(self):
        raw = f"TF,{FAKE_ACCT},TM04,B,1,0,37220.00,,,{FAKE_CLIENT}"
        out = redact_open_interest(raw)
        # Both IDs should be masked somewhere in the output
        assert FAKE_ACCT not in out
        assert FAKE_CLIENT not in out
        # Last 4 digits of each should still be visible
        assert "2222" in out
        assert "4444" in out
        # Structure preserved — same number of commas
        assert out.count(",") == raw.count(",")

    def test_empty_sentinel_passthrough(self):
        """Empty `##,,,,,...` rows shouldn't crash."""
        raw = "##,,,,,,,,,,,,,,,,,,,,"
        out = redact_open_interest(raw)
        assert out == raw  # nothing to redact

    def test_error_code_passthrough(self):
        raw = "001,查無資料"
        out = redact_open_interest(raw)
        assert out == raw  # no IDs present

    def test_none_input(self):
        assert redact_open_interest(None) == ""


class TestRedactFutureRights:
    def test_masks_tail_ids(self):
        # Payload shape matching OnFutureRights format (synthetic IDs).
        raw = (
            "29951,130,105,49,0,0,30081,6231,0,0,0,-1490,130,23850,18300,"
            "23850,18300,0,6231,30081,0,0,31595,,126,NTD,23850,18300,6101,"
            f"0,0,6101,6101,0,125,0,0,0,0,{FAKE_CLIENT},{FAKE_ACCT}"
        )
        out = redact_future_rights(raw)
        assert FAKE_CLIENT not in out
        assert FAKE_ACCT not in out
        assert "L***4444" in out
        assert "F***2222" in out

    def test_empty_sentinel_passthrough(self):
        assert redact_future_rights("##,,,,,,,,,,,") == "##,,,,,,,,,,,"

    def test_none_input(self):
        assert redact_future_rights(None) == ""


class TestPartiallyRedactedPayloads:
    """When an earlier redaction pass already masked field 1, any
    L-prefix client ID in a later field must still get scrubbed."""

    def test_open_interest_with_partial_redaction(self):
        raw = f"TF,***2222,TM05,B,1,0,37220.00,,,{FAKE_CLIENT}"
        out = redact_open_interest(raw)
        assert FAKE_CLIENT not in out
        assert "L***4444" in out

    def test_future_rights_leaves_no_known_id_patterns(self):
        raw = (
            "29951,130,105,49,0,0,30081,6231,0,0,0,-1490,130,23850,18300,"
            "23850,18300,0,6231,30081,0,0,31595,,126,NTD,23850,18300,6101,"
            f"0,0,6101,6101,0,125,0,0,0,0,{FAKE_CLIENT},{FAKE_ACCT}"
        )
        out = redact_future_rights(raw)
        for leak in (FAKE_CLIENT, FAKE_ACCT):
            assert leak not in out, f"{leak} leaked in output: {out}"


# Synthetic bug-report fixtures. Distinct last-4 groups so a leftover
# fragment cannot hide inside an unrelated price or timestamp.
FAKE_TW_ID = "A123456789"
FAKE_TW_ID_LOWER = "f111111111"
FAKE_TW_RESIDENT = "A812345678"
FAKE_LAST4_ACCT = "***6789"
FAKE_MASKED_F = "F***2222"
FAKE_MASKED_L = "L***4444"
FAKE_STAR_MASK = "**********1234"
FAKE_SNOWFLAKE = "123456789012345678"  # 18 digits
FAKE_WEBHOOK = (
    "https://discord.com/api/webhooks/123456789012345678/"
    "synthetictokenvalue_notreal"
)
FAKE_WEBHOOK_CANARY = (
    "https://canary.discord.com/api/v10/webhooks/123456789012345678/"
    "synthetictokenvalue_notreal"
)
FAKE_SK_KEY = "sk-ant-api03-SYNTHETICKEYVALUE0001"
FAKE_AIZA_KEY = "AIzaSySYNTHETICKEYVALUE0000000001"
FAKE_BOT_TOKEN = "Bot abcdefghijklmnopqrstuvwxyz0123"
FAKE_BEARER_TOKEN = "Bearer abcdefghijklmnopqrstuvwxyz0123"
FAKE_LONG_TOKEN = "A" * 55
FAKE_EXTRA_SECRET = "synthetic-extra-secret-value"
AUTO_MODE_BANNER = "*** 全自動模式 AUTO MODE — 模擬成交後自動下單 ***"
JSON_BAR_ROW = (
    '{"dt":"2026-12-20 08:45:01","open":23456,"high":23480,'
    '"low":23440,"close":23470,"volume":128}'
)


class TestRedactReportText:
    def test_tw_citizen_id_upper(self):
        out = redact_report_text(f"user={FAKE_TW_ID} ok")
        assert FAKE_TW_ID not in out
        assert "6789" not in out
        assert "<id>" in out

    def test_tw_id_lower_case(self):
        out = redact_report_text(f"user={FAKE_TW_ID_LOWER}")
        assert FAKE_TW_ID_LOWER not in out
        assert "<id>" in out

    def test_tw_resident_id(self):
        out = redact_report_text(f"user={FAKE_TW_RESIDENT}")
        assert FAKE_TW_RESIDENT not in out
        assert "<id>" in out

    def test_last4_star_mask_drops_digits(self):
        out = redact_report_text(f"acct={FAKE_LAST4_ACCT}")
        assert FAKE_LAST4_ACCT not in out
        assert "6789" not in out
        assert "***" in out

    def test_raw_f_and_l_ids_keep_prefix_only(self):
        out = redact_report_text(f"acct={FAKE_ACCT} client={FAKE_CLIENT}")
        assert FAKE_ACCT not in out
        assert FAKE_CLIENT not in out
        assert "2222" not in out
        assert "4444" not in out
        assert "F***" in out
        assert "L***" in out

    def test_already_masked_lf_ids_drop_last4(self):
        out = redact_report_text(f"acct={FAKE_MASKED_F} client={FAKE_MASKED_L}")
        assert FAKE_MASKED_F not in out
        assert FAKE_MASKED_L not in out
        assert "2222" not in out
        assert "4444" not in out
        assert "F***" in out
        assert "L***" in out

    def test_long_star_mask_drops_last4(self):
        out = redact_report_text(f"acct={FAKE_STAR_MASK}")
        assert FAKE_STAR_MASK not in out
        assert "1234" not in out
        assert out == "acct=***"

    def test_discord_snowflake(self):
        out = redact_report_text(f"channel={FAKE_SNOWFLAKE}")
        assert FAKE_SNOWFLAKE not in out
        assert "<id>" in out

    def test_discord_webhook(self):
        out = redact_report_text(f"hook={FAKE_WEBHOOK} done")
        assert FAKE_WEBHOOK not in out
        assert "synthetictokenvalue_notreal" not in out
        assert "<webhook>" in out

    def test_discord_webhook_canary_v10(self):
        out = redact_report_text(FAKE_WEBHOOK_CANARY)
        assert FAKE_WEBHOOK_CANARY not in out
        assert out == "<webhook>"

    def test_vendor_api_keys(self):
        out = redact_report_text(f"a={FAKE_SK_KEY} b={FAKE_AIZA_KEY}")
        assert FAKE_SK_KEY not in out
        assert FAKE_AIZA_KEY not in out
        assert out.count("<key>") == 2

    def test_bot_and_bearer_tokens(self):
        out = redact_report_text(f"{FAKE_BOT_TOKEN} / {FAKE_BEARER_TOKEN}")
        assert "abcdefghijklmnopqrstuvwxyz0123" not in out
        assert "Bot <token>" in out
        assert "Bearer <token>" in out

    def test_key_value_secrets(self):
        text = "password=hunter2secret token=abcd1234secret api_key=xyz987secret"
        out = redact_report_text(text)
        assert "hunter2secret" not in out
        assert "abcd1234secret" not in out
        assert "xyz987secret" not in out
        assert "password=***" in out
        assert "token=***" in out
        assert "api_key=***" in out

    def test_long_token_run(self):
        out = redact_report_text(f"blob={FAKE_LONG_TOKEN}")
        assert FAKE_LONG_TOKEN not in out
        assert "<token>" in out

    def test_extra_secrets_longest_first(self):
        short = "secret"
        long = "secret-value-xyz"
        out = redact_report_text(
            f"got {long} here", extra_secrets=(short, long))
        assert long not in out
        assert "-value-xyz" not in out
        assert out == "got *** here"

    def test_extra_secrets_skip_short_and_empty(self):
        out = redact_report_text(
            "abc keep", extra_secrets=("", "abc", "xy"))
        assert out == "abc keep"

    def test_extra_secrets_applied(self):
        out = redact_report_text(
            f"pwd={FAKE_EXTRA_SECRET}", extra_secrets=(FAKE_EXTRA_SECRET,))
        assert FAKE_EXTRA_SECRET not in out
        assert "***" in out

    def test_json_stays_valid_with_webhook_and_keys(self):
        raw = json.dumps({
            "webhook": FAKE_WEBHOOK,
            "api_key": FAKE_SK_KEY,
            "password": "hunter2secret",
            "user": FAKE_TW_ID,
            "acct": FAKE_ACCT,
        })
        out = redact_report_text(raw)
        parsed = json.loads(out)
        blob = json.dumps(parsed)
        assert FAKE_WEBHOOK not in blob
        assert FAKE_SK_KEY not in blob
        assert "hunter2secret" not in blob
        assert FAKE_TW_ID not in blob
        assert FAKE_ACCT not in blob
        assert "6789" not in blob
        assert "2222" not in blob

    def test_csv_stays_valid_with_webhook_and_secrets(self):
        raw = (
            "time,note,secret\n"
            f"2026-12-20 08:45:01,{FAKE_WEBHOOK},password=hunter2secret\n"
        )
        out = redact_report_text(raw)
        rows = list(csv.reader(io.StringIO(out)))
        assert len(rows) == 2
        assert rows[0] == ["time", "note", "secret"]
        assert FAKE_WEBHOOK not in out
        assert "hunter2secret" not in out
        assert rows[1][0] == "2026-12-20 08:45:01"

    def test_unchanged_banner_timestamp_price_bar_and_short_tokens(self):
        for text in (
            AUTO_MODE_BANNER,
            "2026-12-20 08:45:01",
            "price=23470",
            JSON_BAR_ROW,
            "LIVE mode F4 L12",
        ):
            assert redact_report_text(text) == text

    def test_cjk_adjacent_lf_ids_are_redacted(self):
        """Python \\b does not fire between CJK and F/L; ASCII lookaround must."""
        raw_f = redact_report_text("999,系統發生錯誤F020000-7654321")
        assert "F020000" not in raw_f
        assert "0000" not in raw_f
        assert "7654321" not in raw_f
        assert "4321" not in raw_f
        assert "F***" in raw_f
        assert raw_f == "999,系統發生錯誤F***-***"

        raw_l = redact_report_text("帳號L987654321")
        assert "L987654321" not in raw_l
        assert "4321" not in raw_l
        assert raw_l == "帳號L***"

        masked = redact_report_text("系統F***1234")
        assert "1234" not in masked
        assert masked == "系統F***"

    def test_ascii_prefixed_and_short_cjk_tokens_stay_intact(self):
        for text in ("AF123456", "系統F4", "L12"):
            assert redact_report_text(text) == text

    def test_five_digit_lf_tokens_redact_four_digit_stay(self):
        assert redact_report_text("L12345") == "L***"
        assert redact_report_text("F54321") == "F***"
        assert redact_report_text("L1234") == "L1234"
        assert redact_report_text("F1234") == "F1234"

    def test_onnewdata_field5_account_redacted_with_seq(self):
        raw = "2315551234567,TF,N,N,F020000,7654321,BNIDD,TW,TMF2026,B,1"
        out = redact_report_text(raw)
        assert "7654321" not in out
        assert "4321" not in out
        assert "F020000" not in out
        parts = out.split(",")
        assert parts[0] == "2315551234567"
        assert parts[1] == "TF"
        assert parts[2] == "N"
        assert parts[3] == "N"
        assert parts[4] == "F***"
        assert parts[5] == "***"
        assert parts[6:] == ["BNIDD", "TW", "TMF2026", "B", "1"]
        assert out.count(",") == raw.count(",")

    def test_onnewdata_field5_account_redacted_without_seq(self):
        raw = ",TF,D,N,F020000,7654321,BNIDD,TW,TMF2026"
        out = redact_report_text(raw)
        assert "7654321" not in out
        assert "4321" not in out
        parts = out.split(",")
        assert parts[0] == ""
        assert parts[1] == "TF"
        assert parts[2] == "D"
        assert parts[3] == "N"
        assert parts[4] == "F***"
        assert parts[5] == "***"
        assert parts[6:] == ["BNIDD", "TW", "TMF2026"]
        assert out.count(",") == raw.count(",")

    def test_onnewdata_field5_account_redacted_of_os_ts_and_plain_mask(self):
        cases = (
            (",OF,N,N,F020000,7654321,BNIDD,", ",OF,N,N,F***,***,BNIDD,"),
            (",OS,N,N,F020000,7654321,BNIDD,", ",OS,N,N,F***,***,BNIDD,"),
            (",TS,N,N,***,7654321,BNIDD,", ",TS,N,N,***,***,BNIDD,"),
        )
        for raw, expected in cases:
            out = redact_report_text(raw)
            assert "7654321" not in out
            assert "4321" not in out
            assert out == expected
            assert out.count(",") == raw.count(",")

    def test_bare_account_patterns_five_digit_minimum(self):
        assert redact_report_text("999,系統發生錯誤F020000-12345") == (
            "999,系統發生錯誤F***-***")
        assert redact_report_text("999,系統發生錯誤F020000-1234") == (
            "999,系統發生錯誤F***-1234")
        assert redact_report_text(",TF,N,N,F020000,12345,BNIDD,") == (
            ",TF,N,N,F***,***,BNIDD,")
        assert redact_report_text(",TF,N,N,F020000,1234,BNIDD,") == (
            ",TF,N,N,F***,1234,BNIDD,")
