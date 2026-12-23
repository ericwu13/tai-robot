"""Backtest strategy interface and adapter for existing AbstractStrategy."""

from __future__ import annotations

import inspect
from abc import ABC, abstractmethod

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
    # back to IMPLICIT_STATE_FIELDS so a class that latches ``stop_points``
    # on entry keeps that distance across a mid-position restart.
    # Constructor knobs (``slow``, ``atr_stop_mult``, ``sl_offset``,
    # ``cooldown_bars``) stay out unless a subclass names them in
    # STATE_FIELDS, and even then ``restore_state`` refuses a constructor
    # parameter.
    STATE_FIELDS: tuple[str, ...] = ()
    IMPLICIT_STATE_FIELDS: tuple[str, ...] = ("stop_points",)

    def _effective_state_fields(self) -> tuple[str, ...]:
        """Declared ``STATE_FIELDS``, or ``IMPLICIT_STATE_FIELDS`` when none."""
        return self.STATE_FIELDS if self.STATE_FIELDS else self.IMPLICIT_STATE_FIELDS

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
        "value": ...}``. Constructor parameters are omitted. With empty
        ``STATE_FIELDS``, only ``IMPLICIT_STATE_FIELDS`` are considered.
        """
        blocked = _constructor_param_names(type(self))
        out: dict = {}
        for name in self._effective_state_fields():
            if name in blocked or not hasattr(self, name):
                continue
            value = getattr(self, name)
            if isinstance(value, OrderSide):
                out[name] = {"__enum__": "OrderSide", "value": value.value}
            elif value is None or isinstance(value, (bool, int, float, str)):
                out[name] = value
        return out

    def restore_state(self, state: dict | None) -> None:
        """Set the effective state fields from ``get_state``.

        Every other key is ignored. A constructor parameter is never set,
        even when it is listed in ``STATE_FIELDS``.
        """
        if not isinstance(state, dict):
            return
        allowed = set(self._effective_state_fields())
        blocked = _constructor_param_names(type(self))
        for name, value in state.items():
            if name not in allowed or name in blocked:
                continue
            if isinstance(value, dict) and value.get("__enum__") == "OrderSide":
                try:
                    setattr(self, name, OrderSide(value.get("value")))
                except (ValueError, TypeError):
                    continue
            elif value is None or isinstance(value, (bool, int, float, str)):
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
