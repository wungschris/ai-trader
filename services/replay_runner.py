"""Run the GapChase replay from the dashboard in a background thread.

The replay uses the cached history under ``data/cache``. Days that are not cached yet are
read through the engine's existing MT5 attachment, so the runner never initialises or
shuts the terminal connection down itself.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import Any

from services.backtest import run_days
from services.history import HistoryStore, trading_days
from services.local_model import LocalModel


class SharedHistoryStore(HistoryStore):
    """History store that relies on the engine's MT5 attachment."""

    def __init__(self, engine, **kwargs):
        super().__init__(**kwargs)
        self.engine = engine

    def connect(self) -> None:
        if not self.engine.mt5_client.initialized:
            raise RuntimeError(
                "MT5 is not connected, so uncached sessions cannot be loaded"
            )
        self._connected = True

    def close(self) -> None:
        self._connected = False


class ReplayRunner:
    def __init__(self, engine, local_model: LocalModel, logger):
        self.engine = engine
        self.local_model = local_model
        self.logger = logger
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = {"running": False, "message": "No replay yet"}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def start(self, days: int = 20, train: bool = True) -> dict[str, Any]:
        days = max(1, min(60, int(days)))
        with self._lock:
            if self._state.get("running"):
                raise RuntimeError("A replay is already running")
            self._state = {
                "running": True,
                "message": f"Replaying the last {days} sessions",
                "started_utc": datetime.now(UTC).isoformat(),
                "days": days,
                "train": bool(train),
            }
        self._thread = threading.Thread(
            target=self._run, args=(days, bool(train)), daemon=True
        )
        self._thread.start()
        return self.status()

    def _run(self, days: int, train: bool) -> None:
        try:
            params = dict(self.engine.settings.strategy.params)
            name = str(getattr(self.engine.settings.strategy.name, "value", ""))
            if name == "gapfade":
                self._run_gapfade(params)
                return
            last = (datetime.now(UTC) - timedelta(days=1)).date()
            sessions = trading_days(last, days)
            store = SharedHistoryStore(
                self.engine,
                broker_offset_seconds=self.engine.mt5_client._fixed_offset,
                terminal_path=params.get("terminal_path"),
            )
            trades, summary = run_days(
                store,
                params,
                sessions,
                volume_cap=float(self.engine.settings.volume),
                max_spread_points=float(params.get("max_spread", 50)) * 0.1,
                daily_loss_pct=self.engine.settings.risk.daily_loss_limit_pct,
                daily_profit_pct=self.engine.settings.risk.daily_profit_limit_pct,
            )
            added = 0
            if train:
                added = self.local_model.add_samples(
                    (
                        f"replay:{t.day}:{t.entry_utc}",
                        t.features,
                        int(t.pnl > 0),
                        "replay",
                    )
                    for t in trades
                    if t.pnl is not None
                )
                if added:
                    self.local_model.fit()
            recent = [t.to_dict() for t in trades[-25:]]
            for row in recent:
                row.pop("features", None)
            with self._lock:
                self._state = {
                    "running": False,
                    "message": "Replay complete",
                    "finished_utc": datetime.now(UTC).isoformat(),
                    "days": days,
                    "train": train,
                    "summary": summary,
                    "samples_added": added,
                    "trades": recent,
                    "entry_mode": params.get("entry_mode"),
                }
            self.logger.info("Replay over %s sessions: %s", days, summary)
        except Exception as exc:  # pragma: no cover - surfaced to the dashboard
            self.logger.exception("Replay failed")
            with self._lock:
                self._state = {"running": False, "message": f"Replay failed: {exc}"}

    def _run_gapfade(self, params: dict[str, Any]) -> None:
        """GapFade replays the full M5 history and refreshes the evidence panel."""
        from services.gapfade_evidence import build_evidence

        balance = float(getattr(self.engine.account_info, "balance", 0) or 1000.0)
        summary = build_evidence(params, balance)
        brief = {
            k: summary.get(k)
            for k in ("trades", "win_rate", "avg_r", "profit_factor", "max_drawdown_r")
        }
        with self._lock:
            self._state = {
                "running": False,
                "message": "GapFade evidence rebuilt from the full history",
                "finished_utc": datetime.now(UTC).isoformat(),
                "summary": brief,
                "samples_added": 0,
                "trades": [],
            }
        self.logger.info("GapFade evidence: %s", brief)
