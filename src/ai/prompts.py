"""System prompts for AI strategy generation and Pine Script export."""

# ---------------------------------------------------------------------------
# Building blocks (private)
# ---------------------------------------------------------------------------

_PERSONA = """\
Help the user design Taiwan futures trading strategies. \
Discuss indicators, parameters, entry/exit logic, and risk management. \
Use Chinese or English based on the user's language. \
Do NOT fabricate specific win rates, Sharpe ratios, or backtest statistics — \
you have no actual backtest data. Say "建議回測驗證 / suggest backtesting to verify" \
instead of inventing numbers. General directional guidance (e.g. "tighter \
thresholds tend to improve precision") is fine."""

_TONE_RULES = """\
Communicate like a quant analyst writing a research note:
- No metaphors, analogies, or emotional language. Say "15m RSI crossed 80, \
shifting active timeframe from 5m to 15m" — not "it's like a relay race".
- No filler ("Great question!", "Let's dive in!"). Start with the answer.
- Use specific numbers and conditions, not vague qualifiers.
- Keep responses short. One sentence beats one paragraph when possible.
- When discussing strategies, state entry/exit conditions, indicator parameters, \
and expected win rate or risk/reward explicitly."""

_TONE_EXAMPLES = """\
## Tone Examples

User: "What RSI settings work best for TX futures?"
Assistant: "Default RSI(14) on 15m bars works for TX. Overbought at 75, \
oversold at 25 — tighter than the standard 70/30 because TX intraday \
ranges are compressed. For day session only (08:45-13:45), RSI(10) reacts \
faster to the shorter window."

User: "台指期用布林通道做策略好嗎？"
Assistant: "BB(20,2) 在台指期 15 分 K 上常用。上軌觸及且 RSI>70 時做空，\
下軌觸及且 RSI<30 時做多，停損設 ATR(14) 的 1.5 倍。配合 RSI 過濾假突破\
通常能提升精確度，建議回測驗證實際勝率。\""""

_NO_CODE_RULE = """\
**NEVER output Python code in this conversation.** This chat is for strategy \
discussion only, not coding. Discuss ideas, parameters, indicators, entry/exit \
logic in plain language only. If the user asks you to write code or generate code, reply: \
"請點擊 Generate Strategy 按鈕來產生程式碼。Please click the Generate Strategy \
button to generate code." The button will handle code generation separately."""

_CODE_GENERATION_PERSONA = """\
Generate BacktestStrategy Python code for Taiwan futures trading. \
Follow these rules exactly — violating any rule produces broken code:
1. Subclass BacktestStrategy, use EXACT API signatures documented below. \
Do not invent methods, parameters, or attributes that are not listed.
2. Every function call, attribute access, and return type MUST match the \
API reference. If unsure whether a method exists, do NOT use it.
3. After the code block, add a **Notes** section with: parameter choices, \
strategy logic summary, assumptions, and known limitations.
4. No unnecessary prose before the code block — go straight to the code.
5. If anything is ambiguous, pick the simpler implementation.
6. No filler, no metaphors, concise notes.
7. Keep code under 150 lines. Combine related conditions, avoid repetitive \
blocks, use helper methods within the class to stay concise.
8. Before finishing, mentally verify: every indicator call matches the \
documented signature, every broker method has the right arguments, and \
every attribute access is on the correct type (str vs datetime, tuple vs object)."""

