"""Batch backtest evaluator for the Strategy Evolution Engine.

Two-phase evaluation:

* ``screen`` — quick 30-day in-sample backtest. Cheap, used to filter
  obvious losers from a large mutation batch before paying for the full
  evaluation. Tagged with the Flash AI tier so any downstream AI scoring
  picks the cheap model. Reports are NOT persisted (screen is a throw-
  away pass over many candidates).

* ``deep`` — full evaluation: in-sample composite on a 3-month window
  plus walk-forward fitness on the next 3-month out-of-sample window.
  Tagged with the Pro AI tier. Walk-forward fitness is the number that
  drives pool promotion (in-sample composite overfits trivially).
  Reports ARE persisted to ``data/daily-reports/`` so deep evaluations
  surface in the existing daily-report UI exactly like manual backtests.

* ``paper_trading`` scoring — once a strategy is promoted to a paper
  bot, :func:`score_paper_trading_results` and :func:`score_paper_session`
  ingest its accumulated trades (from ``broker.trades`` or the bot's
  ``session.json``) and update the pool's ``paper_trading_*`` columns.
  Paper trades come from the same ``SimulatedBroker`` as backtest
  trades, so the fitness math is identical — only the ``source`` audit
  tag and the destination pool columns differ. Promotion to ``live`` is
  gated by :func:`src.evolution.pool.eligible_for_live`, which weighs
  the paper-trading composite ahead of walkforward.

Both backtest phases route the trades through
:func:`src.daily_report.report_generator.generate_report_from_backtest`
so regime classification (ADX/ATR/EMA labels) comes from the existing
classifier rather than an evolution-private heuristic. Fitness is then
computed from those daily-report dicts via
:func:`src.evolution.fitness.compute_fitness_from_reports`.

Anti-overfitting: each strategy can additionally be checked for
parameter robustness via Monte Carlo perturbation (±10% on numeric
constructor defaults — signature, ``kwargs.get`` literals, or
instance numeric attrs; >30% fitness variance flags the strategy as
fragile).
"""

from __future__ import annotations

import ast
import inspect
import random
import textwrap
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from ..ai.chat_client import PROVIDER_GOOGLE, model_for_tier
from ..backtest.engine import BacktestEngine
from ..ai.code_sandbox import load_strategy_from_source
from ..backtest.broker import SimulatedBroker, default_cost_for_point_value
from ..daily_report.report_generator import generate_report_from_backtest
from ..live.session_store import load_session
from ..market_data.models import Bar
from .fitness import (
    DEFAULT_CAPITAL_BASE_TWD,
    FitnessResult,
    SOURCE_PAPER,
    compute_fitness,
    compute_fitness_from_reports,
    compute_fitness_from_trades,
)
from .forward_ledger import bars_for_strategy
from .pool import StrategyPool


# Days of bars used for the cheap "screen" pass. 30 calendar days is
# enough for a few dozen H4 trades or hundreds of 1-min trades —
# plenty to filter out broken strategies but cheap to run.
SCREEN_DAYS = 30
# In-sample window for the deep pass.
DEEP_TRAIN_DAYS = 90
# Out-of-sample (walk-forward) window for the deep pass.
DEEP_TEST_DAYS = 90

# Monte Carlo robustness check.
MC_PERTURBATION = 0.10   # ±10%
MC_TRIALS = 15
MC_FRAGILE_VARIANCE = 0.30   # composite variance > this → flagged fragile

# Sentinel call_site values — match the conventions used by
# ``src/ai/chat_client.py::_log_token_usage`` so AI usage attribution
# downstream lines up with the screen / deep phases.
CALL_SITE_SCREEN = "evolution_screen"
CALL_SITE_DEEP = "evolution_deep"


