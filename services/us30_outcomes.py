"""Forward measurements on US30 executable bid/ask quotes, independent of order submission."""

from __future__ import annotations

import itertools
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import MetaTrader5 as mt5

from core.models import TickData
from services.engine import TradingEngine
from services.jev_trial import candidate


class Outcomes:
    def __init__(self, version: str, path: Path = Path("data/us30_outcomes.sqlite3")):
        self.path = path
        self.version = version
        self.last_bar = None
        self.opening = None
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS outcomes(version TEXT, kind TEXT, bar INTEGER,
                side TEXT, entry REAL, sl REAL, tp REAL, start_ms INTEGER, end_ms INTEGER,
                opening_cross INTEGER, score REAL, status TEXT DEFAULT 'pending',
                mfe REAL, mae REAL, exit_points REAL, outcome TEXT, PRIMARY KEY(version,kind,bar))""")

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def track(
        self,
        version: str,
        kind: str,
        bar: int,
        side: str,
        entry: float,
        sl: float,
        tp: float,
        start: datetime,
        end: datetime,
        cross: bool | None = None,
        score: float | None = None,
    ) -> None:
        with closing(self.connect()) as db, db:
            db.execute(
                """INSERT OR IGNORE INTO outcomes(version,kind,bar,side,entry,sl,tp,
                start_ms,end_ms,opening_cross,score) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    version,
                    kind,
                    bar,
                    side,
                    entry,
                    sl,
                    tp,
                    round(start.timestamp() * 1000),
                    round(end.timestamp() * 1000),
                    cross,
                    score,
                ),
            )

    def track_plan(
        self,
        bar: int,
        side: str,
        req: dict,
        quote: TickData,
        end: datetime,
        score: float,
        version: str,
    ) -> None:
        self.track(
            version,
            "DEE2",
            bar,
            side,
            req["price"],
            req["sl"],
            req["tp"],
            quote.timestamp,
            end,
            score=score,
        )

    def opening_range(
        self, engine: TradingEngine, now: datetime
    ) -> tuple[float, float, int] | None:
        day = now.astimezone(ZoneInfo("America/New_York")).date()
        start = datetime.combine(
            day, time(9, 30), ZoneInfo("America/New_York")
        ).astimezone(UTC)
        end = start + timedelta(minutes=15)
        if now < end:
            return None
        if self.opening and self.opening[0] == day:
            return self.opening[1:]
        bars = engine.mt5_client.get_rates_range(
            "US30", "M1", start, end - timedelta(seconds=1)
        )
        if [b["time"] for b in bars] != list(
            range(int(start.timestamp()), int(end.timestamp()), 60)
        ):
            return None
        self.opening = (
            day,
            min(b["low"] for b in bars),
            max(b["high"] for b in bars),
            int(end.timestamp()),
        )
        return self.opening[1:]

    def observe(
        self, engine: TradingEngine, now: datetime, tick: TickData, allowed: bool
    ) -> None:
        self.settle(engine.mt5_client.broker_time_offset, now)
        bars = engine.latest_rates
        if not allowed or not bars or self.last_bar == bars[-1]["time"]:
            return
        s = candidate(
            bars, engine.latest_ema_60d, tick, now, engine.settings.scheduler.end_time
        )
        if not s:
            return
        self.last_bar = bars[-1]["time"]
        opening = self.opening_range(engine, now)
        if not opening or self.last_bar < opening[2]:
            return
        lo, hi, _ = opening
        buy = s["side"] == "BUY"
        previous, current = bars[-2]["close"], bars[-1]["close"]
        cross = lo <= previous <= hi and (current > hi if buy else current < lo)
        entry = tick.ask if buy else tick.bid
        sign = 1 if buy else -1
        distance = sign * (entry - s["stop"])
        if (
            distance <= 0
            or s["overlap_fraction"] > 0.5
            or tick.spread > distance / 3
            or s["lots"] <= 0
        ):
            return
        end = datetime.combine(
            now.date(), time.fromisoformat(engine.settings.scheduler.end_time), UTC
        )
        self.track(
            self.version,
            "Two candles",
            self.last_bar,
            s["side"],
            entry,
            s["stop"],
            entry + sign * 1.7 * distance,
            tick.timestamp,
            end,
            cross=cross,
        )

    def settle(self, offset: int, now: datetime) -> None:
        with closing(self.connect()) as db, db:
            for row in db.execute(
                "SELECT * FROM outcomes WHERE status='pending' AND start_ms+905000<? LIMIT 5",
                (int(now.timestamp() * 1000),),
            ).fetchall():
                start = row["start_ms"]
                raw_start = start + offset * 1000
                ticks = mt5.copy_ticks_range(
                    "US30",
                    datetime.fromtimestamp(raw_start / 1000, UTC),
                    datetime.fromtimestamp(raw_start / 1000 + 901, UTC),
                    mt5.COPY_TICKS_ALL,
                )
                if ticks is None:
                    continue
                points = [
                    (
                        int(t["time_msc"]) - offset * 1000,
                        float(t["bid"]),
                        float(t["ask"]),
                    )
                    for t in ticks
                    if raw_start <= t["time_msc"] <= raw_start + 900000
                    and 0 < t["bid"] <= t["ask"]
                ]
                stamps = [start] + [p[0] for p in points] + [start + 900000]
                where = (row["version"], row["kind"], row["bar"])
                if not points or any(
                    b - a > 30000 or b < a for a, b in itertools.pairwise(stamps)
                ):
                    db.execute(
                        "UPDATE outcomes SET status='tick coverage incomplete' WHERE version=? AND kind=? AND bar=?",
                        where,
                    )
                    continue
                buy = row["side"] == "BUY"
                sign = 1 if buy else -1
                moves = []
                outcome = None
                for stamp, bid, ask in points:
                    price = bid if buy else ask
                    move = sign * (price - row["entry"])
                    moves.append(move)
                    if outcome is None:
                        if stamp >= row["end_ms"]:
                            outcome = "session end"
                        elif sign * (price - row["sl"]) <= 0:
                            outcome = "stop"
                        elif sign * (price - row["tp"]) >= 0:
                            outcome = "target"
                        if outcome:
                            exit_points = move
                if not outcome:
                    outcome, exit_points = "15 minutes", moves[-1]
                db.execute(
                    """UPDATE outcomes SET status='complete',mfe=?,mae=?,exit_points=?,outcome=?
                    WHERE version=? AND kind=? AND bar=?""",
                    (
                        max(0, max(moves)),
                        max(0, -min(moves)),
                        exit_points,
                        outcome,
                        *where,
                    ),
                )

    def report(self) -> dict:
        with closing(self.connect()) as db:
            rows = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM outcomes WHERE version=? ORDER BY bar DESC",
                    (self.version,),
                )
            ]
        complete = [r for r in rows if r["status"] == "complete"]
        plans = [r for r in complete if r["kind"] == "DEE2"]
        kept = [r for r in plans if r["score"] >= 0.5]

        def stats(rows):
            return {
                "count": len(rows),
                "mean_points": sum(r["exit_points"] for r in rows) / len(rows)
                if rows
                else None,
            }

        two = [r for r in complete if r["kind"] == "Two candles"]
        return {
            "dee2": stats(plans),
            "jev": stats(kept),
            "two": stats(two),
            "opening": stats([r for r in two if r["opening_cross"]]),
            "baseline_points": len(kept) * stats(plans)["mean_points"]
            if kept
            else None,
            "jev_points": sum(r["exit_points"] for r in kept) if kept else None,
            "latest": rows[:50],
        }
