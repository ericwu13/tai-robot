"""Discord text for portfolio notices, in the per-bot layout.

The coordinator stays notifier-agnostic: it passes structured payloads
through its order-notify callback (``PortfolioCoordinator._order_payload``
and friends) and ``scripts/run_portfolio.py`` posts the text built here
through ``DiscordNotifier.notify``, which adds the usual header line.
Pure functions; nothing here raises on a missing field.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

_ACTION = {"entry": "進場 entry", "exit": "出場 exit"}
# What the fill did to the ACCOUNT. A netted strategy exit can open a
# position there, so a bare "(entry)" beside it reads like a mistake.
_ACCOUNT_ACTION = {"entry": "帳戶開倉 account open", "exit": "帳戶平倉 account close"}
_TZ_TPE = timezone(timedelta(hours=8))
ORDER_FAILED_REMINDER_S = 15 * 60


def _notice_stamp(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts), _TZ_TPE).strftime(
            "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return "?"


class OrderFailedNoticeGate:
    """First order-failed alert, then a reminder every 15 minutes.

    ``clock`` returns unix seconds so tests can advance time without
    sleeping. A failed Discord post must not call ``mark_posted``, so
    the next decline retries the same alert. ``note_accepted`` clears
    the episode.
    """

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.time
        self.reset()

    def reset(self) -> None:
        self.key = ""
        self.count = 0
        self.first_at = 0.0
        self.last_at = 0.0
        self._posted = False
        self._last_posted_at = 0.0

    def consider(self, key: str) -> dict | None:
        now = float(self._clock())
        key = str(key or "")
        if key != self.key:
            self.key = key
            self.count = 1
            self.first_at = now
            self.last_at = now
            self._posted = False
            return {
                "reminder": False,
                "count": 1,
                "first_at": now,
                "last_at": now,
            }
        if not self._posted:
            self.last_at = now
            return {
                "reminder": False,
                "count": self.count,
                "first_at": self.first_at,
                "last_at": now,
            }
        self.count += 1
        self.last_at = now
        if now - self._last_posted_at < ORDER_FAILED_REMINDER_S:
            return None
        return {
            "reminder": True,
            "count": self.count,
            "first_at": self.first_at,
            "last_at": now,
        }

    def mark_posted(self) -> None:
        self._posted = True
        self._last_posted_at = float(self._clock())

    def note_accepted(self) -> None:
        self.reset()


HOLDING_AFTER = "成交後持有 Holding after"
HOLDING_NOW = "目前持有 Holding now"


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _net(value: Any) -> str:
    return f"{_int(value):+d}"


def _legs_line(payload: dict) -> str:
    """``策略 Strategy:`` with each attributed sleeve leg.

    A leg marked ``netted`` did the opposite of what the order did to the
    account (12/09 10:01: DEPV2's long entry was the BUY that closed
    ShortOnly's short), so it reads ``對沖 netted``.
    """
    parts = []
    for leg in payload.get("legs") or []:
        if not isinstance(leg, dict):
            continue
        sleeve = str(leg.get("sleeve") or "?")
        strategy = str(leg.get("strategy") or "")
        text = f"`{sleeve}`"
        if strategy and strategy != sleeve:
            text += f" ({strategy})"
        action = _ACTION.get(str(leg.get("action") or ""), "")
        if action:
            text += f" {action}"
        if leg.get("netted"):
            text += " 對沖 netted"
        parts.append(text)
    if not parts:
        reason = str(payload.get("reason") or "").strip()
        return "策略 Strategy: — 無單一策略歸屬 no sleeve leg" + (
            f" ({reason})" if reason else "")
    return "策略 Strategy: " + " · ".join(parts)


def _holders_line(payload: dict, label: str) -> str:
    """Each sleeve that holds a position, on a line of its own. "" when unknown.

    The broker shows one net position and prices it at the last fill. On a
    netted exit it looks like a new entry, although it is another sleeve's.
    """
    holders = payload.get("holders")
    if holders is None:
        return ""
    parts = []
    for row in holders:
        lots, price = _int(row.get("lots")), _int(row.get("price"))
        parts.append(f"`{row.get('sleeve') or '?'}` {'多 long' if lots > 0 else '空 short'} "
                     f"{abs(lots)}" + (f" @{price:,}" if price else ""))
    line = f"\n{label}: " + (" · ".join(parts) or "無 none")
    pending = payload.get("reverse_pending")
    if isinstance(pending, dict) and not parts:
        lots = _int(pending.get("lots"))
        if lots:
            side = "多 long" if lots > 0 else "空 short"
            line += (f"（反向單待送出 reverse open pending: "
                     f"`{pending.get('sleeve') or '?'}` {side} {abs(lots)}）")
    if payload.get("stop_flatten") and not parts:
        line += "（操作員停止全平 operator stop flatten）"
    return line


def _order_line(payload: dict, qty_key: str = "qty") -> str:
    return (
        f"方向: **{payload.get('side', '?')}** | 商品: `{payload.get('symbol', '?')}` | "
        f"數量 Qty: {_int(payload.get(qty_key))}"
    )


def format_order_notice(payload: Any) -> tuple[str, bool]:
    """``(text, priority)`` for one coordinator order payload.

    Sent, filled, late price and failed are priority, as per-bot, and so is
    an internal cross. A plain string (an older caller) is passed through as
    a routine line.
    """
    if not isinstance(payload, dict):
        return str(payload), False
    kind = payload.get("kind")
    seq = str(payload.get("seq") or "")
    net = f"淨部位 Net: {_net(payload.get('from_net'))} → {_net(payload.get('to_net'))}"
    if kind == "order_sent":
        return (
            "📤 **委託送出 Order Sent**\n"
            f"{_legs_line(payload)}\n"
            f"{_order_line(payload)} | 價格: MKT | "
            f"模擬價: {_int(payload.get('price_hint')):,}\n"
            f"{net} | 委託編號: `{seq or '?'}`"
            f"{_holders_line(payload, HOLDING_AFTER)}",
            True,
        )
    if kind == "fill_confirmed":
        est = " (est.)" if payload.get("estimated") else ""
        after = _int(payload.get("net_after"))
        filled = _int(payload.get("fill_qty")) * (1 if payload.get("side") == "BUY" else -1)
        return (
            f"✅ **成交確認 Fill Confirmed** ({_ACCOUNT_ACTION.get(payload.get('action'), '?')}) "
            f"@**{_int(payload.get('price')):,}**{est}\n"
            f"{_legs_line(payload)}\n"
            f"{_order_line(payload, 'fill_qty')} | "
            f"淨部位 Net: {after - filled:+d} → {after:+d} | 委託編號: `{seq or '?'}`"
            f"{_holders_line(payload, HOLDING_NOW)}",
            True,
        )
    if kind == "fill_price_correction":
        action = _ACCOUNT_ACTION.get(payload.get("action"), "")
        try:
            correction = float(payload.get("correction") or 0.0)
        except (TypeError, ValueError):
            correction = 0.0
        return (
            "🔁 **成交價更正 Fill Price Correction**"
            + (f" ({action})" if action else "")
            + f" @**{_int(payload.get('price')):,}** "
            f"(原估 est. was {_int(payload.get('est_price')):,})\n"
            f"{_legs_line(payload)}\n"
            f"{_order_line(payload)} | 已實現修正 Realized correction: "
            f"{correction:+,.0f} NTD | 委託編號: `{seq or '?'}`"
            f"{_holders_line(payload, HOLDING_NOW)}",
            True,
        )
    if kind == "internal_cross":
        lines = ["🔄 **策略轉手 Internal Cross** (沒有另外送單 no separate order)"]
        for leg in payload.get("legs") or []:
            sleeve, strategy = leg.get("sleeve") or "?", leg.get("strategy") or ""
            name = f"`{sleeve}`" + (f" ({strategy})" if strategy not in ("", sleeve) else "")
            lines.append(
                f"• {name} {_ACTION.get(leg.get('action'), '?')} | "
                f"方向: **{leg.get('side', '?')}** | 數量 Qty: {_int(leg.get('qty'))} | "
                f"模擬價: {_int(leg.get('price')):,}")
        # The dashboard shows a handoff at its ledger price, not the simulated one.
        booked = {_int(leg.get("booked")) for leg in payload.get("legs") or []}
        lines.append(f"商品: `{payload.get('symbol', '?')}` | {net}"
                     + (f" | 帳上轉手價 Booked at: {max(booked):,}" if len(booked) == 1 and max(booked) else "")
                     + (f" | 委託編號: `{seq}`" if seq else "")
                     + _holders_line(payload, HOLDING_AFTER if seq else HOLDING_NOW))
        return "\n".join(lines), True
    if kind == "order_failed":
        lines = [
            "❌ **委託失敗 Order Failed**",
            f"{_legs_line(payload)}",
            f"{_order_line(payload)} | {net}",
            f"原因 Reason: {payload.get('failure') or '?'}",
        ]
        if payload.get("reminder"):
            count = _int(payload.get("repeat_count"))
            lines.append(
                f"重複提醒 Repeat: {count} 次 | "
                f"首次 First: {_notice_stamp(payload.get('first_at'))} | "
                f"最近 Last: {_notice_stamp(payload.get('last_at'))}"
            )
            lines.append(
                "同一原因每 15 分鐘提醒一次，直到下一筆委託成功 "
                "The same reason is reminded every 15 minutes until an "
                "order is accepted."
            )
        return ("\n".join(lines), True)
    return str(payload), False


def format_deployed(*, version: str, mode: str, real: list[str], paper_count: int,
                    book: int, halt_reason: str = "") -> str:
    """The start line: version, mode, real sleeves by name, paper count, book."""
    ver = f" v{version}" if version else ""
    names = ", ".join(f"`{sid}`" for sid in real) if real else "—"
    text = (
        f"🚀 **投資組合啟動 Portfolio Deployed**{ver}\n"
        f"模式 Mode: {mode} | 實單 Real ({len(real)}): {names} | "
        f"紙上 Paper: {int(paper_count)} | 部位 Book: {int(book):+d}"
    )
    if halt_reason:
        text += f"\n⛔ 停止交易中 HALTED: {halt_reason}"
    return text


def format_stopped(summary: dict) -> str:
    """The clean-stop notice from ``PortfolioCoordinator.stop_summary``."""
    lines = [
        "🛑 **機器人停止 Bot Stopped** (portfolio)",
        f"模式 Mode: {summary.get('mode', '?')} | 部位 Book: {_net(summary.get('book'))}",
    ]
    real = [r for r in summary.get("real") or [] if isinstance(r, dict)]
    if real:
        lines.append("實單 Real:")
        for row in real:
            name = f"`{row.get('sleeve', '?')}`"
            strategy = str(row.get("strategy") or "")
            if strategy and strategy != row.get("sleeve"):
                name += f" ({strategy})"
            lines.append(
                f"• {name}: 交易 {_int(row.get('trades'))} 筆 "
                f"(實單 real {_int(row.get('real_trades'))}) | "
                f"P&L: {_int(row.get('pnl')):+,}")
    else:
        lines.append("實單 Real: —")
    paper = summary.get("paper") or {}
    lines.append(
        f"紙上 Paper ({_int(paper.get('sleeves'))} sleeves, 模擬 sim): "
        f"交易 {_int(paper.get('trades'))} 筆 | P&L: {_int(paper.get('pnl')):+,}")
    return "\n".join(lines)
