"""REST API routes for the trading dashboard."""
from __future__ import annotations

from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, Request

from services.engine import TradingEngine


router = APIRouter(prefix="/api", tags=["api"])


def _engine(request: Request) -> TradingEngine:
    return request.app.state.engine


def _spread_payload(request: Request, tick) -> dict:
    mt5_client = request.app.state.mt5_client
    point = mt5_client.get_symbol_point(tick.symbol)
    tick_size = mt5_client.get_symbol_trade_tick_size(tick.symbol)
    payload: dict = {}
    if point:
        payload["spread_points"] = tick.spread / point
        payload["point_size"] = point
    if tick_size:
        payload["spread_index_points"] = tick.spread / tick_size
        payload["index_point_size"] = tick_size
    if point and tick_size:
        payload["points_per_index"] = tick_size / point
    return payload


@router.get("/evidence")
async def api_evidence():
    """Backtest evidence for the GapFade strategy (tools/gapfade_backtest.py)."""
    from core.strategies.gapfade import load_evidence

    data = load_evidence()
    if data is None:
        raise HTTPException(
            status_code=404,
            detail="No evidence yet: run python tools/gapfade_backtest.py",
        )
    return data


@router.get("/status")
async def api_status(request: Request):
    engine = _engine(request)
    status = engine.get_status()
    account = engine.get_account_snapshot()
    return {"status": status.model_dump(), "account": account}


@router.get("/tick")
def api_tick(request: Request, quote_only: bool = False):
    engine = _engine(request)
    # The engine owns terminal attachment and symbol selection. A display read can
    # continue while the strategy waits for Jev or runs its order checks.
    tick = None
    if engine.get_tick_snapshot() is not None:
        tick = request.app.state.mt5_client.read_selected_tick(engine.settings.symbol)
    if tick is None:
        return {"tick": None}
    payload = tick.model_dump(mode="json")
    payload.update(engine.get_indicator_snapshot())
    if not quote_only:
        payload.update(_spread_payload(request, tick))
    return {"tick": payload}


@router.get("/positions")
async def api_positions(request: Request):
    engine = _engine(request)
    positions = engine.get_positions_snapshot()
    live = [pos.model_dump(mode="json") for pos in positions["live"]]
    return {"live": live}


@router.get("/logs")
async def api_logs(request: Request, since: int = 0):
    log_store = request.app.state.log_store
    entries = log_store.dump()
    last_id = entries[-1]["id"] if entries else 0
    reset = since > last_id
    if not reset:
        entries = [entry for entry in entries if entry["id"] > since]
    return {"entries": entries, "last_id": last_id, "reset": reset}


@router.get("/rates")
async def api_rates(request: Request):
    engine = _engine(request)
    snapshot = engine.get_rates_snapshot()
    payload = []
    for row in snapshot.get("rates") or []:
        ts = row.get("time")
        if isinstance(ts, (int, float)):
            ts = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        payload.append(
            {
                "time": ts,
                "open": row.get("open"),
                "high": row.get("high"),
                "low": row.get("low"),
                "close": row.get("close"),
            }
        )
    return {
        "rates": payload,
        "timeframe": snapshot.get("timeframe"),
        "lookback": snapshot.get("lookback"),
        "updated_at": snapshot.get("updated_at"),
        "trend_window": snapshot.get("trend_window"),
        "trend_ema": snapshot.get("trend_ema"),
        "trend_sma": snapshot.get("trend_sma"),
        "trend_sentiment": snapshot.get("trend_sentiment"),
        "trend_ema_series": snapshot.get("trend_ema_series") or [],
        "trend_sma_series": snapshot.get("trend_sma_series") or [],
        "ema60_value": snapshot.get("ema60_value"),
        "ema60_sentiment": snapshot.get("ema60_sentiment"),
        "sentiment_agree": snapshot.get("sentiment_agree"),
        "last_close": snapshot.get("last_close"),
        "strategy_action": snapshot.get("strategy_action"),
        "strategy_reason": snapshot.get("strategy_reason"),
        "strategy_plan": snapshot.get("strategy_plan"),
        "strategy_checklist": snapshot.get("strategy_checklist"),
        "strategy_at": snapshot.get("strategy_at"),
        "count": len(payload),
    }


@router.get("/symbols")
async def api_symbols(request: Request):
    mt5_client = request.app.state.mt5_client
    if not mt5_client.ensure_initialized():
        raise HTTPException(status_code=500, detail="MT5 is not initialized")
    return {"symbols": mt5_client.list_symbols()}


@router.get("/settings")
async def api_get_settings(request: Request):
    engine = _engine(request)
    return engine.get_settings().model_dump()
