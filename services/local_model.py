"""Small local scoring model: L2-regularised logistic regression on pattern features.

Samples come from settled forward measurements and from backtests. The model refits on
demand and stores its weights in SQLite next to the samples, so it survives restarts and
keeps learning as outcomes arrive. It only answers once it has enough samples; before that
``predict`` returns ``None`` and the execution layer falls back to Jev alone.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
from collections.abc import Iterable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

FEATURES = [
    "side",
    "gap_span_atr",
    "gap_candles",
    "gap_speed_atr",
    "ema_distance_atr",
    "retrace",
    "confirm_candles",
    "stop_atr",
    "reward_multiple",
    "spread_over_stop",
    "atr_points",
    "ema_slope_atr",
    "hour_sin",
    "hour_cos",
]


def vectorize(features: dict[str, Any]) -> np.ndarray:
    row = []
    for name in FEATURES:
        value = features.get(name, 0.0)
        try:
            value = float(value)
        except (TypeError, ValueError):
            value = 0.0
        row.append(value if math.isfinite(value) else 0.0)
    return np.array(row, dtype=float)


def fit_logistic(
    x: np.ndarray, y: np.ndarray, l2: float = 1.0, iterations: int = 50
) -> tuple[np.ndarray, float]:
    """Newton's method for logistic regression with an L2 penalty on the weights."""
    n, d = x.shape
    design = np.hstack([np.ones((n, 1)), x])
    beta = np.zeros(d + 1)
    penalty = np.eye(d + 1) * l2
    penalty[0, 0] = 0.0
    for _ in range(iterations):
        z = design @ beta
        p = 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))
        gradient = design.T @ (p - y) + penalty @ beta
        hessian = (design.T * (p * (1 - p))) @ design + penalty + np.eye(d + 1) * 1e-6
        step = np.linalg.solve(hessian, gradient)
        beta -= step
        if np.max(np.abs(step)) < 1e-8:
            break
    return beta[1:], float(beta[0])


def log_loss(p: np.ndarray, y: np.ndarray) -> float:
    eps = 1e-7
    p = np.clip(p, eps, 1 - eps)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