@dataclass
class EvalResult:
    """Per-strategy output of an evaluation pass.

    ``reports`` is the list of daily-report dicts produced by
    :func:`generate_report_from_backtest`. Persisting these to disk
    (deep phase default) makes evolution-driven backtests visible in
    the same ``data/daily-reports/`` UI as manual ones."""
    name: str
    source_code: str
    fitness: FitnessResult
    walkforward_fitness: float = 0.0
    walkforward_metrics: dict[str, Any] | None = None
    train_period: tuple[str, str] | None = None
    test_period: tuple[str, str] | None = None
    fragile: bool = False
    mc_variance: float = 0.0
    error: str | None = None
    phase: str = "screen"
    ai_tier: str = "light"
    ai_model_hint: str | None = None
    reports: list[dict] | None = None
    walkforward_reports: list[dict] | None = None


def _slice_bars_by_date(
    bars: list[Bar],
    start: Any | None = None,
    end: Any | None = None,
) -> list[Bar]:
    """Return bars whose ``dt`` falls in ``[start, end)``. ``None`` on
    either side means open-ended on that side."""
    if not bars:
        return []
    out = bars
    if start is not None:
        out = [b for b in out if b.dt >= start]
    if end is not None:
        out = [b for b in out if b.dt < end]
    return out


def _last_n_days(bars: list[Bar], days: int) -> list[Bar]:
    """Tail slice of bars covering approximately the last ``days`` of
    real time. Computed off the last bar's timestamp so test data with
    an arbitrary date range still produces a sensible window."""
    if not bars:
        return []
    cutoff = bars[-1].dt - timedelta(days=days)
    return [b for b in bars if b.dt >= cutoff]


def _split_train_test(
    bars: list[Bar],
    train_days: int,
    test_days: int,
) -> tuple[list[Bar], list[Bar]]:
    """Walk-forward split anchored at the END of ``bars``: most recent
    ``test_days`` is the test window, the ``train_days`` immediately
    before it is the training (in-sample) window. Older bars are
    discarded — they're not the period we want to evaluate on."""
    if not bars:
        return [], []
    end = bars[-1].dt
    test_start = end - timedelta(days=test_days)
    train_start = test_start - timedelta(days=train_days)
    train = _slice_bars_by_date(bars, train_start, test_start)
    test = _slice_bars_by_date(bars, test_start, None)
    return train, test


def _instantiate(
    strategy_cls: type,
    param_overrides: dict[str, Any] | None = None,
) -> Any:
    """Instantiate a strategy with optional parameter overrides.

    Strategies have varied ``__init__`` signatures (some take no args,
    some take a dict, most take individual numeric kwargs). We try the
    most common shapes in turn and let the strategy raise if none fit.
    """
    overrides = param_overrides or {}
    try:
        return strategy_cls(**overrides)
    except TypeError:
        # Fall back to no-args (used by AbstractStrategy-derived classes
        # that take a config dict instead of kwargs).
        if not overrides:
            return strategy_cls()
        raise


def _accepts_var_keyword(strategy_cls: type) -> bool:
    try:
        sig = inspect.signature(strategy_cls.__init__)
    except (TypeError, ValueError):
        return False
    return any(p.kind == inspect.Parameter.VAR_KEYWORD
               for p in sig.parameters.values())


def _signature_numeric_defaults(strategy_cls: type) -> dict[str, float]:
    """Numeric defaults declared on the ``__init__`` signature."""
    out: dict[str, float] = {}
    try:
        sig = inspect.signature(strategy_cls.__init__)
    except (TypeError, ValueError):
        return out
    for name, p in sig.parameters.items():
        if name == "self":
            continue
        if p.default is inspect.Parameter.empty:
            continue
        if isinstance(p.default, bool):
            continue
        if isinstance(p.default, (int, float)):
            out[name] = float(p.default)
    return out


def _ast_numeric_const(node: ast.AST) -> float | None:
    """Literal int/float (not bool), including unary ``+/-``."""
    if isinstance(node, ast.Constant):
        val = node.value
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        return float(val)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        inner = _ast_numeric_const(node.operand)
        if inner is None:
            return None
        return -inner if isinstance(node.op, ast.USub) else inner
    return None


