from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from bot.database import SeenStorage
from bot.owner_commands import OwnerCommands, latest_refresh_slot
from bot.run_control import RunControl

MSK = timezone(timedelta(hours=3))


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=MSK)


def _commands(storage: SeenStorage) -> OwnerCommands:
    async def _idle():
        return None

    return OwnerCommands(storage, RunControl(), _idle)


def _setup(tmp_path, monkeypatch) -> tuple[SeenStorage, list[datetime]]:
    calls: list[datetime] = []
    monkeypatch.setattr("bot.owner_commands.refresh_suggestions", lambda store, now: calls.append(now))
    monkeypatch.setattr("bot.owner_commands.moscow_tz", lambda: MSK)
    return SeenStorage(tmp_path / "orders.db"), calls


def test_latest_slot_boundaries():
    assert latest_refresh_slot(_at(20, 9, 59), MSK) == _at(19, 20).astimezone(UTC)
    assert latest_refresh_slot(_at(20, 10), MSK) == _at(20, 10).astimezone(UTC)
    assert latest_refresh_slot(_at(20, 19, 59), MSK) == _at(20, 10).astimezone(UTC)
    assert latest_refresh_slot(_at(20, 23, 59), MSK) == _at(20, 20).astimezone(UTC)
    assert latest_refresh_slot(_at(21, 0, 1), MSK) == _at(20, 20).astimezone(UTC)


def test_start_at_11_after_missed_10_refreshes_once(tmp_path, monkeypatch):
    storage, calls = _setup(tmp_path, monkeypatch)
    storage.set_notice("suggestions_slot", _at(19, 20).astimezone(UTC).isoformat(timespec="seconds"))
    commands = _commands(storage)
    assert commands.refresh_daily(_at(20, 11)) is True
    assert calls == [_at(20, 11)]


def test_running_from_11_to_19_does_nothing_after_catch_up(tmp_path, monkeypatch):
    storage, calls = _setup(tmp_path, monkeypatch)
    commands = _commands(storage)
    moment = _at(20, 11)
    while moment <= _at(20, 19):
        commands.refresh_daily(moment)
        moment += timedelta(minutes=5)
    assert calls == [_at(20, 11)]


def test_restart_after_done_refresh_does_not_repeat(tmp_path, monkeypatch):
    storage, calls = _setup(tmp_path, monkeypatch)
    _commands(storage).refresh_daily(_at(20, 10, 2))
    restarted = _commands(SeenStorage(tmp_path / "orders.db"))
    assert restarted.refresh_daily(_at(20, 10, 30)) is False
    assert restarted.refresh_daily(_at(20, 19, 55)) is False
    assert calls == [_at(20, 10, 2)]


def test_crossing_20_and_midnight(tmp_path, monkeypatch):
    storage, calls = _setup(tmp_path, monkeypatch)
    commands = _commands(storage)
    for moment in (_at(20, 19, 55), _at(20, 20, 0), _at(20, 20, 5), _at(20, 23, 59), _at(21, 0, 1), _at(21, 9, 59)):
        commands.refresh_daily(moment)
    assert calls == [_at(20, 19, 55), _at(20, 20, 0)]
    commands.refresh_daily(_at(21, 10, 0))
    assert calls[-1] == _at(21, 10, 0)


def test_several_missed_slots_collapse_into_one(tmp_path, monkeypatch):
    storage, calls = _setup(tmp_path, monkeypatch)
    commands = _commands(storage)
    commands.refresh_daily(_at(18, 10, 5))
    commands.refresh_daily(_at(20, 21))
    commands.refresh_daily(_at(20, 22))
    assert calls == [_at(18, 10, 5), _at(20, 21)]


def test_real_moscow_zone_matches_fixed_offset():
    assert latest_refresh_slot(datetime(2026, 12, 20, 7, 30, tzinfo=UTC)) == datetime(2026, 12, 20, 7, 0, tzinfo=UTC)