class LocalModel:
    def __init__(
        self,
        path: Path = Path("data/local_model.sqlite3"),
        min_samples: int = 40,
        l2: float = 1.0,
    ):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.min_samples = int(min_samples)
        self.l2 = float(l2)
        self._lock = threading.Lock()
        self._payload: dict[str, Any] | None = None
        self._dirty = False
        with closing(self.connect()) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS samples(key TEXT PRIMARY KEY, utc TEXT, source TEXT,
                    features TEXT, label INTEGER);
                CREATE TABLE IF NOT EXISTS model(id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT);
                """
            )
            row = db.execute("SELECT payload FROM model WHERE id=1").fetchone()
        if row:
            self._payload = json.loads(row[0])

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    # region samples
    def add_sample(
        self,
        key: str,
        features: dict[str, Any],
        label: int,
        source: str,
        utc: datetime | None = None,
    ) -> bool:
        stamp = (utc or datetime.now(UTC)).isoformat()
        with closing(self.connect()) as db, db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO samples(key,utc,source,features,label) VALUES(?,?,?,?,?)",
                (
                    key,
                    stamp,
                    source,
                    json.dumps({k: features.get(k) for k in FEATURES}),
                    int(bool(label)),
                ),
            ).rowcount
        if inserted:
            with self._lock:
                self._dirty = True
        return bool(inserted)

    def add_samples(self, rows: Iterable[tuple[str, dict[str, Any], int, str]]) -> int:
        count = 0
        for key, features, label, source in rows:
            count += int(self.add_sample(key, features, label, source))
        return count

    def samples(self) -> tuple[np.ndarray, np.ndarray, list[str]]:
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT key, features, label FROM samples ORDER BY utc"
            ).fetchall()
        if not rows:
            return np.zeros((0, len(FEATURES))), np.zeros(0), []
        x = np.vstack([vectorize(json.loads(r["features"])) for r in rows])
        y = np.array([float(r["label"]) for r in rows])
        return x, y, [r["key"] for r in rows]

    def sample_count(self) -> int:
        with closing(self.connect()) as db:
            return int(db.execute("SELECT count(*) FROM samples").fetchone()[0])

    # endregion

    # region training
    @staticmethod
    def _train(x: np.ndarray, y: np.ndarray, l2: float) -> dict[str, Any]:
        mean = x.mean(axis=0)
        std = x.std(axis=0)
        std[std < 1e-9] = 1.0
        z = (x - mean) / std
        weights, bias = fit_logistic(z, y, l2)
        return {
            "mean": mean.tolist(),
            "std": std.tolist(),
            "weights": weights.tolist(),
            "bias": bias,
        }

    @staticmethod
    def _apply(payload: dict[str, Any], x: np.ndarray) -> np.ndarray:
        z = (x - np.array(payload["mean"])) / np.array(payload["std"])
        logits = z @ np.array(payload["weights"]) + payload["bias"]
        return 1.0 / (1.0 + np.exp(-np.clip(logits, -30, 30)))

    def fit(self, folds: int = 5) -> dict[str, Any]:
        x, y, _ = self.samples()
        n = len(y)
        if n < self.min_samples or len(set(y.tolist())) < 2:
            info = {
                "trained": False,
                "samples": n,
                "min_samples": self.min_samples,
                "reason": "Not enough labelled samples",
            }
            with self._lock:
                self._payload = None
                self._dirty = False
            with closing(self.connect()) as db, db:
                db.execute("DELETE FROM model WHERE id=1")
            return info
        payload = self._train(x, y, self.l2)
        train_p = self._apply(payload, x)
        cv_p = np.zeros(n)
        folds = max(2, min(folds, n))
        order = np.arange(n)
        for fold in range(folds):
            test = order % folds == fold
            if test.sum() == 0 or (~test).sum() < 2 or len(set(y[~test].tolist())) < 2:
                cv_p[test] = y[~test].mean() if (~test).sum() else 0.5
                continue
            part = self._train(x[~test], y[~test], self.l2)
            cv_p[test] = self._apply(part, x[test])
        base_rate = float(y.mean())
        base_log_loss = log_loss(np.full(n, base_rate), y)
        cv_loss = log_loss(cv_p, y)
        # A model that cannot beat the base rate out of sample must not dilute Jev.
        skilled = cv_loss < base_log_loss
        payload.update(
            {
                "features": FEATURES,
                "samples": n,
                "positives": int(y.sum()),
                "base_rate": round(base_rate, 4),
                "base_log_loss": round(base_log_loss, 4),
                "train_log_loss": round(log_loss(train_p, y), 4),
                "cv_log_loss": round(cv_loss, 4),
                "cv_accuracy": round(float(np.mean((cv_p >= 0.5) == (y >= 0.5))), 4),
                "cv_selected": int(np.sum(cv_p >= 0.5)),
                "cv_selected_hit_rate": round(float(y[cv_p >= 0.5].mean()), 4)
                if np.any(cv_p >= 0.5)
                else None,
                "trained_at": datetime.now(UTC).isoformat(),
                "l2": self.l2,
                "trained": skilled,
                "reason": None
                if skilled
                else "No cross-validated skill over the base rate yet",
            }
        )
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO model(id,payload) VALUES(1,?)",
                (json.dumps(payload),),
            )
        with self._lock:
            self._payload = payload
            self._dirty = False
        return self.info()

    # endregion

    def predict(self, features: dict[str, Any]) -> float | None:
        with self._lock:
            dirty = self._dirty
        if dirty:
            self.fit()
        with self._lock:
            payload = self._payload
        if not payload or not payload.get("trained"):
            return None
        return float(self._apply(payload, vectorize(features)[None, :])[0])

    def info(self) -> dict[str, Any]:
        with self._lock:
            payload = self._payload
        if not payload:
            return {
                "trained": False,
                "samples": self.sample_count(),
                "min_samples": self.min_samples,
            }
        keys = (
            "trained",
            "reason",
            "samples",
            "positives",
            "base_rate",
            "base_log_loss",
            "train_log_loss",
            "cv_log_loss",
            "cv_accuracy",
            "cv_selected",
            "cv_selected_hit_rate",
            "trained_at",
        )
        info = {k: payload.get(k) for k in keys}
        info["weights"] = {
            name: round(w, 4) for name, w in zip(FEATURES, payload["weights"])
        }
        info["min_samples"] = self.min_samples
        return info
