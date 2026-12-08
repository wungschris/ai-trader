"""Execute the locked strategy signal through the connected OANDA demo terminal.

Entries pass the strategy trigger, the Jev score and the local model score, then the
account risk checks: the planned loss stays within ``max_account_risk_pct`` (capped at 5%) of the
balance and the target never exceeds ``max_reward_multiple`` (2x) of the stop distance.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.client import HTTPException
from pathlib import Path
from typing import TYPE_CHECKING

import MetaTrader5 as mt5
from dotenv import dotenv_values

from core.models import TickData, TradeAction
from core.strategies.base import StrategyResult
from core.strategies.gapfade import evidence_headline
from services.jev_trial import MODEL, score_candidate

if TYPE_CHECKING:
    from services.engine import TradingEngine

MAGIC = 308814
TIMEFRAME_SECONDS = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600}
SERVER = "OANDA_AU-Demo-1"
UI_TEST = "Dashboard order test"
QUESTION = (
    "The supplied US30 setup is a run of same-colour M1 candles, a small pullback of the opposite "
    "colour, and a live trigger as the run resumes. What is the "
    "probability the executable exit quote reaches the planned target before the stop, the "
    "time stop and the financing safeguard at financing_exit_utc? Use only the supplied observations."
)
GAP_FADE_QUESTION = (
    "The supplied US30 setup fades the overnight gap at the 09:30 New York cash open: the plan "
    "trades back toward the previous 16:00 close, with a stop 2.5 gap sizes beyond the open and a "
    "15:30 New York time exit. What is the probability the executable exit quote reaches the "
    "planned target before the stop and the time stop? Use only the supplied observations."
)
SCORE_MODES = ("blend", "jev", "local")


def blend_scores(
    jev: float | None, local: float | None, params: dict
) -> tuple[float | None, str]:
    """Combine the Jev and local probabilities according to the preset."""
    mode = str(params.get("score_mode", "blend")).lower()
    if mode not in SCORE_MODES:
        mode = "blend"
    jev_required = bool(params.get("jev_required", False))
    if mode == "jev" or (jev_required and local is None):
        return (jev, "jev") if jev is not None else (None, "Jev score unavailable")
    if mode == "local":
        return (
            (local, "local") if local is not None else (None, "Local model not trained")
        )
    if jev is None and jev_required:
        return None, "Jev score unavailable"
    jev_weight = max(0.0, float(params.get("jev_weight", 0.5)))
    local_weight = max(0.0, float(params.get("local_weight", 0.5)))
    parts = []
    labels = []
    if jev is not None and jev_weight > 0:
        parts.append((jev, jev_weight))
        labels.append("jev")
    if local is not None and local_weight > 0:
        parts.append((local, local_weight))
        labels.append("local")
    if not parts:
        return None, "No score available"
    total = sum(w for _, w in parts)
    return sum(v * w for v, w in parts) / total, "+".join(labels)


def net(deal: mt5.TradeDeal) -> float:
    return sum(
        getattr(deal, field) for field in ("profit", "commission", "swap", "fee")
    )


def fresh(tick: TickData | None, now: datetime) -> bool:
    return bool(
        tick
        and 0 < tick.bid <= tick.ask
        and math.isfinite(tick.ask)
        and 0 <= (now - tick.timestamp).total_seconds() <= 5
    )


class DemoExecution:
    def __init__(self, version: str, path: Path = Path("data/us30_execution.sqlite3")):
        self.path = path
        self.version = version
        self.key = next(
            (
                v
                for k, v in dotenv_values(".env", interpolate=False).items()
                if k.lower() == "jev_key" and v
            ),
            None,
        )
        self.status = "Connecting to OANDA demo"
        self.last_close = None
        self._logged_deals: set[int] = set()
        self.research = None
        self.local_model = None
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS ui_requests(id TEXT PRIMARY KEY, bar INTEGER UNIQUE);
                CREATE TABLE IF NOT EXISTS binding(id INTEGER PRIMARY KEY CHECK(id=1), login INTEGER);
                CREATE TABLE IF NOT EXISTS signals(bar INTEGER PRIMARY KEY, utc TEXT, version TEXT,
                    side TEXT, state TEXT, reason TEXT, inputs TEXT, score REAL, response_utc TEXT,
                    quote TEXT, request TEXT, result TEXT, ticket INTEGER, position INTEGER,
                    exit_details TEXT, pnl REAL);
                CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, bar INTEGER, utc TEXT, detail TEXT);
            """)

            columns = {r["name"] for r in db.execute("PRAGMA table_info(signals)")}
            for column in ("jev_score REAL", "local_score REAL", "score_source TEXT"):
                if column.split()[0] not in columns:
                    db.execute(f"ALTER TABLE signals ADD COLUMN {column}")
            db.execute(
                "UPDATE signals SET state='skipped', reason='Interrupted before submission' "
                "WHERE version=? AND state IN ('checking','checked','queued')",
                (UI_TEST,),
            )

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def record(self, bar: int, state: str, reason: str, **fields) -> None:
        values = dict(state=state, reason=reason, **fields)
        with closing(self.connect()) as db, db:
            db.execute(
                "UPDATE signals SET "
                + ", ".join(f"{k}=?" for k in values)
                + " WHERE bar=?",
                (*values.values(), bar),
            )
            db.execute(
                "INSERT INTO events(bar,utc,detail) VALUES(?,?,?)",
                (bar, datetime.now(UTC).isoformat(), json.dumps(values)),
            )

    def account(self, engine: TradingEngine) -> mt5.AccountInfo:
        terminal = mt5.terminal_info()
        account = mt5.account_info()
        params = engine.settings.strategy.params
        if (
            engine.settings.symbol != "US30"
            or params.get("execution") != "oanda_demo_jev"
            or not terminal
            or not terminal.connected
            or Path(terminal.path).resolve()
            != Path(params["terminal_path"]).resolve().parent
            or not account
            or account.server != SERVER
            or account.trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO
        ):
            raise RuntimeError(
                "Waiting for the configured OANDA demo terminal and account"
            )
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO binding VALUES(1,?)", (account.login,))
            if db.execute("SELECT login FROM binding").fetchone()[0] != account.login:
                raise RuntimeError("The connected demo account has changed")
        if not (
            terminal.trade_allowed
            and not terminal.tradeapi_disabled
            and account.trade_allowed
            and account.trade_expert
            and account.currency == "AUD"
        ):
            raise RuntimeError(
                "Demo account or terminal trading permission unavailable"
            )
        return account

    def history(self, engine: TradingEngine, now: datetime) -> list[mt5.TradeDeal]:
        offset = timedelta(seconds=engine.mt5_client.broker_time_offset)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        deals = mt5.history_deals_get(
            midnight + offset, now + offset + timedelta(seconds=1)
        )
        if deals is None:
            raise RuntimeError("MT5 daily deal history unavailable")
        trades = [d for d in deals if d.type in (mt5.DEAL_TYPE_BUY, mt5.DEAL_TYPE_SELL)]
        closes = [
            d.time
            for d in trades
            if d.symbol == "US30" and d.entry != mt5.DEAL_ENTRY_IN
        ]
        self.last_close = (
            max(closes) - engine.mt5_client.broker_time_offset if closes else None
        )
        return trades

    def queue_test(self, request_id: str) -> int:
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT bar FROM ui_requests WHERE id=?", (request_id,)
            ).fetchone()
            if previous:
                return previous["bar"]
            if db.execute(
                "SELECT 1 FROM signals WHERE version=? AND state NOT IN ('skipped','rejected','closed')",
                (UI_TEST,),
            ).fetchone():
                raise RuntimeError("A dashboard test is already in progress")
            bar = db.execute(
                "SELECT min(0, coalesce(min(bar),0))-1 FROM signals"
            ).fetchone()[0]
            db.execute("INSERT INTO ui_requests VALUES (?,?)", (request_id, bar))
            db.execute(
                "INSERT INTO signals(bar,utc,version,side,state,inputs) VALUES(?,?,?,'BUY','queued','{}')",
                (bar, datetime.now(UTC).isoformat(), UI_TEST),
            )
        return bar

    def process_test(
        self, engine: TradingEngine, now: datetime, tick: TickData | None
    ) -> None:
        with closing(self.connect()) as db, db:
            row = db.execute(
                "SELECT bar,utc FROM signals WHERE version=? AND state='queued' LIMIT 1",
                (UI_TEST,),
            ).fetchone()
            if row is None:
                return
            age = (now - datetime.fromisoformat(row["utc"])).total_seconds()
            if age <= 12 and not fresh(tick, now):
                return
            claimed = db.execute(
                "UPDATE signals SET state='checking' WHERE bar=? AND state='queued'",
                (row["bar"],),
            )
            if not claimed.rowcount:
                return
        bar = row["bar"]
        try:
            if age > 12:
                raise RuntimeError(
                    "Test request expired before a current quote was available"
                )
            info = mt5.symbol_info("US30")
            if not info or tick is None:
                raise RuntimeError("US30 market data unavailable")
            distance = max(
                30.0,
                5 * tick.spread,
                info.trade_stops_level * info.point
                + tick.spread
                + info.trade_tick_size,
            )
            plan = {
                "side": "BUY",
                "lots": info.volume_min,
                "entry": tick.ask,
                "sl": tick.ask - distance,
                "tp": tick.ask + distance,
            }
            req = self.entry_request(engine, "BUY", plan, tick, bar, now, ui_test=True)
            self.record(
                bar,
                "checked",
                "Dashboard test requested",
                inputs=json.dumps({"plan": plan}),
            )
            self.submit(engine, bar, req, closing_position=False)
        except (RuntimeError, TypeError, ValueError, OSError) as exc:
            self.record(bar, "skipped", str(exc))
            engine.logger.warning("Dashboard test skipped: %s", exc)

    def log_deals(self, engine: TradingEngine, deals: list[mt5.TradeDeal]) -> None:
        for deal in deals:
            if deal.symbol != "US30" or deal.ticket in self._logged_deals:
                continue
            label = {mt5.DEAL_ENTRY_IN: "entry", mt5.DEAL_ENTRY_OUT: "exit"}.get(
                deal.entry, "deal"
            )
            fill_time = datetime.fromtimestamp(
                deal.time_msc / 1000 - engine.mt5_client.broker_time_offset, UTC
            )
            engine.logger.info(
                "MT5 US30 %s / %s %.2f lots at %s / deal %s / position %s / net A$%.2f / %s / %s",
                label,
                "BUY" if deal.type == mt5.DEAL_TYPE_BUY else "SELL",
                deal.volume,
                deal.price,
                deal.ticket,
                deal.position_id,
                net(deal),
                deal.comment,
                fill_time.isoformat(),
            )
        self._logged_deals = {d.ticket for d in deals if d.symbol == "US30"}

    def refresh(
        self, engine: TradingEngine, now: datetime, tick: TickData | None, allowed: bool
    ) -> None:
        try:
            self.account(engine)
            deals = self.history(engine, now)
            self.log_deals(engine, deals)
            self.reconcile(engine, deals, now, fresh(tick, now))
            if fresh(tick, now):
                with closing(self.connect()) as db:
                    open_rows = db.execute(
                        "SELECT * FROM signals WHERE state IN ('filled','accepted') "
                        "AND position IS NOT NULL"
                    ).fetchall()
                self.protect_breakeven(engine, open_rows, tick)
            self.process_test(engine, now, tick)
            if not self.key:
                raise RuntimeError("Jev key missing")
            if not fresh(tick, now):
                raise RuntimeError("Waiting for a current US30 quote")
            self.status = (
                f"Waiting for a {self.strategy_label(engine)} setup"
                if allowed
                else "Financing safeguard active"
            )
        except RuntimeError as exc:
            self.status = str(exc)

    @staticmethod
    def strategy_label(engine: TradingEngine) -> str:
        name = engine.settings.strategy.name
        return str(getattr(name, "value", name)).upper()

    def entry_request(
        self,
        engine: TradingEngine,
        side: str,
        plan: dict,
        tick: TickData | None,
        bar: int,
        now: datetime,
        *,
        ui_test: bool = False,
    ) -> dict:
        params = engine.settings.strategy.params
        account = self.account(engine)
        if engine._stop_event.is_set():
            raise RuntimeError("Engine stopping")
        if not engine.scheduler.is_allowed(now):
            raise RuntimeError("Financing safeguard active")
        period = TIMEFRAME_SECONDS.get(str(params.get("timeframe", "M1")).upper(), 60)
        if not fresh(tick, now) or (
            not ui_test and int(tick.timestamp.timestamp()) // period != bar // period
        ):
            raise RuntimeError("Quote expired or signal candle changed")
        if (
            mt5.positions_get(symbol="US30") != ()
            or mt5.orders_get(symbol="US30") != ()
        ):
            raise RuntimeError(
                "US30 exposure, pending order, or unavailable broker state"
            )
        with closing(self.connect()) as db:
            if db.execute(
                "SELECT 1 FROM signals WHERE bar<>? AND state IN "
                "('sending','unknown','accepted','filled','closing','close unknown') LIMIT 1",
                (bar,),
            ).fetchone():
                raise RuntimeError("Previous broker order is awaiting reconciliation")
        deals = self.history(engine, now)
        daily = sum(net(d) for d in deals)
        opening = account.balance - daily
        remaining = opening * engine.settings.risk.daily_loss_limit_pct + daily
        if (
            opening <= 0
            or account.balance <= 0
            or remaining <= 0
            or daily >= opening * engine.settings.risk.daily_profit_limit_pct
        ):
            raise RuntimeError("Daily risk limit reached")
        info = mt5.symbol_info("US30")
        buy = side == "BUY"
        direction_mode = (
            mt5.SYMBOL_TRADE_MODE_LONGONLY if buy else mt5.SYMBOL_TRADE_MODE_SHORTONLY
        )
        if not info or info.trade_mode not in (
            mt5.SYMBOL_TRADE_MODE_FULL,
            direction_mode,
        ):
            raise RuntimeError("US30 trading disabled for this direction")
        price = tick.ask if buy else tick.bid
        if ui_test:
            if (
                not buy
                or plan["lots"] != info.volume_min
                or info.trade_mode != mt5.SYMBOL_TRADE_MODE_FULL
            ):
                raise RuntimeError(
                    "Dashboard tests require minimum volume and two-way trading"
                )
        else:
            trigger = plan.get("trigger_level")
            limit = plan.get("entry_limit")
            if limit is not None:
                # Fades: refuse a fill once the move we are fading has mostly reverted.
                if price > limit if buy else price < limit:
                    raise RuntimeError("Entry limit passed: the gap has mostly filled")
            elif trigger is not None:
                if price <= trigger if buy else price >= trigger:
                    raise RuntimeError("Trigger level lost")
            else:
                anchor = engine.latest_rates[-1]["high" if buy else "low"]
                if price <= anchor if buy else price >= anchor:
                    raise RuntimeError("Confirmation shadow hold lost")
        sign = 1 if buy else -1
        if (price - plan["sl"]) * sign <= 0:
            raise RuntimeError("Stop is on the wrong side of the entry price")
        spread_limit = params["max_spread"] * info.trade_tick_size
        if tick.spread > spread_limit + 1e-9:
            raise RuntimeError(
                f"Spread {tick.spread:.2f} exceeds the {spread_limit:.2f}-point ceiling"
            )
        deviation = engine.settings.live_order_deviation
        slip = deviation * info.point
        if plan.get("entry_limit") is None and abs(price - plan["entry"]) > slip + 1e-9:
            raise RuntimeError(
                "Price moved beyond the configured deviation from the scored entry"
            )
        max_multiple = min(2.0, float(params.get("max_reward_multiple", 2.0)))
        if (plan["tp"] - price) * sign > max_multiple * (
            price - plan["sl"]
        ) * sign + slip + 1e-9:
            raise RuntimeError(f"Target exceeds {max_multiple:.1f}x the stop distance")
        risk_cap = min(
            float(params["max_account_risk_pct"]),
            float(plan.get("max_loss_pct", params["max_account_risk_pct"])),
            remaining / account.balance,
        )
        volume, sl, tp = engine.live_broker._risk_checked_order(
            "US30",
            TradeAction(side),
            min(engine.settings.volume, plan["lots"]),
            tick.bid - (0 if buy else slip),
            tick.ask + (slip if buy else 0),
            plan["sl"],
            plan["tp"],
            risk_cap,
            account.balance,
        )
        return self.request(
            engine,
            side,
            volume,
            tick,
            sl,
            tp,
            f"ui-test-{abs(bar)}" if ui_test else f"dee2j-{bar}",
        )

    def request(
        self,
        engine: TradingEngine,
        side: str,
        volume: float,
        tick: TickData | None,
        sl: float | None,
        tp: float | None,
        comment: str,
    ) -> dict:
        info = mt5.symbol_info("US30")
        if not info or not info.trade_mode or not fresh(tick, datetime.now(UTC)):
            raise RuntimeError("US30 quote or trading permissions unavailable")
        vol, step, minimum = (
            Decimal(str(x)) for x in (volume, info.volume_step, info.volume_min)
        )
        if (
            step <= 0
            or vol < minimum
            or vol > Decimal(str(info.volume_max))
            or (vol - minimum) % step
        ):
            raise RuntimeError("Volume outside broker limits")
        if info.filling_mode & 1:
            fill = mt5.ORDER_FILLING_FOK
        elif info.filling_mode & 2:
            fill = mt5.ORDER_FILLING_IOC
        else:
            raise RuntimeError("Broker does not advertise IOC or FOK")
        req = engine.live_broker._build_request(
            "US30",
            TradeAction(side),
            volume,
            tick.ask if side == "BUY" else tick.bid,
            engine.settings.live_order_deviation,
            fill,
            sl,
            tp,
        )
        req.update(magic=MAGIC, comment=comment)
        return req

    def consider(
        self,
        engine: TradingEngine,
        result: StrategyResult,
        now: datetime,
        tick: TickData,
    ) -> None:
        side = result.action.value
        bar = engine.latest_live_candle_time
        plan = result.metadata.get("plan")
        if bar is None or not plan or plan.get("side") != side:
            return
        end = engine.scheduler.window_end(now)
        if end is None:
            return
        params = engine.settings.strategy.params
        checklist = result.metadata.get("checklist") or {}
        state = {
            "symbol": "US30",
            "strategy": self.strategy_label(engine),
            "entry_mode": plan.get("entry_mode"),
            "side": side,
            "plan": plan,
            "features": plan.get("features"),
            "closed_m5_ema14": engine.latest_ema_60d,
            "closed_m1": engine.latest_rates[-12:],
            "setup": {
                k: checklist.get(k) for k in ("pattern", "trade", "risk", "trend")
            },
            "quote": tick.model_dump(mode="json"),
            "utc": now.isoformat(),
            "financing_exit_utc": end.isoformat(),
            "max_hold_minutes": plan.get("max_hold_minutes"),
        }
        with closing(self.connect()) as db, db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO signals(bar,utc,version,side,state,inputs) "
                "VALUES(?,?,?,?,?,?)",
                (bar, now.isoformat(), self.version, side, "review", json.dumps(state)),
            )
            if not inserted.rowcount:
                return
        try:
            self.entry_request(engine, side, plan, tick, bar, datetime.now(UTC))
            started = time.monotonic()
            jev_score = None
            jev_label = "jev unavailable"
            if plan.get("skip_jev"):
                jev_label = "Jev skipped: model-scored setup"
            elif self.key:
                try:
                    question = (
                        GAP_FADE_QUESTION
                        if plan.get("entry_mode") == "gap_fade"
                        else QUESTION
                    )
                    answer = score_candidate(self.key, state, question)
                    jev_score = answer["probability"]
                    jev_label = str(answer["model"])
                except (
                    RuntimeError,
                    ValueError,
                    KeyError,
                    TypeError,
                    OSError,
                    HTTPException,
                ) as exc:
                    jev_label = f"jev failed: {exc}"
                    engine.logger.warning("Jev scoring failed: %s", exc)
            else:
                jev_label = "Jev key missing"
            local_score = None
            features = plan.get("features")
            if plan.get("model_score") is not None:
                local_score = float(plan["model_score"])
            elif self.local_model is not None and isinstance(features, dict):
                local_score = self.local_model.predict(features)
            score, source = blend_scores(jev_score, local_score, params)
            if score is None and plan.get("prior_score") is not None:
                # Jev did not answer: fall back to the backtest win rate for this setup.
                score, source = float(plan["prior_score"]), "history"
            if score is None and plan.get("entry_mode") == "gap_fade":
                headline = evidence_headline() or {}
                if headline.get("win_rate") is not None:
                    score, source = float(headline["win_rate"]), "history"

            scored = datetime.now(UTC)
            self.record(
                bar,
                "scored",
                f"{source} / {jev_label}",
                score=score,
                jev_score=jev_score,
                local_score=local_score,
                score_source=source,
                response_utc=scored.isoformat(),
            )
            if score is None:
                raise RuntimeError(source)
            if time.monotonic() - started > 5:
                raise RuntimeError("Scoring exceeded 5 seconds")
            deadline = time.monotonic() + 2
            quote = engine.mt5_client.get_tick("US30")
            while quote and quote.timestamp < scored and time.monotonic() < deadline:
                time.sleep(0.025)
                quote = engine.mt5_client.get_tick("US30")
            if not quote or quote.timestamp < scored:
                raise RuntimeError("No new executable quote after Jev response")
            req = self.entry_request(engine, side, plan, quote, bar, datetime.now(UTC))
            self.record(
                bar,
                "checked",
                "Post-score executable quote",
                quote=quote.model_dump_json(),
                request=json.dumps(req),
            )
            if self.research:
                self.research.track_plan(
                    bar,
                    side,
                    req,
                    quote,
                    end,
                    score,
                    self.version,
                    features=features,
                    kind=self.strategy_label(engine),
                )
            threshold = float(
                params.get("min_probability", params.get("jev_min_probability", 0.5))
            )
            if score < threshold:
                raise RuntimeError(
                    f"Score {score * 100:.0f}% below the {threshold * 100:.0f}% threshold"
                )
            self.submit(engine, bar, req, closing_position=False)
        except (
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
            OSError,
            HTTPException,
        ) as exc:
            self.record(bar, "skipped", str(exc))
            engine.logger.info("US30 %s skipped: %s", side, exc)

    def submit(
        self, engine: TradingEngine, bar: int, req: dict, *, closing_position: bool
    ) -> None:
        check = mt5.order_check(req)
        if check is None or check.retcode != 0:
            raise RuntimeError(
                f"MT5 order check: {check.comment if check else 'unavailable'}"
            )
        self.account(engine)
        now = datetime.now(UTC)
        tick = engine.mt5_client.get_tick("US30")
        if not fresh(tick, now) or req["price"] != (
            tick.ask if req["type"] == mt5.ORDER_TYPE_BUY else tick.bid
        ):
            raise RuntimeError("Executable price changed during order check")
        if not closing_position:
            with closing(self.connect()) as db:
                source = db.execute(
                    "SELECT inputs,version FROM signals WHERE bar=?", (bar,)
                ).fetchone()
            side = "BUY" if req["type"] == mt5.ORDER_TYPE_BUY else "SELL"
            if (
                self.entry_request(
                    engine,
                    side,
                    json.loads(source["inputs"])["plan"],
                    tick,
                    bar,
                    now,
                    ui_test=source["version"] == UI_TEST,
                )
                != req
            ):
                raise RuntimeError(
                    "Account or execution terms changed during order check"
                )
        self.record(
            bar,
            "closing" if closing_position else "sending",
            "MT5 order check passed",
            **({} if closing_position else {"request": json.dumps(req)}),
        )
        try:
            result = mt5.order_send(req)
            if result is None or result.retcode in (
                mt5.TRADE_RETCODE_TIMEOUT,
                mt5.TRADE_RETCODE_CONNECTION,
            ):
                self.record(
                    bar,
                    "close unknown" if closing_position else "unknown",
                    "Awaiting broker reconciliation",
                )
                return
            detail = {
                k: getattr(result, k)
                for k in ("retcode", "order", "deal", "price", "volume", "comment")
            }
            if result.retcode not in (
                mt5.TRADE_RETCODE_PLACED,
                mt5.TRADE_RETCODE_DONE,
                mt5.TRADE_RETCODE_DONE_PARTIAL,
            ):
                self.record(
                    bar,
                    "filled" if closing_position else "rejected",
                    result.comment,
                    result=json.dumps(detail),
                )
                return
            state = "filled" if result.deal else "accepted"
            self.record(
                bar,
                "closing" if closing_position else state,
                result.comment,
                **(
                    {"exit_details": json.dumps(detail)}
                    if closing_position
                    else {"result": json.dumps(detail), "ticket": result.order}
                ),
            )
        except Exception:
            self.record(
                bar,
                "close unknown" if closing_position else "unknown",
                "Broker response unavailable",
            )
            engine.logger.exception("Order outcome requires MT5 reconciliation")

    def reconcile(
        self,
        engine: TradingEngine,
        deals: list[mt5.TradeDeal],
        now: datetime,
        quote_ok: bool,
    ) -> None:
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT * FROM signals WHERE state IN "
                "('sending','unknown','accepted','filled','closing','close unknown')"
            ).fetchall()
        for row in rows:
            comment = (
                f"ui-test-{abs(row['bar'])}"
                if row["version"] == UI_TEST
                else f"dee2j-{row['bar']}"
            )
            position = row["position"]
            if not position:
                orders = ()
                matches = [
                    d for d in deals if d.magic == MAGIC and d.comment == comment
                ]
                if not matches and row["ticket"]:
                    orders = mt5.history_orders_get(ticket=row["ticket"])
                    if orders and orders[0].position_id:
                        position = orders[0].position_id
                if matches:
                    position = matches[0].position_id
                if not position and not row["ticket"]:
                    offset = timedelta(seconds=engine.mt5_client.broker_time_offset)
                    start = (
                        datetime.fromisoformat(row["utc"])
                        + offset
                        - timedelta(seconds=5)
                    )
                    orders = mt5.history_orders_get(
                        start, datetime.now(UTC) + offset + timedelta(seconds=1)
                    )
                    orders = [
                        o
                        for o in orders or ()
                        if o.magic == MAGIC and o.comment == comment
                    ]
                    if orders:
                        position = orders[0].position_id
                if not position:
                    if orders and orders[0].state in (
                        mt5.ORDER_STATE_CANCELED,
                        mt5.ORDER_STATE_REJECTED,
                        mt5.ORDER_STATE_EXPIRED,
                    ):
                        self.record(
                            row["bar"], "rejected", "MT5 order history confirms no fill"
                        )
                    continue
                self.record(
                    row["bar"], "filled", "MT5 position identified", position=position
                )
            history = mt5.history_deals_get(position=position)
            positions = mt5.positions_get(symbol="US30")
            if not history or positions is None:
                continue
            current = next((p for p in positions if p.identifier == position), None)
            exits = [d for d in history if d.entry != mt5.DEAL_ENTRY_IN]
            if not current and exits:
                details = [
                    {
                        "ticket": d.ticket,
                        "price": d.price,
                        "volume": d.volume,
                        "reason": d.reason,
                        "utc": datetime.fromtimestamp(
                            d.time_msc / 1000 - engine.mt5_client.broker_time_offset,
                            UTC,
                        ).isoformat(),
                    }
                    for d in exits
                ]
                self.record(
                    row["bar"],
                    "closed",
                    "MT5 deal history",
                    exit_details=json.dumps(details),
                    pnl=round(sum(net(d) for d in history), 2),
                )
            elif current and row["state"] == "closing" and row["exit_details"]:
                response = json.loads(row["exit_details"])
                orders = mt5.history_orders_get(ticket=response["order"])
                if orders and orders[0].state in (
                    mt5.ORDER_STATE_FILLED,
                    mt5.ORDER_STATE_CANCELED,
                    mt5.ORDER_STATE_REJECTED,
                    mt5.ORDER_STATE_EXPIRED,
                ):
                    self.record(
                        row["bar"],
                        "filled",
                        "Exit order finished with remaining position volume",
                    )
            elif (
                (
                    row["version"] == UI_TEST
                    or now
                    >= engine.scheduler.financing_exit_at(
                        datetime.fromisoformat(row["utc"])
                    )
                    or self.time_stop_due(row, history, engine, now)
                )
                and quote_ok
                and current
                and current.magic == MAGIC
                and row["state"] not in ("closing", "close unknown")
                and all(
                    d.magic == MAGIC for d in history if d.entry == mt5.DEAL_ENTRY_IN
                )
            ):
                tick = engine.mt5_client.get_tick("US30")
                side = "SELL" if current.type == mt5.POSITION_TYPE_BUY else "BUY"
                req = self.request(
                    engine,
                    side,
                    current.volume,
                    tick,
                    None,
                    None,
                    "dashboard-close"
                    if row["version"] == UI_TEST
                    else "dee2j-timestop"
                    if self.time_stop_due(row, history, engine, now)
                    else "dee2j-financing",
                )
                req["position"] = current.ticket
                self.submit(engine, row["bar"], req, closing_position=True)

    def protect_breakeven(
        self, engine: TradingEngine, rows, tick: TickData | None
    ) -> None:
        """Move the stop to the entry once price has gone breakeven_after_r stops our way."""
        if tick is None:
            return
        positions = mt5.positions_get(symbol="US30")
        if not positions:
            return
        for row in rows:
            if row["version"] == UI_TEST or not row["inputs"] or not row["position"]:
                continue
            try:
                plan = json.loads(row["inputs"]).get("plan") or {}
                after_r = float(plan.get("breakeven_after_r") or 0)
            except (ValueError, TypeError, AttributeError):
                continue
            if after_r <= 0:
                continue
            current = next(
                (p for p in positions if p.identifier == row["position"]), None
            )
            if current is None or current.magic != MAGIC:
                continue
            buy = current.type == mt5.POSITION_TYPE_BUY
            sign = 1 if buy else -1
            entry = current.price_open
            distance = abs(entry - current.sl) if current.sl else 0.0
            if distance <= 0 or (current.sl - entry) * sign >= 0:
                continue
            price = tick.bid if buy else tick.ask
            if (price - entry) * sign < after_r * distance:
                continue
            req = {
                "action": mt5.TRADE_ACTION_SLTP,
                "position": current.ticket,
                "symbol": "US30",
                "sl": entry,
                "tp": current.tp,
                "magic": MAGIC,
            }
            check = mt5.order_check(req)
            if check is None or check.retcode != 0:
                continue
            result = mt5.order_send(req)
            if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
                self.record(row["bar"], row["state"], "Stop moved to breakeven")
                engine.logger.info(
                    "US30 position %s stop moved to breakeven at %s",
                    current.ticket,
                    entry,
                )

    def request_exit(
        self, engine: TradingEngine, now: datetime, tick: TickData | None, reason: str
    ) -> None:
        """Close the open strategy position at market because the strategy says the trend broke."""
        if not fresh(tick, now):
            return
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT bar, position FROM signals WHERE version<>? AND position IS NOT NULL "
                "AND state IN ('filled','accepted')",
                (UI_TEST,),
            ).fetchall()
        positions = mt5.positions_get(symbol="US30")
        if not rows or positions is None:
            return
        for row in rows:
            current = next(
                (p for p in positions if p.identifier == row["position"]), None
            )
            if current is None or current.magic != MAGIC:
                continue
            side = "SELL" if current.type == mt5.POSITION_TYPE_BUY else "BUY"
            try:
                req = self.request(
                    engine, side, current.volume, tick, None, None, "dee2j-trend"
                )
                req["position"] = current.ticket
                engine.logger.info(
                    "Closing US30 position %s: %s", current.ticket, reason
                )
                self.submit(engine, row["bar"], req, closing_position=True)
            except (RuntimeError, ValueError, TypeError, OSError) as exc:
                engine.logger.warning("Trend exit not sent: %s", exc)

    @staticmethod
    def time_stop_due(row, history, engine: TradingEngine, now: datetime) -> bool:
        """True once a strategy position has been open longer than its planned hold."""
        if row["version"] == UI_TEST or not row["inputs"]:
            return False
        try:
            minutes = int(
                (json.loads(row["inputs"]).get("plan") or {}).get("max_hold_minutes")
                or 0
            )
        except (ValueError, TypeError, AttributeError):
            return False
        if minutes <= 0:
            return False
        entries = [
            d.time
            for d in history
            if d.entry == mt5.DEAL_ENTRY_IN and getattr(d, "time", None)
        ]
        if not entries:
            return False
        opened = datetime.fromtimestamp(
            min(entries) - engine.mt5_client.broker_time_offset, UTC
        )
        return now >= opened + timedelta(minutes=minutes)

    def version_summary(self, version: str) -> dict:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT count(pnl) AS closed, coalesce(sum(pnl>0),0) AS wins,"
                " coalesce(round(sum(pnl),2),0) AS pnl_aud FROM signals WHERE version=?",
                (version,),
            ).fetchone()
        return dict(row)

    def report(self) -> dict:
        with closing(self.connect()) as db:
            latest = db.execute(
                "SELECT state,utc,reason,result,exit_details,pnl FROM signals WHERE version=? ORDER BY bar ASC LIMIT 1",
                (UI_TEST,),
            ).fetchone()
            rows = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM signals WHERE version<>? ORDER BY bar DESC LIMIT 100",
                    (UI_TEST,),
                )
            ]

            for row in rows:
                row["timeline"] = [
                    {"utc": event["utc"], **json.loads(event["detail"])}
                    for event in db.execute(
                        "SELECT utc,detail FROM events WHERE bar=? ORDER BY id",
                        (row["bar"],),
                    )
                ]
        for row in rows:
            for field in ("inputs", "request", "result", "quote", "exit_details"):
                row[field] = json.loads(row[field]) if row[field] else None
        return {
            "status": self.status,
            "model": MODEL,
            "version": self.version,
            "decisions": rows,
            "dashboard_test": dict(latest) if latest else None,
            "local_model": self.local_model.info() if self.local_model else None,
        }