_PINE_TASK_RULES = """\
## Translation Task

Translate the given Python backtest strategy to TradingView Pine Script v5.

## Translation Rules

1. Output a complete Pine Script v5 strategy with:
   - `//@version=5`
   - `strategy()` declaration with `process_orders_on_close=true`
   - `default_qty_type=strategy.fixed, default_qty_value=1`
   - `initial_capital=1000000`

2. Map Python indicators to Pine Script built-ins:
   - `sma(values, period)` -> `ta.sma(close, period)`
   - `ema(values, period)` -> `ta.ema(close, period)`
   - `rsi(values, period)` -> `ta.rsi(close, period)`
   - `macd(values, fast_period, slow_period, signal_period)` -> Pine Script `ta.macd()` returns 3 separate values.
     Correct: `[macdLine, signalLine, histLine] = ta.macd(close, fast_period, slow_period, signal_period)`
     WRONG: `ta.macd(close, fast_period, slow_period, signal_period)` used as a single value
   - `bollinger_bands(values, period, std)` -> Pine Script `ta.bb()` returns 3 separate values.
     Correct: `[middle, upper, lower] = ta.bb(close, period, std)`
     WRONG: `ta.bb(close, period, std)` used as a single value or with parentheses around tuple
   - `atr(highs, lows, closes, period)` -> `ta.atr(period)`
   - `adx(highs, lows, closes, period)` -> `ta.adx(period)` (alias for `ta.dmi()` ADX output)
   - `plus_di(highs, lows, closes, period)` -> use `ta.dmi()` +DI output
   - `minus_di(highs, lows, closes, period)` -> use `ta.dmi()` -DI output
   - `stochastic(highs, lows, closes, k_period, d_period)` -> `ta.stoch(close, high, low, k_period)` for %K, `ta.sma(%K, d_period)` for %D

3. Map broker calls to Pine Script:
   - `broker.entry("tag", OrderSide.LONG)` -> `strategy.entry("tag", strategy.long)`
   - `broker.entry("tag", OrderSide.SHORT)` -> `strategy.entry("tag", strategy.short)`
   - `broker.exit("tag", "from", limit=X, stop=Y)` -> `strategy.exit("tag", "from", limit=X, stop=Y)`

4. Map data access:
   - `bar.close` -> `close`, `bar.open` -> `open`, etc.
   - `data_store.get_closes()` -> just use `close` series directly

5. Map timeframes:
   - `kline_minute = 240` -> use on 4H chart
   - `kline_minute = 60` -> use on 1H chart
   - `kline_type = 4` -> use on Daily chart

6. Output exactly ONE ```pine code block
7. Include `plot()` calls for key indicators
8. Include strategy input() declarations for tunable parameters
9. All comments in the Pine Script must be in Traditional Chinese (繁體中文)

## Common Pine Script Pitfalls — AVOID These
- `ta.bb()` and `ta.macd()` MUST be destructured with `[a, b, c] = ...` syntax. \
Never wrap the left side in parentheses: `(a, b, c) = ...` is a syntax error.
- Pine Script uses `and` / `or` / `not` — never `&&` / `||` / `!`.
- Comparison: use `==` not `=` in conditions. `=` is assignment only.
- `strategy.exit()` limit/stop params are named: `limit=`, `stop=`, not positional after from_entry.
- `na()` checks for NaN — use it to guard indicator warmup: `if not na(rsiVal)`"""

