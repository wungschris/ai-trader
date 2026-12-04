"""Persistent forward-test ledger for the locked US30 monitor."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from core.models import AppSettings, TickData
from core.strategies.base import StrategyResult


class PaperMonitor:
    def __init__(
        self, settings: AppSettings, path: Path = Path("data/us30_monitor.sqlite3")
    ):
        self.last_status = None
        self.settings = settings
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        config = settings.model_dump(mode="json")
        fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True).encode())
        root = Path(__file__).resolve().parents[1]
        for source in (
            "core/strategies/dee2.py",
            "services/engine.py",
            "services/paper_monitor.py",
        ):
            fingerprint.update((root / source).read_bytes())
        if settings.strategy.params.get("execution") == "oanda_demo_jev":
            for source in ("services/demo_execution.py", "services/jev_trial.py", "services/us30_outcomes.py", "core/live_broker.py", "core/mt5_client.py"):
                fingerprint.update((root / source).read_bytes())
        self.version = "US30-breakout-" + fingerprint.hexdigest()[:12]
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS versions(version TEXT PRIMARY KEY, config TEXT);
                CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, version TEXT,
                    utc TEXT, event TEXT, detail TEXT);
                CREATE INDEX IF NOT EXISTS event_version ON events(version,id);
                CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, version TEXT,
                    opened TEXT, candle INTEGER, side TEXT, entry REAL, sl REAL, tp REAL,
                    lots REAL, closed TEXT, exit REAL, pnl REAL, close_reason TEXT, close_bar INTEGER,
                    UNIQUE(version,candle));
                CREATE UNIQUE INDEX IF NOT EXISTS one_open ON trades(version) WHERE closed IS NULL;
            """)
            db.execute(
                "INSERT OR IGNORE INTO versions VALUES (?,?)",
                (self.version, json.dumps(config)),
            )

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def event(
        self, db: sqlite3.Connection, now: datetime, kind: str, detail: dict
    ) -> None:
        db.execute(
            "INSERT INTO events(version,utc,event,detail) VALUES (?,?,?,?)",
            (self.version, now.isoformat(), kind, json.dumps(detail, default=str)),
        )

    def status(self, now: datetime, message: str) -> None:
        key = (now.strftime("%Y-%m-%dT%H:%M"), message)
        if key != self.last_status:
            with closing(self.connect()) as db, db:
                self.event(db, now, "monitor status", {"message": message})
            self.last_status = key

    def mark(
        self, now: datetime, tick: TickData, allowed: bool
    ) -> tuple[float, int, int | None, float]:
        """Settle using sampled executable quotes. Return current paper risk state."""
        with closing(self.connect()) as db, db:
            trade = db.execute(
                "SELECT * FROM trades WHERE version=? AND closed IS NULL",
                (self.version,),
            ).fetchone()
            if trade and tick.bid > 0 and tick.ask >= tick.bid:
                sign = 1 if trade["side"] == "BUY" else -1
                price = tick.bid if sign == 1 else tick.ask
                stop = sign * (price - trade["sl"]) <= 0
                target = sign * (price - trade["tp"]) >= 0
                if (
                    stop
                    or target
                    or not allowed
                    or trade["opened"][:10] != now.date().isoformat()
                ):
                    reason = "stop" if stop else "target" if target else "session exit"
                    fill = trade["tp"] if target else price - sign * 0.5
                    pnl = round(
                        sign
                        * (fill - trade["entry"])
                        * trade["lots"]
                        * self.point_value,
                        2,
                    )
                    db.execute(
                        "UPDATE trades SET closed=?,exit=?,pnl=?,close_reason=?,close_bar=? WHERE id=?",
                        (
                            now.isoformat(),
                            fill,
                            pnl,
                            reason,
                            int(tick.timestamp.timestamp()),
                            trade["id"],
                        ),
                    )
                    self.event(
                        db,
                        now,
                        "paper exit",
                        {
                            "id": trade["id"],
                            "quote": price,
                            "fill": fill,
                            "pnl_aud": pnl,
                            "reason": reason,
                        },
                    )
                    trade = None
            total, today, last = db.execute(
                "SELECT coalesce(sum(pnl),0),coalesce(sum(CASE WHEN substr(closed,1,10)=? THEN pnl END),0),max(close_bar) FROM trades WHERE version=?",
                (now.date().isoformat(), self.version),
            ).fetchone()
            return 1000 + total, int(trade is not None), last, today

    @property
    def point_value(self) -> float:
        return self.settings.strategy.params["symbol_config"][
            "value_per_index_point_per_lot_usd"
        ]

    def evaluate(
        self,
        now: datetime,
        tick: TickData,
        candle: int | None,
        result: StrategyResult,
        balance: float,
        today: float,
        ema: float | None,
    ) -> None:
        side = result.action.value.upper()
        detail = {
            "reason": result.reason,
            "side": side,
            "quote": tick.model_dump(mode="json"),
            "candle": candle,
            "ema": ema,
            "balance_aud": balance,
            "daily_pnl_aud": today,
            "metadata": result.metadata,
        }
        with closing(self.connect()) as db, db:
            if side not in ("BUY", "SELL"):
                self.event(db, now, "hold", detail)
                return
            plan = result.metadata.get("plan") or {}
            sign = 1 if side == "BUY" else -1
            quote = tick.ask if sign == 1 else tick.bid
            opposite = tick.bid if sign == 1 else tick.ask
            fill = quote + sign * 0.5
            sl = round(float(plan.get("sl") or 0), 1)
            tp = round(float(plan.get("tp") or 0), 1)
            distance = sign * (quote - sl)
            spread = tick.ask - tick.bid
            start_balance = balance - today
            params = self.settings.strategy.params
            why = ""
            if not plan or tick.bid <= 0 or spread < 0 or not (sl > 0 and tp > 0):
                why = "Invalid plan or quote"
            elif (
                today <= -start_balance * self.settings.risk.daily_loss_limit_pct
                or today >= start_balance * self.settings.risk.daily_profit_limit_pct
            ):
                why = "Daily limit"
            elif (
                spread > params["max_spread"] * 0.1 + 1e-8
                or spread > distance * params["max_spread_stop_ratio"] + 1e-8
            ):
                why = "Spread limit"
            elif (
                min(sign * (opposite - sl), sign * (tp - opposite)) < 0.5 - 1e-8
                or sign * (tp - fill) <= 0
            ):
                why = "Stop or target distance"
            else:
                max_size = (
                    balance
                    * params["max_account_risk_pct"]
                    / (self.point_value * sign * (fill - sl))
                )
                lots = (
                    math.floor(
                        100 * min(self.settings.volume, plan["lots"], max_size) + 1e-9
                    )
                    / 100
                )
                if lots < 0.01:
                    why = "Below minimum volume"
                else:
                    row = db.execute(
                        "INSERT OR IGNORE INTO trades(version,opened,candle,side,entry,sl,tp,lots) VALUES(?,?,?,?,?,?,?,?)",
                        (
                            self.version,
                            now.isoformat(),
                            candle,
                            side,
                            fill,
                            sl,
                            tp,
                            lots,
                        ),
                    )
                    if row.rowcount:
                        detail.update(
                            id=row.lastrowid, entry=fill, sl=sl, tp=tp, lots=lots
                        )
                    else:
                        why = "Duplicate signal or open trade"
            detail["decision"] = why or "paper entry"
            self.event(db, now, "skipped" if why else "paper entry", detail)

    def history(self, before: int = 0, version: str | None = None) -> dict:
        version = version or self.version
        with closing(self.connect()) as db:
            summary = db.execute(
                "SELECT count(pnl) closed, coalesce(sum(pnl>0),0) wins, coalesce(round(sum(pnl),2),0) pnl_aud FROM trades WHERE version=?",
                (version,),
            ).fetchone()
            events = db.execute(
                "SELECT * FROM events WHERE version=? AND (?=0 OR id<?) ORDER BY id DESC LIMIT 51",
                (version, before, before),
            ).fetchall()
            trades = db.execute(
                "SELECT * FROM trades WHERE version=? ORDER BY id DESC LIMIT 50",
                (version,),
            ).fetchall()
            versions = [
                r[0]
                for r in db.execute(
                    "SELECT version FROM versions WHERE version=? OR version IN (SELECT DISTINCT version FROM events) ORDER BY rowid DESC",
                    (self.version,),
                )
            ]
            config = db.execute(
                "SELECT config FROM versions WHERE version=?", (version,)
            ).fetchone()
        return {
            "version": version,
            "versions": versions,
            "config": json.loads(config[0]) if config else None,
            "summary": dict(summary),
            "trades": [dict(r) for r in trades],
            "events": [
                {**dict(r), "detail": json.loads(r["detail"])} for r in events[:50]
            ],
            "next_before": events[49]["id"] if len(events) > 50 else None,
        }
