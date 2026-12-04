"""Utility to load strategy classes dynamically."""
from __future__ import annotations

from typing import Any, Dict

from .models import StrategyName


def load_strategy(name: StrategyName, symbol: str, params: Dict[str, Any], logger):
    from .strategies.dee import DeeStrategy
    from .strategies.dee2 import Dee2Strategy

    mapping = {
        StrategyName.DEE: DeeStrategy,
        StrategyName.DEE2: Dee2Strategy,
    }
    strategy_cls = mapping.get(name, DeeStrategy)
    return strategy_cls(symbol=symbol, params=params or {}, logger=logger)
