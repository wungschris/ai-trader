"""Retrain the Adaptive model every day during the 17:00 New York break.

Training runs in a separate process (tools/train_adaptive.py --download), so its MT5
connection and CPU time never touch the engine's. The live strategy reloads the model
file as soon as it changes.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from core.strategies.adaptive_model import MODEL_PATH, NEW_YORK_ZONE

ROOT = Path(__file__).resolve().parents[1]
RETRAIN_AT_NY = time(17, 0)


def next_run(now_utc: datetime) -> datetime:
    local = now_utc.astimezone(NEW_YORK_ZONE)
    target = datetime.combine(local.date(), RETRAIN_AT_NY, NEW_YORK_ZONE)
    if target <= local:
        target += timedelta(days=1)
    return target.astimezone(UTC)


def retrain(logger) -> bool:
    cmd = [sys.executable, str(ROOT / "tools" / "train_adaptive.py"), "--download"]
    try:
        done = subprocess.run(
            cmd, cwd=ROOT, capture_output=True, text=True, timeout=3600, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Adaptive retrain failed: %s", exc)
        return False
    tail = (done.stdout or done.stderr or "").strip().splitlines()[-1:] or [""]
    if done.returncode:
        logger.warning("Adaptive retrain exited %s: %s", done.returncode, tail[0])
        return False
    logger.info("Adaptive model retrained: %s", tail[0])
    return True


def start(stop: threading.Event, logger) -> threading.Thread:
    def loop() -> None:
        if not MODEL_PATH.exists():
            retrain(logger)
        while not stop.is_set():
            wait = (next_run(datetime.now(UTC)) - datetime.now(UTC)).total_seconds()
            if stop.wait(max(1.0, wait)):
                return
            retrain(logger)

    thread = threading.Thread(target=loop, name="adaptive-retrain", daemon=True)
    thread.start()
    return thread
