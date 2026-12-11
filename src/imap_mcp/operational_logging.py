"""Process-wide logging and structured operational events."""

from __future__ import annotations

import json
import logging
from time import perf_counter
from typing import Any


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=level, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    logging.getLogger().setLevel(level)


def latency_ms(started_at: float) -> int:
    return round((perf_counter() - started_at) * 1000)


class EventLogger:
    """Emit JSON event messages with context shared across log records."""

    def __init__(self, logger: logging.Logger, **fields: Any) -> None:
        self._logger = logger
        self._fields = fields

    def bind(self, **fields: Any) -> EventLogger:
        return EventLogger(self._logger, **{**self._fields, **fields})

    def log(self, level: int, event: str, **fields: Any) -> None:
        if self._logger.isEnabledFor(level):
            payload = {
                key: value
                for key, value in {**self._fields, **fields}.items()
                if value is not None
            }
            self._logger.log(
                level, json.dumps({**payload, "event": event}, sort_keys=True)
            )