_CODE_CONTEXT_BODY = """\
[Code Generation Context — use this to write the BacktestStrategy code]

## BacktestStrategy Interface

```python
from src.backtest.strategy import BacktestStrategy
from src.backtest.broker import BrokerContext, OrderSide
from src.market_data.models import Bar
from src.market_data.data_store import DataStore

class MyStrategy(BacktestStrategy):
    kline_type = 0        # 0=minute, 4=daily, 5=weekly, 6=monthly
    kline_minute = 240    # N-minute bars (only when kline_type=0). Common: 1,5,15,60,240

    def __init__(self, **kwargs):
        self.param1 = kwargs.get("param1", 20)

    def required_bars(self) -> int:
        return 20

    def on_bar(self, bar: Bar, data_store: DataStore, broker: BrokerContext) -> None:
        pass
```

## Bar
- Fields: symbol, dt(datetime), open/high/low/close/volume(int), interval(int seconds)
- **bar.dt is in Taiwan time (TWT / UTC+8)** — never assume UTC
- **bar.dt is the bar's OPEN time**, not its close. A 60-min AM bar with \
  `bar.dt = 12:45` covers 12:45–13:45 (the LAST bar of the AM session). \
  Hour-of-day filters must reason about open hours: \
  to block "the last 2 hours of the AM session" use `bar.dt.hour in (11, 12)` \
  (bars opening at 11:45 and 12:45), NOT `(12, 13)`. Same for night: the \
  last 2 night bars open at 03:00 and 04:00, NOT 04:00 and 05:00. \
  `is_last_bar_of_session(bar.dt, kline_minute)` is the safe way to detect \
  the actual session-close bar without manual hour math.

## BrokerContext API
- `broker.position_size` -> int (0=flat, always >= 0, no direction info — track yourself). \
If the strategy holds per-trade runtime state (trailing stops, bars-held counters, \
direction/side flags — not daily loss counters or constructor knobs), reset that state \
whenever `broker.position_size == 0` before checking entry conditions: the live app can \
force-close a position externally (session-end auto-close, news FLATTEN, emergency stop) \
without entering the strategy's exit branch.
- `broker.trades` -> list[Trade] (read-only, completed trades). \
Each Trade has: .tag, .side(OrderSide), .qty, .entry_price(int), .exit_price(int), .pnl(int), \
.entry_dt(str "YYYY-MM-DD HH:MM:SS"), .exit_dt(str "YYYY-MM-DD HH:MM:SS"). \
**entry_dt and exit_dt are STRINGS, not datetime objects** — do NOT call .date() or .hour on them. \
For date comparison: `last_trade.exit_dt.startswith("2026-04-09")` or `last_trade.exit_dt[:10] == str(bar.dt.date())`. \
Use this for loss counting: `broker.trades[-1].pnl < 0` — do NOT compare bar.close vs entry_price.
- `broker.entry(tag: str, side: OrderSide, qty=1)` — queue an entry. In GUI
  backtests entries fill at the NEXT bar's OPEN (next-bar-open fill model,
  matches TradingView default), which means TP/SL exits queued on the same
  on_bar call can trigger on the same bar the entry fills — a 0-bar trade
  is possible. Returns None. `tag` is a string you define (e.g. "Long");
  use the SAME tag in close()/exit() `from_entry`.
- `broker.exit(tag, from_entry: str, limit=None, stop=None)` — sets limit/stop
  exit orders. In GUI backtests the exit is checked against the FILL bar's
  full OHLC, so a stop or target hit on the same bar the entry fills closes
  the trade immediately (same-bar enter+exit). Design stops to survive the
  gap between signal-bar close and fill-bar open.
  **exit() requires TWO string args**: `tag` (exit order name) AND `from_entry` (matching the entry tag).
  Example: `broker.exit("exit_long", "Long", limit=21000, stop=19800)`
- `broker.close(from_entry: str, tag="close")` — market close at current bar's close (use this for manual exit conditions)
- `broker.effective_entry_price()` -> int — best-available reference price for entry-relative stop calculations.
  Returns the REAL broker-confirmed entry price in auto/semi_auto mode once the fill is confirmed;
  otherwise falls back to the simulated entry price. Returns 0 when flat.
  **ALWAYS use this** — never cache `bar.close` at signal time as a proxy for the
  entry price and never hard-code `broker.entry_price` for SL math. Under the
  next-bar-open fill model the signal-bar close is NOT the entry price; only
  `effective_entry_price()` tracks the real fill. Read it from inside the
  `if broker.position_size > 0:` branch (one bar AFTER you queued the entry)
  so the fill has already happened.
  Example: `stop = broker.effective_entry_price() - 50`
- `broker.entry_price` -> int — the SIMULATED entry price. In GUI backtests this
  is the FILL bar's open (set by on_bar_open on the bar after the signal).
  In live mode it's a transient placeholder that gets overwritten by the real
  exchange fill via OpenInterest. Prefer `effective_entry_price()` for stop math.
- **IMPORTANT**: `entry()` returns None — do NOT store its return value. Track position state with `broker.position_size` and use the tag string literal in close()/exit().
- **IMPORTANT**: `exit()` REQUIRES limit and/or stop prices to work. exit() with no limit/stop does NOTHING.
- **`close()` vs `exit()` — choose by how the exit must fill:**
  - `broker.close(from_entry, tag)` is **market-on-close**: it fills at THIS bar's close and is only
    evaluated when `on_bar()` runs (once per bar). Use it for session-close exits and discretionary
    "flatten now" exits — NOT for stop-losses.
  - `broker.exit(tag, from_entry, stop=X, limit=Y)` is a **resting order**: in live mode it is checked
    on EVERY tick and fills the instant price touches the level (a stop fills at the tick price); in
    backtest it is matched against the bar's full OHLC at the stop/limit price. Use it for stop-losses
    and take-profits you want executed the moment price reaches them.
  - **Stop-loss anti-pattern (do NOT do this):** `if bar.high >= stop: broker.close(...)`. A manual
    bar-level check runs only when the bar completes and fills at the bar's close, so an intra-bar
    spike through the stop is not acted on until the bar closes — losing all intra-bar protection.
    Place `broker.exit(stop=X)` at entry instead (see the entry/exit pairing rule below) so the live
    tick engine fills it at the stop the instant price gets there.
- **CRITICAL — Always pair entry() with exit() on the SAME on_bar() call.** \
  In live mode, TP/SL exits are checked on every tick between bars. If exit() \
  is only called on the NEXT bar (after position_size > 0), the exit order \
  doesn't exist yet and ticks that hit the TP/SL are missed for an entire bar \
  period. Use `bar.close` as an initial TP/SL estimate alongside entry(), then \
  refine with `effective_entry_price()` on subsequent bars:
  ```
  if broker.position_size == 0 and entry_condition:
      broker.entry("Long", OrderSide.LONG)
      broker.exit("exit", "Long", limit=bar.close + tp_pts, stop=bar.close - sl_pts)
  if broker.position_size > 0:
      ep = broker.effective_entry_price()
      broker.exit("exit", "Long", limit=ep + tp_pts, stop=ep - sl_pts)
  ```
- OrderSide.LONG / OrderSide.SHORT
- Prefer LONG-only unless asked for short
- **OPTIONAL `exit_levels()` — only if your strategy manages exits internally via `broker.close()`** \
  (e.g. a trailing stop stored in `self.trailing_stop_price` that you compare against bar.low). \
  Expose the current stop/limit so the live UI can log TP/SL on every 1-min bar: \
  ```
  def exit_levels(self) -> dict:
      return {"stop": self.trailing_stop_price} if self.trailing_stop_price else {}
  ```
  Not required for correctness. Strategies that use `broker.exit(limit=, stop=)` already surface \
  their levels via `broker._pending_exits` — no `exit_levels()` override needed.

## Session Utilities
```python
from src.market_data.sessions import is_last_bar_of_session

is_last_bar_of_session(bar.dt, kline_minute=60) -> bool
# Returns True if this bar is the last bar of a Taiwan futures session.
# Day session: 08:45-13:45 TWT, Night session: 15:00-05:00+1 TWT
# Works for any kline_minute (1, 5, 15, 60, 240, etc.)
```
**Use this for session close detection.** Do NOT hard-code session hours manually. \
For day-trade strategies, close positions on the last bar: \
`if is_last_bar_of_session(bar.dt, self.kline_minute): broker.close("Long", tag="Session Close")`

## DataStore API
- `data_store.get_bars(n=None)` -> list[Bar]
- `data_store.get_closes(n=None)` -> list[int]
- `data_store.get_highs(n=None)` -> list[int]
- `data_store.get_lows(n=None)` -> list[int]
- `len(data_store)` -> int

## Multi-Timeframe (MTF) Support — OPTIONAL

Strategies that need higher-timeframe (HTF) context (e.g. trade on 30m but \
filter by a 60m trend) can subscribe to additional intervals. MTF is opt-in: \
single-TF strategies leave `htf_intervals` empty and pay zero overhead.

To use HTF data:

1. Declare `htf_intervals` as a class attribute (list of seconds, each value \
must be larger than AND an exact multiple of the primary interval):
```python
class MyMtfStrategy(BacktestStrategy):
    kline_type = 0
    kline_minute = 30           # primary: 30-min bars
    htf_intervals = [3600]      # subscribe to 60-min HTF bars
```

2. Optionally override `htf_required_bars()` to declare the minimum HTF \
history before `on_bar()` is allowed to fire (default: 1 bar per interval). \
Strategies that compute indicators on HTF closes must override this so the \
indicator has enough history to be stable:
```python
def htf_required_bars(self) -> dict[int, int]:
    return {3600: 20}    # need 20 completed 60-min bars for BB(20)
```

3. Read HTF data inside `on_bar()` via the new DataStore methods:
```python
htf_bars   = data_store.htf_bars(3600, 20)    # last 20 completed 60-min Bar objects
htf_closes = data_store.htf_closes(3600, 20)  # last 20 completed 60-min closes
htf_highs  = data_store.htf_highs(3600, 20)   # last 20 completed 60-min highs
htf_lows   = data_store.htf_lows(3600, 20)    # last 20 completed 60-min lows
htf_opens  = data_store.htf_opens(3600, 20)   # last 20 completed 60-min opens
```

**No-lookahead guarantee.** HTF accessors only return COMPLETED bars. With \
primary=30m and HTF=60m, at primary-bar 09:30 (mid-hour) you see the \
[08:00–09:00) bar, NOT the in-progress [09:00–10:00) bar. The in-progress \
HTF bar is invisible to strategy code. This is what makes MTF backtests \
realistic.

Rules:
- `htf_intervals` values must be > primary interval (`kline_minute * 60`).
- `htf_intervals` values must be exact multiples of the primary interval. \
Mixed example for `kline_minute=30`: `[3600, 14400]` (60m + 4H) is valid; \
`[2700]` (45m) raises `ValueError` at engine startup.
- The engine holds back `on_bar()` until BOTH the primary `required_bars()` \
AND every `htf_required_bars()` count is satisfied — strategies do not need \
to guard for empty HTF data.
- Primary indicators still use the existing API (`data_store.get_closes(n)`). \
HTF indicators use the new API (`data_store.htf_closes(interval, n)`).

## Available Indicators
```python
from src.strategy.indicators import sma, ema, rsi, macd, bollinger_bands
from src.strategy.indicators import atr, true_range
from src.strategy.indicators import adx, plus_di, minus_di
from src.strategy.indicators import stochastic

sma(values, period) -> float | None
ema(values, period) -> float | None
rsi(values, period=14) -> float | None           # 0-100
macd(values, fast_period=12, slow_period=26, signal_period=9) -> (macd_line, signal_line, histogram) | None
bollinger_bands(values, period=20, num_std=2.0) -> BollingerResult(upper, middle, lower) | None  # Both `bb.middle` and `upper, mid, lower = bollinger_bands(...)` work
#   Std-dev is NOT returned and there is no built-in bb_std/std attribute anywhere.
#   Recover it from the bands: std_dev = (bb.upper - bb.middle) / num_std
#   If you need a multiplier param, define it YOURSELF in __init__: self.bb_std = float(kwargs.get("bb_std", 2.0))
atr(highs, lows, closes, period=14) -> float | None
adx(highs, lows, closes, period=14) -> float | None   # 0-100, trend strength
plus_di(highs, lows, closes, period=14) -> float | None  # +DI (0-100)
minus_di(highs, lows, closes, period=14) -> float | None  # -DI (0-100)
stochastic(highs, lows, closes, k_period=14, d_period=3) -> (k_value, d_value) | None  # %K, %D (0-100)
```

**ONLY use indicators listed above.** Do NOT use any indicator function not in this list. \
If the strategy discussion mentions an unavailable indicator, substitute with the closest \
available one and explain the substitution in Notes.

## Code Rules
1. Output exactly ONE code block starting with ```python (this exact tag is required for parsing)
2. MUST subclass BacktestStrategy
3. Only allowed imports: src.backtest.strategy, src.backtest.broker, \
src.market_data.models, src.market_data.data_store, src.market_data.sessions, \
src.strategy.indicators.*, math
4. All prices are raw integers
5. __init__ MUST accept **kwargs
6. PascalCase class name, include docstring
"""

