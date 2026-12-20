from __future__ import annotations

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from bot.database import SeenStorage
from bot.owner_commands import format_run_stats


def _save(storage: SeenStorage, *, found: int, new_sent: int, auth_error: str = "") -> None:
    storage.save_run(
        started_at="2026-12-20 12:00", source="kwork", found=found, passed=new_sent,
        new_sent=new_sent, parked=0, auth_error=auth_error, reasons={},
    )


def test_run_stats_shows_status_and_daily_polls(tmp_path):
    storage = SeenStorage(tmp_path / "orders.db")
    _save(storage, found=12, new_sent=2)
    _save(storage, found=0, new_sent=0, auth_error="временный сбой источника (HTTP 429), повтор через 2 мин")
    _save(storage, found=12, new_sent=0)

    text = format_run_stats(storage.runs())

    assert "статус: новых нет" in text
    assert "опросов за 24 ч: 3 (со сбоем: 1)" in text


def test_failed_run_reads_as_source_failure(tmp_path):
    storage = SeenStorage(tmp_path / "orders.db")
    _save(storage, found=0, new_sent=0, auth_error="временный сбой источника (нет соединения), повтор через 2 мин")

    text = format_run_stats(storage.runs())

    assert "статус: сбой источника" in text
    assert "прогон не состоялся" in text
    assert storage.run_counts()["kwork"] == (1, 1)
