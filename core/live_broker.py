"""Live trading broker wrapper that enforces safety checks."""
from __future__ import annotations

from decimal import Decimal
from math import isfinite
from typing import Dict, Optional

from .models import MAX_TRADE_RISK_PCT, TradeAction
from .mt5_client import MT5Client

try:
    import MetaTrader5 as mt5
except ImportError:  # pragma: no cover
    mt5 = None


class LiveBroker:
    def __init__(self, client: MT5Client, logger):
        self.client = client
        self.logger = logger
        self.filling_modes = [
            getattr(mt5, "ORDER_FILLING_IOC", None),
            getattr(mt5, "ORDER_FILLING_FOK", None),
            getattr(mt5, "ORDER_FILLING_RETURN", None),
        ] if mt5 else []

    def _build_request(
        self,
        symbol: str,
        action: TradeAction,
        volume: float,
        price: float,
        deviation: int,
        filling: Optional[int],
        stop_loss: Optional[float],
        take_profit: Optional[float],
    ) -> Dict[str, object]:
        order_type = getattr(mt5, "ORDER_TYPE_BUY", 0) if action == TradeAction.BUY else getattr(mt5, "ORDER_TYPE_SELL", 1)
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": volume,
            "type": order_type,
            "price": price,
            "deviation": deviation,
            "magic": 880055,
            "comment": "mt5-web-trader",
            "type_time": mt5.ORDER_TIME_GTC,
        }
        if filling is not None:
            request["type_filling"] = filling
        if stop_loss is not None:
            request["sl"] = stop_loss
        if take_profit is not None:
            request["tp"] = take_profit
        return request

    def _candidate_filling_modes(self, symbol: str) -> list[Optional[int]]:
        modes: list[Optional[int]] = []
        info = mt5.symbol_info(symbol)
        symbol_mode = None
        if info is not None:
            symbol_mode = getattr(info, "filling_mode", None)
            if symbol_mode is None:
                symbol_mode = getattr(info, "trade_fill_mode", None)
        if symbol_mode is not None:
            modes.append(int(symbol_mode))
        for mode in self.filling_modes:
            if mode is None:
                continue
            if mode not in modes:
                modes.append(mode)
        if None not in modes:
            modes.append(None)
        return modes

    def _risk_checked_order(
        self,
        symbol: str,
        action: TradeAction,
        volume: float,
        bid: float,
        ask: float,
        stop_loss: float | None,
        take_profit: float | None,
        risk_pct: float,
        balance: float,
    ) -> tuple[float, float, float]:
        info = mt5.symbol_info(symbol)
        if info is None or not 0 < risk_pct <= MAX_TRADE_RISK_PCT or not isfinite(balance) or balance <= 0:
            raise RuntimeError("Invalid account risk or symbol data")
        if not all(value is not None and isfinite(value) and value > 0 for value in (volume, stop_loss, take_profit)):
            raise RuntimeError("Risk-capped entries require a valid volume, stop and target")

        tick_size = Decimal(str(info.trade_tick_size))
        step = Decimal(str(info.volume_step))
        minimum = Decimal(str(info.volume_min))
        maximum = Decimal(str(info.volume_max))
        if min(tick_size, step, minimum, maximum) <= 0:
            raise RuntimeError("Invalid broker tick size or volume limits")

        def align(price: float) -> float:
            return float(round(Decimal(str(price)) / tick_size) * tick_size)

        assert stop_loss is not None and take_profit is not None
        stop_loss, take_profit = align(stop_loss), align(take_profit)
        buy = action == TradeAction.BUY
        entry, exit_quote = (ask, bid) if buy else (bid, ask)
        sign = 1 if buy else -1
        minimum_distance = max(float(tick_size), info.trade_stops_level * info.point)
        stop_distance = (exit_quote - stop_loss) * sign
        target_distance = (take_profit - exit_quote) * sign
        if min(stop_distance, target_distance) + 1e-9 < minimum_distance:
            raise RuntimeError("Stop or target is too close to the executable exit quote")
        if (take_profit - entry) * sign <= 0:
            raise RuntimeError("Target does not clear the entry quote")

        order_type = mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL
        minimum_loss = mt5.order_calc_profit(order_type, symbol, float(minimum), entry, stop_loss)
        if minimum_loss is None or not isfinite(minimum_loss) or minimum_loss >= 0:
            raise RuntimeError("Could not value stop loss in account currency")
        budget = Decimal(str(balance)) * Decimal(str(risk_pct))
        max_volume = min(Decimal(str(volume)), maximum, budget * minimum / Decimal(str(-minimum_loss)))
        if max_volume < minimum:
            raise RuntimeError("Broker minimum volume exceeds this order's risk or volume cap")
        sized = float(minimum + ((max_volume - minimum) // step) * step)
        loss = mt5.order_calc_profit(order_type, symbol, sized, entry, stop_loss)
        if loss is None or not isfinite(loss) or loss >= 0 or Decimal(str(-loss)) > budget:
            raise RuntimeError("Final order size exceeds the account risk budget")
        return sized, stop_loss, take_profit

    def execute_trade(
        self,
        symbol: str,
        action: TradeAction,
        volume: float,
        deviation: int = 20,
        stop_loss: Optional[float] = None,
        take_profit: Optional[float] = None,
        max_account_risk_pct: float | None = None,
    ) -> Dict[str, object]:
        if mt5 is None:
            raise RuntimeError("MetaTrader5 package is not installed")
        if not self.client.ensure_initialized():
            raise RuntimeError("MT5 terminal not initialized")
        if not self.client.terminal_trading_allowed():
            raise RuntimeError("Terminal trading disabled")
        account = mt5.account_info()
        if account is None or not account.trade_allowed or not account.trade_expert:
            raise RuntimeError("Account does not allow algorithmic trading")
        if not self.client.validate_symbol_for_trading(symbol):
            raise RuntimeError(f"Symbol {symbol} not tradeable")
        tick = self.client.get_tick(symbol)
        if tick is None or not all(isfinite(price) and price > 0 for price in (tick.bid, tick.ask)):
            raise RuntimeError("No tick data available")
        price = tick.ask if action == TradeAction.BUY else tick.bid
        if price <= 0:
            raise RuntimeError("Invalid price from tick")
        if max_account_risk_pct is None:
            normalized_volume = self.client.normalize_volume(symbol, volume)
            if normalized_volume is None:
                raise RuntimeError("Volume could not be normalized")
        else:
            normalized_volume, stop_loss, take_profit = self._risk_checked_order(
                symbol, action, volume, tick.bid, tick.ask, stop_loss, take_profit,
                max_account_risk_pct, account.balance,
            )

        for filling in self._candidate_filling_modes(symbol):
            request = self._build_request(
                symbol,
                action,
                normalized_volume,
                price,
                deviation,
                filling,
                stop_loss,
                take_profit,
            )
            if max_account_risk_pct is not None:
                check = mt5.order_check(request)
                if check is None:
                    raise RuntimeError("Broker could not check the order")
                if check.retcode == mt5.TRADE_RETCODE_INVALID_FILL:
                    continue
                if check.retcode != 0:
                    raise RuntimeError(f"Broker rejected order check: {check.comment}")
            result = mt5.order_send(request)
            if result is None:
                self.logger.error("order_send returned None: %s", self.client.last_error())
                raise RuntimeError("Order outcome unknown. Reconcile with MT5 before retrying.")
            self.logger.info("Live order retcode %s", result.retcode)
            success_codes = {
                getattr(mt5, "TRADE_RETCODE_DONE", 10009),
                getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010),
                getattr(mt5, "TRADE_RETCODE_PLACED", 10008),
            }
            if result.retcode in success_codes:
                return {"status": "filled", "ticket": result.order, "retcode": result.retcode}
            invalid_fill = getattr(mt5, "TRADE_RETCODE_INVALID_FILL", 10030)
            if result.retcode in (invalid_fill, 10030):
                if filling is None:
                    self.logger.warning("Unsupported default filling mode, retrying")
                else:
                    self.logger.warning("Unsupported filling mode %s, retrying", filling)
                continue
            raise RuntimeError(f"Live trade failed with retcode {result.retcode}")
        raise RuntimeError("All filling modes failed for live trade")

    def close_position(self, ticket: int, symbol: str, volume: float, deviation: int = 20) -> Dict[str, object]:
        if mt5 is None:
            raise RuntimeError("MetaTrader5 package is not installed")
        if not self.client.ensure_initialized():
            raise RuntimeError("MT5 terminal not initialized")
        if not self.client.terminal_trading_allowed():
            raise RuntimeError("Terminal trading disabled")
        account = mt5.account_info()
        if account is None or not account.trade_allowed or not account.trade_expert:
            raise RuntimeError("Account does not allow algorithmic trading")
        if not self.client.validate_symbol_for_trading(symbol):
            raise RuntimeError(f"Symbol {symbol} not tradeable")
        info = mt5.positions_get(ticket=ticket)
        if not info:
            raise RuntimeError(f"Position {ticket} not found")
        position = info[0]
        close_symbol = position.symbol or symbol
        tick = self.client.get_tick(close_symbol)
        if tick is None or not all(isfinite(price) and price > 0 for price in (tick.bid, tick.ask)):
            raise RuntimeError("No tick data available for close")
        pos_type_buy = getattr(mt5, "POSITION_TYPE_BUY", 0)
        order_type = getattr(mt5, "ORDER_TYPE_SELL", 1) if position.type == pos_type_buy else getattr(mt5, "ORDER_TYPE_BUY", 0)
        price = tick.bid if position.type == pos_type_buy else tick.ask
        if price <= 0:
            raise RuntimeError("Invalid price from tick")
        normalized_volume = self.client.normalize_volume(close_symbol, volume)
        if normalized_volume is None:
            raise RuntimeError("Unable to normalize volume for close")

        for filling in self._candidate_filling_modes(close_symbol):
            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "position": int(ticket),
                "symbol": close_symbol,
                "volume": normalized_volume,
                "type": order_type,
                "price": price,
                "deviation": deviation,
                "magic": 880055,
                "comment": "mt5-web-trader",
                "type_time": mt5.ORDER_TIME_GTC,
            }
            if filling is not None:
                request["type_filling"] = filling
            result = mt5.order_send(request)
            if result is None:
                self.logger.error("order_send returned None: %s", self.client.last_error())
                raise RuntimeError("Order outcome unknown. Reconcile with MT5 before retrying.")
            self.logger.info("Live order retcode %s", result.retcode)
            success_codes = {
                getattr(mt5, "TRADE_RETCODE_DONE", 10009),
                getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010),
                getattr(mt5, "TRADE_RETCODE_PLACED", 10008),
            }
            if result.retcode in success_codes:
                return {"status": "filled", "ticket": result.order, "retcode": result.retcode}
            invalid_fill = getattr(mt5, "TRADE_RETCODE_INVALID_FILL", 10030)
            if result.retcode in (invalid_fill, 10030):
                if filling is None:
                    self.logger.warning("Unsupported default filling mode, retrying")
                else:
                    self.logger.warning("Unsupported filling mode %s, retrying", filling)
                continue
            raise RuntimeError(f"Live close failed with retcode {result.retcode}")
        raise RuntimeError("All filling modes failed for live close")
