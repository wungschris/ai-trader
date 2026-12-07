"""Strategy interfaces and helpers."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List

from ..models import SignalAction


class StrategyResult:
    def __init__(self, action: SignalAction, reason: str = "", metadata: Dict[str, Any] | None = None):
        self.action = action
        self.reason = reason
        self.metadata = metadata or {}

    def to_dict(self) -> Dict[str, Any]:
        return {"action": self.action.value, "reason": self.reason, "metadata": self.metadata}


class Strategy(ABC):
    def __init__(self, symbol: str, params: Dict[str, Any], logger):
        self.symbol = symbol
        self.params = params or {}
        self.logger = logger

    def get_param(self, name: str, default: Any) -> Any:
        return self.params.get(name, default)

    @classmethod
    def required_lookback(cls, params: Dict[str, Any]) -> int:
        """Closed candles the strategy needs; the engine fetches at least this many."""
        return int(params.get("lookback", 200) or 200)

    @abstractmethod
    def evaluate(self, rates: List[Dict[str, Any]], tick) -> StrategyResult:
        raise NotImplementedError