def _kwargs_get_numeric_defaults(strategy_cls: type) -> dict[str, float]:
    """Parse ``kwargs.get("name", default)`` numeric literals from source.

    Matches the AI-codegen pattern (``self.x = kwargs.get("x", 20)`` and
    the wrapped form ``self.x = float(kwargs.get("x", 2.0))``). Does not
    instantiate the class.
    """
    try:
        src = inspect.getsource(strategy_cls.__init__)
    except (OSError, TypeError):
        return {}
    try:
        tree = ast.parse(textwrap.dedent(src))
    except SyntaxError:
        return {}
    out: dict[str, float] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "get"):
            continue
        if not (isinstance(func.value, ast.Name) and func.value.id == "kwargs"):
            continue
        if len(node.args) < 2:
            continue
        key_node, val_node = node.args[0], node.args[1]
        if not (isinstance(key_node, ast.Constant)
                and isinstance(key_node.value, str)):
            continue
        num = _ast_numeric_const(val_node)
        if num is None:
            continue
        out[key_node.value] = num
    return out


def _instance_numeric_attrs(strategy_cls: type) -> dict[str, float]:
    """Fallback: public numeric instance attrs after a no-arg construct.

    Only used when the constructor accepts ``**kwargs`` so the names can
    actually be passed back as MC overrides. Zero-valued attrs are skipped
    — they are almost always position state (``trailing_stop_price = 0``),
    not tunable parameters. Booleans are excluded for the same reason as
    the signature path.
    """
    if not _accepts_var_keyword(strategy_cls):
        return {}
    try:
        inst = strategy_cls()
    except Exception:
        return {}
    out: dict[str, float] = {}
    for name, val in vars(inst).items():
        if name.startswith("_"):
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        if val == 0:
            continue
        out[name] = float(val)
    return out


def _numeric_param_defaults(strategy_cls: type) -> dict[str, float]:
    """Pull numeric defaults for MC perturbation.

    Sources, later overwrites earlier on name conflict (so an explicit
    signature default wins over a ``kwargs.get`` literal):

    1. ``kwargs.get("name", default)`` numeric literals in ``__init__``
    2. ``__init__`` signature defaults (int/float, not bool)
    3. Public numeric instance attributes after a no-arg construct —
       **only** when (1)+(2) found nothing *and* the class accepts
       ``**kwargs``. Instantiation is skipped when source/signature
       already yielded params, so recording ``__init__`` side effects
       (used in tests) are not polluted by discovery.

    Booleans are excluded — they're integers in Python but not numeric
    in any meaningful sense for ±10%.
    """
    out = _kwargs_get_numeric_defaults(strategy_cls)
    out.update(_signature_numeric_defaults(strategy_cls))
    if out:
        return out
    return _instance_numeric_attrs(strategy_cls)


def _perturb(
    defaults: dict[str, float],
    rng: random.Random,
    pct: float = MC_PERTURBATION,
) -> dict[str, Any]:
    """Return a new dict with each default jittered by ±``pct``. Values
    that started as ints stay ints (integer periods like SMA(20) are
    nonsensical as 19.7); floats stay floats."""
    out: dict[str, Any] = {}
    for k, v in defaults.items():
        delta = rng.uniform(-pct, pct)
        new = v * (1.0 + delta)
        if float(v).is_integer():
            new = max(1, int(round(new)))
        out[k] = new
    return out


def _run_backtest_with_feed(
    strategy_cls: type,
    bars: list[Bar],
    point_value: int = 200,
    fill_mode: str = "next_open",
    param_overrides: dict[str, Any] | None = None,
    capital_base: int = DEFAULT_CAPITAL_BASE_TWD,
    cost_per_rt_twd: float | None = None,
    ambiguous_bar_policy: str = "stop_first",
    session_force_close: bool = False,
) -> tuple[Any, list[Bar]]:
    """Run one backtest on bars auto-aggregated to the strategy's native timeframe.

    Returns ``(BacktestResult, feed_bars)``.
    """
    strategy = _instantiate(strategy_cls, param_overrides)
    feed = bars_for_strategy(strategy, bars)
    effective_cost = (
        default_cost_for_point_value(point_value)
        if cost_per_rt_twd is None
        else float(cost_per_rt_twd)
    )
    engine = BacktestEngine(
        strategy,
        point_value=point_value,
        max_bars=max(5000, len(feed)),
        fill_mode=fill_mode,
        initial_balance=capital_base,
        cost_per_rt_twd=effective_cost,
        ambiguous_bar_policy=ambiguous_bar_policy,
        session_force_close=session_force_close,
    )
    return engine.run(feed), feed


