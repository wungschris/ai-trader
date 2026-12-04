"""Logging helpers with in-memory buffer for UI streaming."""
from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Deque, Dict, List, Optional


class InMemoryLogStore:
    def __init__(self, maxlen: int = 500):
        self._buffer: Deque[Dict[str, object]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._counter = 0

    def add(self, level: str, message: str, source: str = "app") -> Dict[str, object]:
        with self._lock:
            self._counter += 1
            entry = {
                "id": self._counter,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "level": level,
                "message": message,
                "source": source,
            }
            self._buffer.append(entry)
            return entry

    def list_since(self, last_id: int) -> List[Dict[str, object]]:
        with self._lock:
            return [entry for entry in list(self._buffer) if entry["id"] > last_id]

    def dump(self) -> List[Dict[str, object]]:
        return self.list_since(0)


class UILogHandler(logging.Handler):
    def __init__(self, store: InMemoryLogStore):
        super().__init__()
        self.store = store

    def emit(self, record: logging.LogRecord) -> None:
        msg = self.format(record)
        self.store.add(record.levelname, msg, source=record.name)


def configure_logging(store: InMemoryLogStore) -> logging.Logger:
    logger = logging.getLogger("mt5_web_trader")
    logger.setLevel(logging.INFO)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s - %(message)s"))

    ui_handler = UILogHandler(store)
    ui_handler.setLevel(logging.INFO)
    ui_handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))

    if not logger.handlers:
        logger.addHandler(stream_handler)
        logger.addHandler(ui_handler)

    return logger
