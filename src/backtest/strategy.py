"""Backtest strategy interface and adapter for existing AbstractStrategy."""

from __future__ import annotations

import copy
import functools
import inspect
import math
from abc import ABC, abstractmethod

from ..market_data.models import Bar, Direction
from ..market_data.data_store import DataStore
from ..strategy.base import AbstractStrategy
from .broker import BrokerContext, OrderSide


# Snapshot of instance attributes taken after the subclass ``__init__``.
# Named with a leading underscore so the implicit save path never persists it.
_IMPLICIT_BASELINE_ATTR = "_implicit_state_baseline"


def _is_simple_state_value(value) -> bool:
    """JSON-safe scalars ``get_state`` already knows how to persist."""
    if value is None or isinstance(value, (bool, int, str)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, OrderSide)


def _encode_state_value(value):
    if isinstance(value, OrderSide):
        return {"__enum__": "OrderSide", "value": value.value}
    return value


def _decode_state_value(value):
    """Return ``(ok, decoded)``. ``ok`` is false when the payload is unusable."""
    if isinstance(value, dict) and value.get("__enum__") == "OrderSide":
        try:
            return True, OrderSide(value.get("value"))
        except (ValueError, TypeError):
            return False, None
    if value is None or isinstance(value, (bool, int, float, str)):
        return True, value
    return False, None


def _excluded_implicit_name(name: str) -> bool:
    """Private, dunder, and framework-owned names are not strategy runtime state.

    A leading underscore covers ``_foo``, ``__dunder__``, and the baseline
    snapshot itself. Public names stay eligible.
    """
    return (not name) or name.startswith("_")


def _snapshot_baseline_value(value):
    """Copy a baseline value so later in-place mutation is visible."""
    if _is_simple_state_value(value):
        return value
    try:
        return copy.deepcopy(value)
    except Exception:
        return value


def _baseline_unchanged(current, baseline) -> bool:
    if _is_simple_state_value(current) and _is_simple_state_value(baseline):
        if type(current) is not type(baseline):
            return False
        if isinstance(current, float) and (
                math.isnan(current) or math.isnan(baseline)):
            return False
        return current == baseline
    try:
        return current == baseline
    except Exception:
        return current is baseline


def _constructor_param_names(cls) -> frozenset[str]:
    """Named ``__init__`` parameters. These are configuration, not runtime state."""
    try:
        sig = inspect.signature(cls.__init__)
    except (TypeError, ValueError):
        return frozenset()
    names: list[str] = []
    for name, param in sig.parameters.items():
        if name == "self":
            continue
        if param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        names.append(name)
    return frozenset(names)