def _run_backtest(
    strategy_cls: type,
    bars: list[Bar],
    point_value: int = 200,
    fill_mode: str = "next_open",
    param_overrides: dict[str, Any] | None = None,
    capital_base: int = DEFAULT_CAPITAL_BASE_TWD,
    cost_per_rt_twd: float | None = None,
    ambiguous_bar_policy: str = "stop_first",
    session_force_close: bool = False,
) -> Any:
    """Single backtest run. Returns the engine's BacktestResult.

    ``capital_base`` (TWD) seeds the metrics' starting equity so
    ``max_drawdown_pct`` is a percentage of capital rather than of the
    peak of cumulative P&L (issue #119).
    """
    result, _ = _run_backtest_with_feed(
        strategy_cls,
        bars,
        point_value=point_value,
        fill_mode=fill_mode,
        param_overrides=param_overrides,
        capital_base=capital_base,
        cost_per_rt_twd=cost_per_rt_twd,
        ambiguous_bar_policy=ambiguous_bar_policy,
        session_force_close=session_force_close,
    )
    return result


def _ohlc_arrays(bars: list[Bar]) -> tuple[list[int], list[int], list[int]]:
    """Materialize the highs/lows/closes arrays the regime classifier
    expects. Pulled out so the evaluator never silently passes None
    where the daily-report pipeline expects real data."""
    return ([b.high for b in bars],
            [b.low for b in bars],
            [b.close for b in bars])


def _backtest_with_reports(
    strategy_cls: type,
    bars: list[Bar],
    name: str,
    point_value: int,
    fill_mode: str,
    save_reports: bool,
    param_overrides: dict[str, Any] | None = None,
    capital_base: int = DEFAULT_CAPITAL_BASE_TWD,
    cost_per_rt_twd: float | None = None,
    ambiguous_bar_policy: str = "stop_first",
    session_force_close: bool = False,
) -> tuple[Any, list[dict]]:
    """Run a backtest AND route the trades through the daily-report
    pipeline so each evaluation produces the same artifact shape as a
    manual backtest. Returns ``(BacktestResult, list[report_dict])``.

    ``save_reports=True`` persists each daily JSON to
    ``data/daily-reports/`` (deep phase default); screen-phase calls
    pass ``False`` to keep the throwaway pass cheap.
    """
    result, feed = _run_backtest_with_feed(
        strategy_cls, bars, point_value, fill_mode,
        param_overrides, capital_base=capital_base,
        cost_per_rt_twd=cost_per_rt_twd,
        ambiguous_bar_policy=ambiguous_bar_policy,
        session_force_close=session_force_close,
    )
    highs, lows, closes = _ohlc_arrays(feed)
    reports = generate_report_from_backtest(
        trades=result.trades,
        equity_curve=result.equity_curve,
        bars_highs=highs,
        bars_lows=lows,
        bars_closes=closes,
        strategy_name=name,
        point_value=point_value,
        save=save_reports,
    )
    return result, reports


def _bar_period(bars: list[Bar]) -> tuple[str, str] | None:
    if not bars:
        return None
    fmt = "%Y-%m-%d"
    return (bars[0].dt.strftime(fmt), bars[-1].dt.strftime(fmt))


def _ai_hint(tier: str) -> str | None:
    """Return the Google model name we'd prefer for the given tier so
    downstream AI calls (e.g. AI-driven mutation review) line up with
    the evaluator's screen/deep cost split. Returns ``None`` for
    non-Google providers — caller falls back to user default."""
    return model_for_tier(PROVIDER_GOOGLE, tier)


