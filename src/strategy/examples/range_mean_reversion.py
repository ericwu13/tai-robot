"""Range-Bound Mean-Reversion Strategy (低ADX盤整均值回歸策略).

Pure-Python bidirectional ``BacktestStrategy`` designed specifically to fill the
``range-bound`` (low-ADX chop) market-regime gap where breakout and pullback
sleeves suffer whipsaws.

Core Mechanism
--------------
1. **Regime & Crash-Knife Guard**:
   - Trades ONLY when ``ADX(adx_period) < adx_max`` (range-bound regime).
   - Blocks entries on abnormal volatility shocks:
     * single-bar range ``(high - low) > max_bar_atr_mult * ATR``
     * Bollinger Band width ``(upper - lower) / middle > max_bb_width_pct``
       (avoids catching panic/circuit-breaker falling knives).
2. **Oversold / Overbought Reversal Entry**:
   - **Long**: prior-bar RSI was oversold (``prev_rsi < rsi_oversold``),
     current RSI turns back up (``rsi >= rsi_oversold``), and price is still in
     the cheap half of the range (``close <= bb.middle``).
   - **Short**: prior-bar RSI was overbought (``prev_rsi > rsi_overbought``),
     current RSI turns back down (``rsi <= rsi_overbought``), and price is still
     in the rich half of the range (``close >= bb.middle``).
   Waiting for RSI to hook back out of the extreme prevents stepping in front of
   runaway breakouts while still entering in the favorable half of the band.
3. **Live-Safe Bracket Exits & Time Stop**:
   - Immediately pairs every ``broker.entry(...)`` with
     ``broker.exit("ExitLong", "Long", stop=..., limit=...)`` or
     ``broker.exit("ExitShort", "Short", stop=..., limit=...)`` on the SAME bar
     so real-time tick-level TP/SL triggers natively between bars.
   - Re-anchors stop/limit from ``broker.effective_entry_price()`` on subsequent
     bars and safely reconstructs bracket protection after a mid-position
     restart (even from a fresh strategy instance).
   - Enforces a ``max_hold_bars`` time stop via ``broker.close(...)`` so stale
     range trades do not linger into emerging trends.
"""

from __future__ import annotations

from ...backtest.broker import BrokerContext, OrderSide
from ...backtest.strategy import BacktestStrategy
from ...market_data.data_store import DataStore
from ...market_data.models import Bar
from ..indicators.adx import adx
from ..indicators.atr import atr
from ..indicators.bollinger import BollingerResult, bollinger_bands
from ..indicators.rsi import rsi


