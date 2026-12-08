"""Utility to load strategy classes dynamically."""
from __future__ import annotations

from typing import Any, Dict

from .models import StrategyName


def load_strategy(name: StrategyName, symbol: str, params: Dict[str, Any], logger):
    strategy_cls = strategy_class(name)
    return strategy_cls(symbol=symbol, params=params or {}, logger=logger)


def strategy_class(name: StrategyName):
    from .strategies.dee import DeeStrategy
    from .strategies.dee2 import Dee2Strategy
    from .strategies.gapchase import GapChaseStrategy
    from .strategies.adaptive import AdaptiveStrategy
    from .strategies.gapfade import GapFadeStrategy

    mapping = {
        StrategyName.DEE: DeeStrategy,
        StrategyName.DEE2: Dee2Strategy,
        StrategyName.GAPCHASE: GapChaseStrategy,
        StrategyName.GAPFADE: GapFadeStrategy,
        StrategyName.ADAPTIVE: AdaptiveStrategy,
    }
    return mapping.get(name, DeeStrategy)