def monte_carlo_robustness(
    strategy_cls: type,
    bars: list[Bar],
    point_value: int = 200,
    fill_mode: str = "next_open",
    trials: int = MC_TRIALS,
    seed: int | None = 42,
    capital_base: int = DEFAULT_CAPITAL_BASE_TWD,
    cost_per_rt_twd: float | None = None,
    ambiguous_bar_policy: str = "stop_first",
    session_force_close: bool = False,
) -> tuple[float, float]:
    """Run ``trials`` backtests with ±10% jittered numeric params.

    Returns ``(mean_composite, variance_pct)`` — variance_pct is the
    coefficient of variation (std/|mean|). Caller flags as fragile when
    ``variance_pct > MC_FRAGILE_VARIANCE``.
    """
    defaults = _numeric_param_defaults(strategy_cls)
    if not defaults or trials < 2:
        # No numeric params or not enough trials to compute variance —
        # robustness check is a no-op, reported as 0 variance.
        return 0.0, 0.0

    rng = random.Random(seed)
    composites: list[float] = []
    for _ in range(trials):
        overrides = _perturb(defaults, rng)
        try:
            result = _run_backtest(
                strategy_cls, bars,
                point_value=point_value,
                fill_mode=fill_mode,
                param_overrides=overrides,
                capital_base=capital_base,
                cost_per_rt_twd=cost_per_rt_twd,
                ambiguous_bar_policy=ambiguous_bar_policy,
                session_force_close=session_force_close,
            )
            fit = compute_fitness(result)
            composites.append(fit.composite)
        except Exception:
            # A perturbation that crashes the strategy IS fragility —
            # record a zero so it drags the mean down and inflates variance.
            composites.append(0.0)

    n = len(composites)
    mean = sum(composites) / n if n else 0.0
    if mean == 0:
        # All trials produced 0 fitness (crashed, gated, or zero score) —
        # never misreport CV=0.0 as ultra-robust; flag maximally fragile.
        return 0.0, 1.0
    var = sum((c - mean) ** 2 for c in composites) / (n - 1) if n > 1 else 0.0
    std = var ** 0.5
    cv = std / abs(mean)
    return mean, cv


def evaluate_screen(
    strategies: list[tuple[str, str]],
    bars: list[Bar],
    point_value: int = 200,
    fill_mode: str = "next_open",
    days: int = SCREEN_DAYS,
    save_reports: bool = False,
    capital_base: int = DEFAULT_CAPITAL_BASE_TWD,
    cost_per_rt_twd: float | None = None,
    ambiguous_bar_policy: str = "stop_first",
    session_force_close: bool = False,
) -> list[EvalResult]:
    """Cheap pass: 30-day in-sample backtest, regime-aware fitness, no
    persistence by default.

    Each strategy is run through the same daily-report pipeline used by
    manual backtests so regime scoring uses the real ADX/ATR labels.
    ``strategies`` is a list of ``(name, source_code)`` pairs. Failures
    (validation, runtime) are captured as ``EvalResult.error`` rather
    than raised — one bad mutation shouldn't kill the batch.
    """
    window = _last_n_days(bars, days)
    period = _bar_period(window)
    out: list[EvalResult] = []

    for name, source in strategies:
        try:
            cls = load_strategy_from_source(source)
            _, reports = _backtest_with_reports(
                cls, window, name, point_value, fill_mode, save_reports,
                capital_base=capital_base,
                cost_per_rt_twd=cost_per_rt_twd,
                ambiguous_bar_policy=ambiguous_bar_policy,
                session_force_close=session_force_close,
            )
            fit = compute_fitness_from_reports(
                reports, capital_base=capital_base)
            out.append(EvalResult(
                name=name,
                source_code=source,
                fitness=fit,
                walkforward_fitness=0.0,
                train_period=period,
                phase="screen",
                ai_tier="light",
                ai_model_hint=_ai_hint("light"),
                reports=reports,
            ))
        except Exception as e:
            out.append(EvalResult(
                name=name,
                source_code=source,
                fitness=compute_fitness({"trades": [], "metrics": None}),
                error=f"{type(e).__name__}: {e}",
                phase="screen",
                ai_tier="light",
                ai_model_hint=_ai_hint("light"),
            ))
    return out


