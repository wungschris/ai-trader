"""Bounded, observational Jev trial using the live monitor's closed US30 candles."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from statistics import median

from dotenv import dotenv_values

from core.models import TickData
from services.engine import TradingEngine

MODEL = "jev-1.14.0"
LIMIT = 12
QUESTION = (
    "Given this US30 two-candle momentum breakout, will the executable exit quote "
    "reach target before stop and before the UTC session ends? Estimate using only the supplied observations."
)


def score_candidate(key: str, state: dict, question: str = QUESTION) -> dict:
    body = {
        "model": MODEL,
        "state": json.dumps(state),
        "questions": {"target_first": {"type": "noul", "instructions": question}},
    }
    with closing(HTTPSConnection("api.typesafe.ai", timeout=8)) as conn:
        conn.request(
            "POST",
            "/v1/systemone",
            json.dumps(body),
            {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"TypeSafe HTTP {response.status}")
        data = json.load(response)
    score = data["answers"]["target_first"]["noul"]
    if (
        isinstance(score, bool)
        or not isinstance(score, (int, float))
        or not 0 <= score <= 1
    ):
        raise ValueError("Invalid Jev score")
    return {"probability": score, "model": data["model"], "usage": data.get("usage")}


def candidate(
    bars: list[dict], ema: float | None, tick: TickData, now: datetime, end_time: str
) -> dict | None:
    if len(bars) < 12 or ema is None or tick.bid <= 0 or tick.ask < tick.bid:
        return None
    a, b = bars[-2:]
    # Broker bars and quotes share a clock. Session decisions use the host UTC clock.
    age = tick.timestamp.timestamp() - int(b["time"]) - 60
    if not 0 <= age <= 5 or int(b["time"]) - int(a["time"]) != 60:
        return None
    direction = 1 if b["close"] > a["high"] else -1 if b["close"] < a["low"] else 0
    if not direction or any(direction * (r["close"] - r["open"]) <= 0 for r in (a, b)):
        return None
    entry = tick.ask + 0.5 if direction == 1 else tick.bid - 0.5
    stop = min(a["low"], b["low"]) if direction == 1 else max(a["high"], b["high"])
    distance = direction * (entry - stop)
    if distance <= 0:
        return None
    overlap = max(0, min(a["high"], b["high"]) - max(a["low"], b["low"]))
    span = max(a["high"], b["high"]) - min(a["low"], b["low"])
    lots = min(0.10, math.floor(100 * 3 / (distance * 1.51)) / 100)
    return {
        "symbol": "US30",
        "side": "BUY" if direction == 1 else "SELL",
        "utc": now.isoformat(),
        "session_end_utc": end_time,
        "bid": tick.bid,
        "ask": tick.ask,
        "entry": entry,
        "stop": stop,
        "target": round(entry + direction * 1.7 * distance, 1),
        "last_two_m1_ohlc": [
            [r[k] for k in ("open", "high", "low", "close")] for r in (a, b)
        ],
        "median_prior_10_m1_range": median(r["high"] - r["low"] for r in bars[-12:-2]),
        "closed_m5_ema14": ema,
        "overlap_fraction": round(overlap / span, 4),
        "spread_stop_ratio": round((tick.ask - tick.bid) / distance, 4),
        "lots": lots,
    }


class JevTrial:
    def __init__(self, path: Path = Path("data/jev_trial.sqlite3")):
        self.path = path
        self.key = next(
            (
                v
                for k, v in dotenv_values(".env", interpolate=False).items()
                if k.lower() == "jev_key" and v
            ),
            None,
        )
        self.jobs: set[asyncio.Task] = set()
        self.last_bar: int | None = None
        self.last_tick: float | None = None
        self.blocked = False
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS candidates (
                bar INTEGER PRIMARY KEY, utc TEXT, model TEXT, question TEXT, state TEXT,
                baseline INTEGER, probability REAL, response_utc TEXT, usage TEXT, error TEXT,
                outcome TEXT, closed_utc TEXT, pnl_aud REAL)""")
            db.execute(
                "UPDATE candidates SET outcome='interrupted' WHERE outcome IS NULL"
            )
            db.execute(
                "UPDATE candidates SET error='Interrupted request' WHERE probability IS NULL AND error IS NULL"
            )

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def report(self) -> dict:
        with closing(self.connect()) as db:
            rows = [
                dict(r)
                for r in db.execute("SELECT * FROM candidates ORDER BY bar DESC")
            ]
        for row in rows:
            row["state"] = json.loads(row["state"])
        return {
            "model": MODEL,
            "limit": LIMIT,
            "enabled": bool(self.key) and not self.blocked,
            "candidates": rows,
        }

    async def request(self, bar: int, state: dict) -> None:
        try:
            result = await asyncio.to_thread(score_candidate, self.key, state)
            with closing(self.connect()) as db, db:
                db.execute(
                    "UPDATE candidates SET probability=?, model=?, usage=?, response_utc=? WHERE bar=?",
                    (
                        result["probability"],
                        result["model"],
                        json.dumps(result["usage"]),
                        datetime.now(UTC).isoformat(),
                        bar,
                    ),
                )
        except (OSError, HTTPException, ValueError, KeyError, TypeError, RuntimeError) as exc:
            message = str(exc) if type(exc) is RuntimeError else type(exc).__name__
            if message in {
                "TypeSafe HTTP 401",
                "TypeSafe HTTP 403",
                "TypeSafe HTTP 402",
                "TypeSafe HTTP 429",
            }:
                self.blocked = True
            with closing(self.connect()) as db, db:
                db.execute("UPDATE candidates SET error=? WHERE bar=?", (message, bar))

    def observe(self, engine: TradingEngine, now: datetime) -> None:
        tick = engine.latest_tick
        if tick is None or tick.symbol != "US30" or not (0 < tick.bid <= tick.ask):
            return
        tick_time = tick.timestamp.timestamp()
        if self.last_tick == tick_time:
            return
        gap = self.last_tick is not None and tick_time - self.last_tick > 10
        self.last_tick = tick_time
        allowed = engine.scheduler.is_allowed(now)
        with closing(self.connect()) as db, db:
            for row in db.execute(
                "SELECT bar,state FROM candidates WHERE outcome IS NULL"
            ).fetchall():
                s = json.loads(row["state"])
                sign = 1 if s["side"] == "BUY" else -1
                px = tick.bid if sign == 1 else tick.ask
                stop = sign * (px - s["stop"]) <= 0
                target = sign * (px - s["target"]) >= 0
                if not (gap or stop or target or not allowed):
                    continue
                outcome = (
                    "quote gap"
                    if gap
                    else "target"
                    if target
                    else "stop"
                    if stop
                    else "session end"
                )
                exit_price = s["target"] if target else px - sign * 0.5
                pnl = (
                    None
                    if gap
                    else round(sign * (exit_price - s["entry"]) * s["lots"] * 1.51, 2)
                )
                db.execute(
                    "UPDATE candidates SET outcome=?,closed_utc=?,pnl_aud=? WHERE bar=?",
                    (outcome, now.isoformat(), pnl, row["bar"]),
                )
            if not allowed or not self.key or self.blocked or not engine.latest_rates:
                return
            bars = engine.latest_rates
            bar = int(bars[-1]["time"])
            if bar == self.last_bar:
                return
            state = candidate(
                bars,
                engine.latest_ema_60d,
                tick,
                now,
                engine.settings.scheduler.end_time,
            )
            if state is None:
                return
            self.last_bar = bar
            if db.execute("SELECT count(*) FROM candidates").fetchone()[0] >= LIMIT:
                return
            baseline = (
                state["overlap_fraction"] <= 0.5
                and state["spread_stop_ratio"] <= 1 / 3
                and state["lots"] > 0
            )
            saved = db.execute(
                "INSERT OR IGNORE INTO candidates(bar,utc,model,question,state,baseline) VALUES(?,?,?,?,?,?)",
                (bar, now.isoformat(), MODEL, QUESTION, json.dumps(state), baseline),
            )
        if saved.rowcount:
            task = asyncio.create_task(self.request(bar, state))
            self.jobs.add(task)
            task.add_done_callback(self.jobs.discard)

    async def run(self, engine: TradingEngine) -> None:
        while True:
            try:
                self.observe(engine, datetime.now(UTC))
            except Exception:
                logging.getLogger(__name__).exception("Jev observation failed")
            await asyncio.sleep(0.5)