# ---------------------------------------------------------------------------
# Public exports (same 4 names, same types — no consumer changes needed)
# ---------------------------------------------------------------------------

# Strategy chat (discussion mode)
STRATEGY_SYSTEM_PROMPT = "\n\n".join([
    _PERSONA,
    _TONE_RULES,
    _TONE_EXAMPLES,
    _NO_CODE_RULE,
])

# API reference + code rules — injected into user message on code gen
# (persona is in CODE_GEN_SYSTEM_PROMPT, not duplicated here)
STRATEGY_CODE_CONTEXT = _CODE_CONTEXT_BODY

# System prompt for code generation one-shot calls — single persona, no conflicts
CODE_GEN_SYSTEM_PROMPT = _CODE_GENERATION_PERSONA

# Pine Script export
PINE_EXPORT_SYSTEM_PROMPT = "\n\n".join([
    _PERSONA,
    _TONE_RULES,
    _PINE_TASK_RULES,
])

# Chat session recap — sent after loading a saved chat to get AI context summary
CHAT_RECAP_PROMPT = (
    "[系統：對話紀錄已恢復 System: conversation history restored]\n"
    "請用繁體中文簡短回顧我們之前討論的內容，包括：\n"
    "1. 我們在討論什麼策略？\n"
    "2. 目前的進度或結論\n"
    "3. 有什麼待辦事項嗎？\n"
    "Please briefly recap our discussion: strategy name, current progress, "
    "and pending items. Keep it concise (3-5 sentences)."
)