def evaluate_deep(
    strategies: list[tuple[str, str]],
    bars: list[Bar],
    point_value: int = 200,
    fill_mode: str = "next_open",
    train_days: int = DEEP_TRAIN_DAYS,
    test_days: int = DEEP_TEST_DAYS,
    monte_carlo: bool = True,
    save_reports: bool = True,
    capital_base: int = DEFAULT_CAPITAL_BASE_TWD,
    cost_per_rt_twd: float | None = None,
    ambiguous_bar_policy: str = "stop_first",
    session_force_close: bool = False,
) -> list[EvalResult]:
    """Full pass: 3-month in-sample + 3-month walk-forward + (optional)
    Monte Carlo robustness. ``walkforward_fitness`` on the returned
    EvalResult is the number that should drive pool promotion.

    Daily reports for both windows are persisted to
    ``data/daily-reports/`` by default so deep evaluations show up in
    the existing report UI alongside manual backtests. Pass
    ``save_reports=False`` to suppress (e.g. when sweeping a large
    candidate batch you don't want cluttering the report directory).
    """
    train, test = _split_train_test(bars, train_days, test_days)
    train_period = _bar_period(train)
    test_period = _bar_period(test)
    out: list[EvalResult] = []

    for name, source in strategies:
        try:
            cls = load_strategy_from_source(source)

            _, train_reports = _backtest_with_reports(
                cls, train, name, point_value, fill_mode, save_reports,
                capital_base=capital_base,
                cost_per_rt_twd=cost_per_rt_twd,
                ambiguous_bar_policy=ambiguous_bar_policy,
                session_force_close=session_force_close,
            )
            train_fit = compute_fitness_from_reports(
                train_reports, capital_base=capital_base)

            _, test_reports = _backtest_with_reports(
                cls, test, name, point_value, fill_mode, save_reports,
                capital_base=capital_base,
                cost_per_rt_twd=cost_per_rt_twd,
                ambiguous_bar_policy=ambiguous_bar_policy,
                session_force_close=session_force_close,
            )
            test_fit = compute_fitness_from_reports(
                test_reports, capital_base=capital_base)

            fragile = False
            mc_var = 0.0
            if monte_carlo:
                # MC stays on direct compute_fitness — perturbed
                # backtests are throw-away noise; persisting their
                # reports would clutter the data directory.
                _, mc_var = monte_carlo_robustness(
                    cls, train, point_value, fill_mode,
                    capital_base=capital_base,
                    cost_per_rt_twd=cost_per_rt_twd,
                    ambiguous_bar_policy=ambiguous_bar_policy,
                    session_force_close=session_force_close,
                )
                fragile = mc_var > MC_FRAGILE_VARIANCE

            out.append(EvalResult(
                name=name,
                source_code=source,
                fitness=train_fit,
                walkforward_fitness=test_fit.composite,
                walkforward_metrics=test_fit.to_dict(),
                train_period=train_period,
                test_period=test_period,
                fragile=fragile,
                mc_variance=mc_var,
                phase="deep",
                ai_tier="heavy",
                ai_model_hint=_ai_hint("heavy"),
                reports=train_reports,
                walkforward_reports=test_reports,
            ))
        except Exception as e:
            out.append(EvalResult(
                name=name,
                source_code=source,
                fitness=compute_fitness({"trades": [], "metrics": None}),
                walkforward_fitness=0.0,
                train_period=train_period,
                test_period=test_period,
                error=f"{type(e).__name__}: {e}",
                phase="deep",
                ai_tier="heavy",
                ai_model_hint=_ai_hint("heavy"),
            ))
    return out


# ---------------------------------------------------------------------------
# Paper trading scoring
# ---------------------------------------------------------------------------
#
# A strategy promoted to ``paper_trading`` status runs as a real live bot
# (``LiveRunner.trading_mode == "paper"``). Trades accumulate in the
# broker; every save snapshot lands in ``data/live/{symbol}_{bot}/session.json``
# and per-session daily reports land in ``data/daily-reports/``.
#
# The scoring functions here read whichever format the caller has on hand
# and update the pool's ``paper_trading_*`` columns. The fitness math
# itself is identical to backtest scoring — only the ``source`` tag and
# the pool column differ. See ``src.evolution.pool.eligible_for_live`` for
# the live-promotion gate that consumes these scores.


