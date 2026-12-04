"""Server-Sent Events endpoints for live updates."""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from services.engine import TradingEngine


router = APIRouter(prefix="/stream", tags=["stream"])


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


def _format_sse(data: str) -> bytes:
    return f"data: {data}\n\n".encode("utf-8")


def _format_keepalive() -> bytes:
    return b": keep-alive\n\n"


STREAM_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


@router.get("/ticks")
async def stream_ticks(request: Request):
    engine = _engine(request)

    async def event_generator():
        last_payload = None
        last_emit = 0.0
        try:
            yield _format_keepalive()
            last_emit = asyncio.get_running_loop().time()
            while True:
                if await request.is_disconnected():
                    break
                now = asyncio.get_running_loop().time()
                tick = engine.get_tick_snapshot()
                if tick:
                    payload = tick.model_dump()
                    payload["timestamp"] = payload["timestamp"].isoformat()
                    payload.update(engine.get_indicator_snapshot())
                    payload.update(_spread_payload(request, tick))
                    if payload != last_payload:
                        last_payload = payload
                        yield _format_sse(json.dumps(payload))
                        last_emit = now
                if now - last_emit >= 15:
                    yield _format_keepalive()
                    last_emit = now
                await asyncio.sleep(1)
        except asyncio.CancelledError:  # occurs during shutdown
            return

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=STREAM_HEADERS)


@router.get("/positions")
async def stream_positions(request: Request):
    engine = _engine(request)

    async def event_generator():
        last_emit = 0.0
        try:
            yield _format_keepalive()
            last_emit = asyncio.get_running_loop().time()
            while True:
                if await request.is_disconnected():
                    break
                positions = engine.get_positions_snapshot()
                live = [pos.model_dump(mode="json") for pos in positions["live"]]
                data = json.dumps({"live": live})
                yield _format_sse(data)
                last_emit = asyncio.get_running_loop().time()
                await asyncio.sleep(2)
                now = asyncio.get_running_loop().time()
                if now - last_emit >= 15:
                    yield _format_keepalive()
                    last_emit = now
        except asyncio.CancelledError:
            return

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=STREAM_HEADERS)


@router.get("/logs")
async def stream_logs(request: Request):
    log_store = request.app.state.log_store

    async def event_generator():
        last_id = 0
        last_emit = 0.0
        try:
            yield _format_keepalive()
            last_emit = asyncio.get_running_loop().time()
            while True:
                if await request.is_disconnected():
                    break
                entries = log_store.list_since(last_id)
                if entries:
                    last_id = entries[-1]["id"]
                    yield _format_sse(json.dumps(entries))
                    last_emit = asyncio.get_running_loop().time()
                now = asyncio.get_running_loop().time()
                if now - last_emit >= 15:
                    yield _format_keepalive()
                    last_emit = now
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            return

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=STREAM_HEADERS)
