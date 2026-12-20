"""Liveness file for the external watchdog: data/heartbeat.json, replaced atomically."""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger("order_hunter.heartbeat")


def _iso(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    return moment.astimezone(UTC).isoformat(timespec="seconds")


class Heartbeat:
    def __init__(self, path: Path, *, kwork_interval_seconds: int, loop_interval_seconds: int) -> None:
        self.path = path
        self.kwork_interval_seconds = int(kwork_interval_seconds)
        self.loop_interval_seconds = int(loop_interval_seconds)
        self.last_kwork_poll_at: datetime | None = None
        self.paused = False
        self.telegram_ok = True

    def kwork_polled(self, now: datetime | None = None) -> None:
        self.last_kwork_poll_at = now or datetime.now(tz=UTC)
        self.write(now)

    def payload(self, now: datetime | None = None) -> dict:
        return {
            "pid": os.getpid(),
            "updated_at": _iso(now or datetime.now(tz=UTC)),
            "last_kwork_poll_at": _iso(self.last_kwork_poll_at),
            "kwork_interval_seconds": self.kwork_interval_seconds,
            "loop_interval_seconds": self.loop_interval_seconds,
            "paused": bool(self.paused),
            "telegram_ok": bool(self.telegram_ok),
        }

    def write(self, now: datetime | None = None) -> None:
        temp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps(self.payload(now), ensure_ascii=False), encoding="utf-8")
            os.replace(temp, self.path)
        except OSError as error:
            logger.warning("Heartbeat write failed: %s", type(error).__name__)