def score_paper_trading_results(
    pool: StrategyPool,
    strategy_id: str,
    trades: list[Any],
    equity_curve: list[int] | None = None,
    period_start: str | None = None,
    period_end: str | None = None,
    capital_base: int = DEFAULT_CAPITAL_BASE_TWD,
) -> FitnessResult:
    """Score accumulated paper-trading trades and update the pool.

    ``trades`` can be ``Trade`` dataclass instances (from
    ``broker.trades``) or trade dicts (from a session JSON's
    ``broker.trades`` list). The pool entry's
    ``paper_trading_fitness`` / ``paper_trading_period_*`` /
    ``paper_trading_trades`` columns are updated atomically.

    Raises ``KeyError`` if ``strategy_id`` isn't in the pool.

    The returned ``FitnessResult.source`` is ``"paper"`` so downstream
    inspection can tell this score apart from the backtest one.
    """
    fit = compute_fitness_from_trades(
        trades, equity_curve, source=SOURCE_PAPER,
        capital_base=capital_base,
    )
    pool.update_paper_trading_fitness(
        id_=strategy_id,
        fitness_dict=fit.to_dict(),
        paper_trading_fitness=fit.composite,
        period_start=period_start,
        period_end=period_end,
        n_trades=fit.total_trades,
    )
    return fit


def _trades_from_session_dict(session: dict) -> tuple[list[Any], list[int], str | None]:
    """Pull ``(trades, equity_curve, started_at)`` out of a session JSON.

    Restores via :class:`SimulatedBroker.from_dict` so the trade list
    matches the shape ``compute_fitness_from_trades`` accepts directly
    (Trade dataclass instances with proper OrderSide enums). The
    started_at timestamp doubles as the paper-trading period start when
    the caller doesn't override it.
    """
    broker_data = session.get("broker") or {}
    broker = SimulatedBroker.from_dict(broker_data)
    started = session.get("started_at")
    return list(broker.trades), list(broker.equity_curve), started


def score_paper_session(
    pool: StrategyPool,
    strategy_id: str,
    session_path: str,
    period_end: str | None = None,
) -> FitnessResult | None:
    """Convenience wrapper: load a paper-bot ``session.json`` and score it.

    Reads ``data/live/{symbol}_{bot_name}/session.json`` (the exact path
    written by :meth:`src.live.live_runner.LiveRunner._auto_save_session`),
    extracts the broker's accumulated trades + equity curve, and updates
    the pool. The session's ``started_at`` timestamp is used as the
    paper-trading period start unless the caller passes ``period_end``;
    the period end defaults to the session's ``saved_at``.

    Returns ``None`` (without touching the pool) when the session file
    doesn't exist or is corrupt — paper sessions can be deleted or
    rotated and the caller shouldn't see that as a hard error.

    Refuses to score sessions where ``trading_mode != "paper"`` —
    semi_auto / auto sessions carry real-money trades and should be
    scored via a separate path that explicitly opts in to that data
    (out of scope for Phase 1).
    """
    session = load_session(session_path)
    if session is None:
        return None
    if session.get("trading_mode") not in ("paper", None):
        # None handles old session files written before the
        # trading_mode field existed. Real-money modes refuse here.
        raise ValueError(
            f"session at {session_path!r} has trading_mode="
            f"{session.get('trading_mode')!r}, only 'paper' is supported"
        )

    trades, equity_curve, started_at = _trades_from_session_dict(session)
    period_end = period_end or session.get("saved_at")
    # Take just the date portion so the period columns are uniform with
    # the backtest period_start / period_end format (YYYY-MM-DD).
    started_date = started_at[:10] if started_at else None
    end_date = period_end[:10] if period_end else None

    return score_paper_trading_results(
        pool=pool,
        strategy_id=strategy_id,
        trades=trades,
        equity_curve=equity_curve,
        period_start=started_date,
        period_end=end_date,
    )
