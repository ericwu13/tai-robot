"""Backtest strategy interface and adapter for existing AbstractStrategy."""

from __future__ import annotations

import copy
import inspect
from abc import ABC, abstractmethod
from datetime import date, datetime

from ..market_data.models import Bar, Direction
from ..market_data.data_store import DataStore
from ..strategy.base import AbstractStrategy
from .broker import BrokerContext, OrderSide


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


_UNSAVABLE = object()

# Absolute indexes into the pre-restart bar series. Warmup rebuilds that
# series at a different length, so restoring the number points at another
# bar (or past the end). Pre-#553 never saved them.
_BAR_INDEX_NAMES = frozenset({
    "bar_index", "entry_i", "entry_idx", "entry_index", "bar_i", "bar_idx",
})


def _is_absolute_bar_index_name(name: str) -> bool:
    lowered = name.lower()
    return (
        lowered in _BAR_INDEX_NAMES
        or lowered.endswith("_idx")
        or lowered.endswith("_index")
    )


def _encode_state_value(value):
    """JSON form of one strategy value, or ``_UNSAVABLE``."""
    if isinstance(value, OrderSide):
        return {"__enum__": "OrderSide", "value": value.value}
    if isinstance(value, datetime):
        return {"__datetime__": value.isoformat()}
    if isinstance(value, date):
        return {"__date__": value.isoformat()}
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return _UNSAVABLE


def _decode_state_value(value):
    """The inverse of ``_encode_state_value``. Junk is ``_UNSAVABLE``."""
    try:
        if isinstance(value, dict):
            if value.get("__enum__") == "OrderSide":
                return OrderSide(value.get("value"))
            if "__datetime__" in value:
                return datetime.fromisoformat(value["__datetime__"])
            if "__date__" in value:
                return date.fromisoformat(value["__date__"])
    except (ValueError, TypeError):
        return _UNSAVABLE
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return _UNSAVABLE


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
    # STATE_FIELDS persists only those names. Empty STATE_FIELDS falls
    # back to IMPLICIT_STATE_FIELDS plus every value that changed since
    # ``note_built``, so a class that keeps its own stop still has it
    # after a mid-position restart (#418, #549).
    # Constructor knobs (``slow``, ``atr_stop_mult``, ``sl_offset``,
    # ``cooldown_bars``) stay out unless a subclass names them in
    # STATE_FIELDS, and even then ``restore_state`` refuses a constructor
    # parameter.
    STATE_FIELDS: tuple[str, ...] = ()
    IMPLICIT_STATE_FIELDS: tuple[str, ...] = ("stop_points",)

    def _effective_state_fields(self) -> tuple[str, ...]:
        """Declared ``STATE_FIELDS``, or ``IMPLICIT_STATE_FIELDS`` when none."""
        return self.STATE_FIELDS if self.STATE_FIELDS else self.IMPLICIT_STATE_FIELDS

    def note_built(self) -> None:
        """Remember the values as built. The live runner calls this once,
        before the first bar, so ``get_state`` can tell what changed since."""
        built = {}
        for name, value in vars(self).items():
            if name == "_built":
                continue
            try:
                built[name] = copy.deepcopy(value)
            except Exception:
                built[name] = _UNSAVABLE  # never equal: counts as changed
        self._built = built

    def _changed_names(self) -> tuple[str, ...]:
        """Values that changed since ``note_built``, or none of them.

        One value that cannot be saved keeps all of them out: a strategy
        must not resume with half of its values.
        """
        built = self.__dict__.get("_built")
        if built is None:
            return ()
        blocked = _constructor_param_names(type(self))
        names = []
        for name, value in vars(self).items():
            if name == "_built" or name in blocked:
                continue
            if _is_absolute_bar_index_name(name):
                continue
            # ndarray == returns an array; its truth value raises.
            # A failed compare is unsavable, same as a list of bars:
            # fall back to the implicit names instead of raising.
            try:
                unchanged = (
                    name in built and type(built[name]) is type(value)
                    and built[name] == value
                )
            except Exception:
                return ()
            if unchanged:
                continue
            if _encode_state_value(value) is _UNSAVABLE:
                return ()
            names.append(name)
        return tuple(names)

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
        """JSON-serializable runtime state for the effective field names.

        ``OrderSide`` values are encoded as ``{"__enum__": "OrderSide",
        "value": ...}``, dates as ``{"__date__": ...}``. Constructor
        parameters are omitted. With empty ``STATE_FIELDS``, the
        ``IMPLICIT_STATE_FIELDS`` and the changed values are considered.
        """
        blocked = _constructor_param_names(type(self))
        names = self._effective_state_fields()
        if not self.STATE_FIELDS:
            try:
                names = (*names, *self._changed_names())
            except Exception:
                # Implicit save falls back to the pre-#553 names.
                names = self._effective_state_fields()
        out: dict = {}
        for name in names:
            if name in blocked or not hasattr(self, name):
                continue
            if not self.STATE_FIELDS and _is_absolute_bar_index_name(name):
                continue
            value = _encode_state_value(getattr(self, name))
            if value is not _UNSAVABLE:
                out[name] = value
        return out

    def restore_state(self, state: dict | None) -> None:
        """Set the effective state fields from ``get_state``.

        Every other key is ignored. A constructor parameter is never set,
        even when it is listed in ``STATE_FIELDS``. Without
        ``STATE_FIELDS``, an instance that went through ``note_built``
        takes every saved value: the caller has checked the class.
        """
        if not isinstance(state, dict):
            return
        allowed = set(self._effective_state_fields())
        if not self.STATE_FIELDS and self.__dict__.get("_built") is not None:
            allowed.update(state)
        blocked = _constructor_param_names(type(self)) | {"_built"}
        for name, value in state.items():
            if name not in allowed or name in blocked:
                continue
            if not self.STATE_FIELDS and _is_absolute_bar_index_name(name):
                continue
            value = _decode_state_value(value)
            if value is not _UNSAVABLE:
                setattr(self, name, value)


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