class RangeMeanReversionStrategy(BacktestStrategy):
    """Bidirectional low-ADX Bollinger + RSI mean-reversion strategy."""

    display_name = "RangeMeanReversion"
    kline_type = 0      # minute K-line
    kline_minute = 60   # 1H default (also supports 15m via kline_minute=15)
    # #411 persists only names listed here. Constructor knobs stay out.
    STATE_FIELDS = (
        "_position_side",
        "_entry_price",
        "_signal_atr",
        "_stop_price",
        "_target_price",
        "_bars_held",
        "_was_in_position",
        "_cooldown_elapsed",
    )

    def __init__(
        self,
        bb_period: int = 20,
        bb_std: float = 2.0,
        rsi_period: int = 14,
        rsi_oversold: float = 35.0,
        rsi_overbought: float = 65.0,
        adx_period: int = 14,
        adx_max: float = 25.0,
        atr_period: int = 14,
        sl_atr_mult: float = 1.5,
        min_tp_atr_mult: float = 1.0,
        max_hold_bars: int = 24,
        max_bar_atr_mult: float = 3.0,
        max_bb_width_pct: float = 0.06,
        cooldown_bars: int = 2,
        kline_minute: int = 60,
    ) -> None:
        self.bb_period = int(bb_period)
        self.bb_std = float(bb_std)
        self.rsi_period = int(rsi_period)
        self.rsi_oversold = float(rsi_oversold)
        self.rsi_overbought = float(rsi_overbought)
        self.adx_period = int(adx_period)
        self.adx_max = float(adx_max)
        self.atr_period = int(atr_period)
        self.sl_atr_mult = float(sl_atr_mult)
        self.min_tp_atr_mult = float(min_tp_atr_mult)
        self.max_hold_bars = int(max_hold_bars)
        self.max_bar_atr_mult = float(max_bar_atr_mult)
        self.max_bb_width_pct = float(max_bb_width_pct)
        self.cooldown_bars = int(cooldown_bars)
        self.kline_minute = int(kline_minute)

        # Runtime state (naming follows BacktestStrategy._STATE_KEY_TOKENS so
        # get_state() / restore_state() persist open-position state automatically).
        self._position_side: OrderSide | None = None
        self._entry_price: int = 0
        self._signal_atr: float = 0.0
        self._stop_price: int = 0
        self._target_price: int = 0
        self._bars_held: int = 0
        self._was_in_position: bool = False
        self._cooldown_elapsed: int = 999

    def required_bars(self) -> int:
        return max(
            self.bb_period,
            2 * self.adx_period + 2,
            self.rsi_period + 2,
            self.atr_period + 2,
        )

    def get_state(self) -> dict:
        """Persist runtime trade/stop/cooldown state without clobbering static config."""
        state = super().get_state()
        state.pop("cooldown_bars", None)
        return state

    def _indicator_lookback(self) -> int:
        """Bounded lookback window for O(1) Wilder-smoothed indicator convergence."""
        return max(
            self.bb_period,
            6 * self.adx_period,
            6 * self.atr_period,
            6 * self.rsi_period,
        ) + 2

    def _reset_trade_state(self) -> None:
        self._position_side = None
        self._entry_price = 0
        self._signal_atr = 0.0
        self._stop_price = 0
        self._target_price = 0
        self._bars_held = 0

    def _resolve_open_side(self, broker: BrokerContext) -> OrderSide:
        """Determine active side, reconstructing safely after a cold restart."""
        if self._position_side in (OrderSide.LONG, OrderSide.SHORT):
            return self._position_side
        try:
            raw_side = broker._broker.position_side
            if raw_side in (OrderSide.LONG, OrderSide.SHORT):
                return raw_side
        except AttributeError:
            pass
        try:
            tag = broker._broker.entry_tag
            if tag == "Short":
                return OrderSide.SHORT
            if tag == "Long":
                return OrderSide.LONG
        except AttributeError:
            pass
        try:
            direct_side = broker.position_side
            if direct_side in (OrderSide.LONG, OrderSide.SHORT):
                return direct_side
        except AttributeError:
            pass
        return OrderSide.LONG

    def _compute_bracket(
        self,
        side: OrderSide,
        ref_price: int,
        atr_val: float,
        bb: BollingerResult,
    ) -> tuple[int, int]:
        """Compute valid integer (stop, limit) levels anchored to *ref_price*."""
        sl_dist = max(1.0, atr_val * self.sl_atr_mult)
        min_tp_dist = max(1.0, atr_val * self.min_tp_atr_mult)

        if side == OrderSide.LONG:
            stop = max(1, int(round(ref_price - sl_dist)))
            raw_limit = max(bb.upper, ref_price + min_tp_dist)
            limit = max(ref_price + 1, int(round(raw_limit)))
        else:
            stop = max(ref_price + 1, int(round(ref_price + sl_dist)))
            raw_limit = min(bb.lower, ref_price - min_tp_dist)
            limit = max(1, int(round(raw_limit)))
            if limit >= ref_price:
                limit = max(1, ref_price - 1)
        return stop, limit

    def on_bar(self, bar: Bar, data_store: DataStore, broker: BrokerContext) -> None:
        lookback = self._indicator_lookback()
        # Fetch one extra bar so prev_rsi uses the same window width as curr_rsi.
        closes = data_store.get_closes(lookback + 1)
        highs = data_store.get_highs(lookback)
        lows = data_store.get_lows(lookback)

        if len(closes) < self.required_bars():
            return

        curr_closes = closes[-lookback:] if len(closes) > lookback else closes
        prev_closes = closes[:-1]

        bb = bollinger_bands(curr_closes, self.bb_period, self.bb_std)
        adx_val = adx(highs, lows, curr_closes, self.adx_period)
        atr_val = atr(highs, lows, curr_closes, self.atr_period)
        curr_rsi = rsi(curr_closes, self.rsi_period)
        prev_rsi = rsi(prev_closes, self.rsi_period)

        if (
            bb is None
            or adx_val is None
            or atr_val is None
            or curr_rsi is None
            or prev_rsi is None
            or atr_val <= 0
        ):
            return

        # Track flat/exit transitions for post-exit cooldown.
        if self._was_in_position and broker.position_size == 0:
            self._cooldown_elapsed = 0
            self._reset_trade_state()
        elif broker.position_size == 0:
            self._cooldown_elapsed += 1
        self._was_in_position = broker.position_size > 0

        # ── Active Position Management (including mid-position restart recovery) ──
        if broker.position_size > 0:
            side = self._resolve_open_side(broker)
            self._position_side = side
            self._bars_held += 1

            entry_tag = "Long" if side == OrderSide.LONG else "Short"
            exit_tag = "ExitLong" if side == OrderSide.LONG else "ExitShort"

            if self.max_hold_bars > 0 and self._bars_held >= self.max_hold_bars:
                broker.close(entry_tag, "TimeStop")
                return

            ep = broker.effective_entry_price()
            ref_price = ep if ep > 0 else (self._entry_price or bar.close)

            # Re-anchor bracket when fill price confirms/updates (next_open or
            # real exchange fill) or when reconstructing after a cold restart.
            if (
                ref_price != self._entry_price
                or self._stop_price <= 0
                or self._target_price <= 0
            ):
                self._entry_price = ref_price
                if self._signal_atr <= 0:
                    self._signal_atr = atr_val
                self._stop_price, self._target_price = self._compute_bracket(
                    side, ref_price, self._signal_atr, bb
                )

            broker.exit(
                exit_tag,
                entry_tag,
                stop=self._stop_price,
                limit=self._target_price,
            )
            return

        # ── Flat: Range-Bound Regime & Volatility Shock Filters ──
        if adx_val >= self.adx_max:
            return
        if self._cooldown_elapsed < self.cooldown_bars:
            return

        bar_range = bar.high - bar.low
        if self.max_bar_atr_mult > 0 and bar_range > self.max_bar_atr_mult * atr_val:
            return

        bb_width_pct = (bb.upper - bb.lower) / bb.middle if bb.middle > 0 else 0.0
        if self.max_bb_width_pct > 0 and bb_width_pct > self.max_bb_width_pct:
            return

        # ── Entry Signals (RSI reversal back out of oversold/overbought in BB zone) ──
        enter_long = (
            prev_rsi < self.rsi_oversold <= curr_rsi
            and bar.close <= bb.middle
        )
        enter_short = (
            prev_rsi > self.rsi_overbought >= curr_rsi
            and bar.close >= bb.middle
        )

        if enter_long:
            broker.entry("Long", OrderSide.LONG)
            self._position_side = OrderSide.LONG
            self._entry_price = bar.close
            self._signal_atr = atr_val
            self._bars_held = 0
            self._was_in_position = True
            self._stop_price, self._target_price = self._compute_bracket(
                OrderSide.LONG, bar.close, atr_val, bb
            )
            broker.exit(
                "ExitLong",
                "Long",
                stop=self._stop_price,
                limit=self._target_price,
            )
        elif enter_short:
            broker.entry("Short", OrderSide.SHORT)
            self._position_side = OrderSide.SHORT
            self._entry_price = bar.close
            self._signal_atr = atr_val
            self._bars_held = 0
            self._was_in_position = True
            self._stop_price, self._target_price = self._compute_bracket(
                OrderSide.SHORT, bar.close, atr_val, bb
            )
            broker.exit(
                "ExitShort",
                "Short",
                stop=self._stop_price,
                limit=self._target_price,
            )
