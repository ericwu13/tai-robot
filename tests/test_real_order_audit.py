"""The real-order audit must not auto-label a seq-proven trade PAPER.

Portfolio orders are logged as ``[PORTFOLIO ORDER] ... msg={seq}``
(run_portfolio.py). match.py's REAL ORDER patterns never see them, so hour
coverage used to come back PAPER and patch.py zeroed the real prices. A
non-empty entry_order_seq or exit_order_seq is the same proof
real_pnl.is_real_order uses: the row stays UNKNOWN for hand review.
``--override IDX=PAPER`` still applies.
"""
from __future__ import annotations

import json

from scripts.real_order_audit import match, patch

SEQ_E = "2315627400600"
SEQ_X = "2315627475682"
REAL_ENTRY_DT = "2026-12-07 09:46:05"
REAL_EXIT_DT = "2026-12-07 13:43:08"


def _trade(**over):
    row = {
        "side": "SHORT",
        "entry_dt": "2026-12-07 09:46",
        "exit_dt": "2026-12-07 13:43",
        "entry_price": 39392,
        "exit_price": 38942,
        "real_entry_price": 39310,
        "real_exit_price": 38898,
        "real_entry_dt": REAL_ENTRY_DT,
        "real_exit_dt": REAL_EXIT_DT,
        "entry_order_seq": SEQ_E,
        "exit_order_seq": SEQ_X,
        "source": "real",
    }
    row.update(over)
    return row


def _lines_portfolio():
    return [
        f"[2026-12-07 09:46:05] [PORTFOLIO ORDER] SELL x1 TMF00 code=0 msg={SEQ_E}",
        f"[2026-12-07 13:43:05] [PORTFOLIO ORDER] BUY x1 TMF00 code=0 msg={SEQ_X}",
    ]


def _lines_real_order():
    return [
        "[2026-12-07 09:46:01] REAL ORDER: SELL TMF00 acct=*** sim_price=39392",
        f"[2026-12-07 09:46:02] REAL ORDER OK: {SEQ_E}",
        "[2026-12-07 13:43:01] REAL ORDER: BUY TMF00 acct=*** sim_price=38942",
        f"[2026-12-07 13:43:02] REAL ORDER OK: {SEQ_X}",
    ]


def _run(tmp_path, trade, *, hours=True, lines=None, override=None):
    sess = {"bot_name": "ShortOnly", "broker": {"trades": [trade]}}
    parts = [f"E|debug_20261207.log|{line}" for line in (lines or _lines_portfolio())]
    if hours:
        parts += ["H|2026-12-07 09", "H|2026-12-07 13"]
    parts.append("S|" + json.dumps(sess, ensure_ascii=False))
    evidence = tmp_path / "evidence.txt"
    evidence.write_text("\n".join(parts) + "\n", encoding="utf-8")
    classified = match.classify(str(evidence))
    sess_path = tmp_path / "session.json"
    match_path = tmp_path / "match.json"
    out_sess = tmp_path / "out_session.json"
    out_audit = tmp_path / "out_audit.json"
    sess_path.write_text(json.dumps(sess), encoding="utf-8")
    match_path.write_text(json.dumps(classified), encoding="utf-8")
    argv = ["patch.py", str(sess_path), str(match_path), str(out_sess), str(out_audit)]
    if override:
        argv += override
    patch.main(argv)
    patched = json.loads(out_sess.read_text(encoding="utf-8"))
    audit = json.loads(out_audit.read_text(encoding="utf-8"))
    return classified, patched["broker"]["trades"][0], audit


def _kept(trade):
    assert trade["source"] == "real"
    assert (trade["real_entry_price"], trade["real_exit_price"]) == (39310, 38898)
    assert (trade["real_entry_dt"], trade["real_exit_dt"]) == (REAL_ENTRY_DT, REAL_EXIT_DT)


def _cleared(trade):
    assert trade["source"] == "paper"
    assert (trade["real_entry_price"], trade["real_exit_price"]) == (0, 0)
    assert (trade["real_entry_dt"], trade["real_exit_dt"]) == ("", "")


def test_seq_and_coverage_is_unknown_and_patch_keeps_prices(tmp_path):
    classified, trade, audit = _run(tmp_path, _trade())
    row = classified["rows"][0]
    assert classified["orders_ok"] == 0
    assert row["verdict"] == "UNKNOWN"
    assert row["mismatch"] is True
    _kept(trade)
    assert audit["changes"] == []


def test_legacy_empty_seqs_with_coverage_still_paper(tmp_path):
    classified, trade, audit = _run(
        tmp_path, _trade(entry_order_seq="", exit_order_seq=""))
    assert classified["rows"][0]["verdict"] == "PAPER"
    _cleared(trade)
    assert audit["changes"]


def test_exit_seq_only_is_unknown(tmp_path):
    classified, trade, audit = _run(tmp_path, _trade(entry_order_seq=""))
    assert classified["rows"][0]["verdict"] == "UNKNOWN"
    _kept(trade)
    assert audit["changes"] == []


def test_no_hour_lines_is_unknown_and_unchanged(tmp_path):
    classified, trade, audit = _run(tmp_path, _trade(), hours=False)
    assert classified["rows"][0]["verdict"] == "UNKNOWN"
    _kept(trade)
    assert audit["changes"] == []


def test_per_bot_real_order_lines_stay_real(tmp_path):
    classified, trade, audit = _run(tmp_path, _trade(), lines=_lines_real_order())
    row = classified["rows"][0]
    assert classified["orders_ok"] == 2
    assert row["verdict"] == "REAL"
    assert row["mismatch"] is False
    _kept(trade)
    assert audit["changes"] == []


def test_override_paper_still_applies(tmp_path):
    classified, trade, audit = _run(
        tmp_path, _trade(), override=["--override", "0=PAPER"])
    assert classified["rows"][0]["verdict"] == "UNKNOWN"
    _cleared(trade)
    assert audit["changes"][0]["verdict"] == "PAPER"