class BacktestStrategy(ABC):
    """Strategy interface for the backtesting engine.

    Unlike AbstractStrategy (which returns Signals), BacktestStrategy
    directly calls broker.entry()/exit() to manage positions -- closer
    to TradingView's Pine Script model.
    """

    # Subclasses set these to declare required timeframe
    # kline_type: 0=minute, 4=daily, 5=weekly, 6=monthly
    # kline_minute: N for N-minute bars (only used when kline_type=0)
    kline_type: int = 0
    kline_minute: int = 240

    # MTF: declare higher-timeframe (HTF) subscriptions in seconds. Empty
    # by default — single-TF strategies pay zero MTF overhead. Each value
    # must be larger than and an exact multiple of the primary interval.
    htf_intervals: list[int] = []

    # Runtime fields persisted across a restart. A subclass that sets
    # STATE_FIELDS persists only those names (master's path, unchanged).
    # Empty STATE_FIELDS saves every public instance attribute that is a
    # simple value and changed since construction, plus
    # IMPLICIT_STATE_FIELDS (``stop_points``) as before. If any changed
    # attribute is not a simple saveable value, the snapshot falls back
    # to IMPLICIT_STATE_FIELDS so a restart never restores half the state.
    # Constructor knobs (``slow``, ``atr_stop_mult``, ``sl_offset``,
    # ``cooldown_bars``) stay out unless a subclass names them in
    # STATE_FIELDS, and even then ``restore_state`` refuses a constructor
    # parameter.
    STATE_FIELDS: tuple[str, ...] = ()
    IMPLICIT_STATE_FIELDS: tuple[str, ...] = ("stop_points",)

    def __init__(self) -> None:
        # Direct subclasses with no ``__init__`` of their own land here.
        # Subclasses that define ``__init__`` recapture after that method
        # returns (see ``__init_subclass__``).
        self._capture_implicit_state_baseline()

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        orig = cls.__dict__.get("__init__")
        if orig is None or getattr(orig, "_captures_state_baseline", False):
            return

        @functools.wraps(orig)
        def _init_after_subclass(self, *args, **kw):
            orig(self, *args, **kw)
            capture = getattr(self, "_capture_implicit_state_baseline", None)
            if callable(capture):
                capture()

        _init_after_subclass._captures_state_baseline = True
        cls.__init__ = _init_after_subclass

    def _capture_implicit_state_baseline(self) -> None:
        """Record instance attributes after the full subclass ``__init__``."""
        snap = {}
        for name, value in self.__dict__.items():
            if name == _IMPLICIT_BASELINE_ATTR:
                continue
            snap[name] = _snapshot_baseline_value(value)
        setattr(self, _IMPLICIT_BASELINE_ATTR, snap)

    def _effective_state_fields(self) -> tuple[str, ...]:
        """Declared ``STATE_FIELDS``, or ``IMPLICIT_STATE_FIELDS`` when none."""
        return self.STATE_FIELDS if self.STATE_FIELDS else self.IMPLICIT_STATE_FIELDS

    def _save_named_fields(self, names: tuple[str, ...]) -> dict:
        """Master's named-field snapshot. Used for STATE_FIELDS and fallback."""
        blocked = _constructor_param_names(type(self))
        out: dict = {}
        for name in names:
            if name in blocked or not hasattr(self, name):
                continue
            value = getattr(self, name)
            if isinstance(value, OrderSide):
                out[name] = {"__enum__": "OrderSide", "value": value.value}
            elif value is None or isinstance(value, (bool, int, float, str)):
                out[name] = value
        return out

    def _implicit_changed_state(self) -> dict | None:
        """Changed public simple values, or None when the save must fall back.

        ``None`` means all-or-nothing fallback to ``IMPLICIT_STATE_FIELDS``.
        """
        baseline = getattr(self, _IMPLICIT_BASELINE_ATTR, None)
        if not isinstance(baseline, dict):
            return None
        blocked = _constructor_param_names(type(self))
        changed: dict = {}
        names = set(baseline) | set(self.__dict__)
        for name in names:
            if name == _IMPLICIT_BASELINE_ATTR:
                continue
            if _excluded_implicit_name(name) or name in blocked:
                continue
            current = self.__dict__[name] if name in self.__dict__ else None
            if name not in self.__dict__:
                # Attribute removed since construction: not a simple save.
                return None
            if name in baseline and _baseline_unchanged(current, baseline[name]):
                continue
            if not _is_simple_state_value(current):
                return None
            changed[name] = _encode_state_value(current)
        return changed

    @abstractmethod
    def on_bar(self, bar: Bar, data_store: DataStore, broker: BrokerContext) -> None:
        ...

    @abstractmethod
    def required_bars(self) -> int:
        ...

    def htf_required_bars(self) -> dict[int, int]:
        """Minimum completed HTF bars before the strategy receives on_bar().

        Default: 1 per declared HTF interval. Strategies that compute
        indicators on HTF data (e.g. BB(20) on 60m) should override to
        return the period needed for stable values, e.g. {3600: 20}.
        """
        return {iv: 1 for iv in self.htf_intervals}

    @property
    def name(self) -> str:
        return self.__class__.__name__

    def get_state(self) -> dict:
        """JSON-serializable runtime state for a restart.

        ``OrderSide`` values are encoded as ``{"__enum__": "OrderSide",
        "value": ...}``. Constructor parameters are omitted. A subclass
        with ``STATE_FIELDS`` saves only those names. An empty
        ``STATE_FIELDS`` saves changed public simple attributes plus
        ``stop_points``, or only ``IMPLICIT_STATE_FIELDS`` when any
        changed attribute cannot be saved.
        """
        if self.STATE_FIELDS:
            return self._save_named_fields(self.STATE_FIELDS)
        changed = self._implicit_changed_state()
        if changed is None:
            return self._save_named_fields(self.IMPLICIT_STATE_FIELDS)
        # ``stop_points`` is persisted even when it still equals the
        # constructed value, matching the previous implicit snapshot.
        implicit = self._save_named_fields(self.IMPLICIT_STATE_FIELDS)
        implicit.update(changed)
        return implicit

    def restore_state(self, state: dict | None) -> None:
        """Set persisted fields from ``get_state``.

        Every other key is ignored. A constructor parameter is never set,
        even when it is listed in ``STATE_FIELDS``. With empty
        ``STATE_FIELDS``, any saved public simple value is restored so a
        trailing stop held in a runtime attribute comes back.
        """
        if not isinstance(state, dict):
            return
        blocked = _constructor_param_names(type(self))
        if self.STATE_FIELDS:
            allowed = set(self.STATE_FIELDS)
            for name, value in state.items():
                if name not in allowed or name in blocked:
                    continue
                ok, decoded = _decode_state_value(value)
                if ok:
                    setattr(self, name, decoded)
            return
        for name, value in state.items():
            if not isinstance(name, str):
                continue
            if _excluded_implicit_name(name) or name in blocked:
                continue
            ok, decoded = _decode_state_value(value)
            if ok:
                setattr(self, name, decoded)


class SignalStrategyAdapter(BacktestStrategy):
    """Wraps an existing AbstractStrategy so it works in the backtester.

    Converts Signal(BUY) -> broker.entry(LONG) and Signal(SELL) -> broker.exit().
    """

    def __init__(self, strategy: AbstractStrategy):
        self._strategy = strategy

    def on_bar(self, bar: Bar, data_store: DataStore, broker: BrokerContext) -> None:
        signal = self._strategy.on_bar(bar, data_store)
        if signal is None:
            return

        if signal.direction == Direction.BUY and broker.position_size == 0:
            broker.entry("signal_buy", OrderSide.LONG)
        elif signal.direction == Direction.SELL and broker.position_size > 0:
            broker.exit("signal_sell", "signal_buy")

    def required_bars(self) -> int:
        return self._strategy.required_bars()

    @property
    def name(self) -> str:
        return self._strategy.name
