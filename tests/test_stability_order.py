"""Offline failure scenarios: Telegram down or rate-limited, a pass that dies midway, a bad DB file."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage

sys.path.append(str(Path(__file__).resolve().parents[1]))

import bot.main as main_module
import bot.notifier as notifier_module
from bot.config import Settings
from bot.database import DatabaseFileError, SeenStorage, check_database_file, run_status
from bot.heartbeat import Heartbeat
from bot.models import OrderCard
from bot.notifier import Notifier
from bot.single_instance import acquire, is_locked, lock_pid

REPO = Path(__file__).resolve().parents[1]
METHOD = SendMessage(chat_id=1, text="x")


class Halt(BaseException):
    """Stands in for the process being killed in the middle of a pass."""


class FakeBot:
    def __init__(self, script=None) -> None:
        self.script = list(script or [])
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, *, chat_id, text, reply_markup=None):
        action = self.script.pop(0) if self.script else "ok"
        if action == "down":
            raise TelegramNetworkError(method=METHOD, message="offline")
        if isinstance(action, tuple) and action[0] == "retry":
            raise TelegramRetryAfter(method=METHOD, message="flood", retry_after=action[1])
        if action == "bad":
            raise TelegramBadRequest(method=METHOD, message="bad")
        if action == "halt":
            raise Halt()
        self.sent.append((chat_id, text))

    @property
    def session(self):
        class _S:
            async def close(self):
                return None

        return _S()


def _settings(tmp_path: Path, **extra) -> Settings:
    values = {
        "TELEGRAM_BOT_TOKEN": "123456:TEST",
        "NOTIFY_CHAT_IDS": "1",
        "DB_PATH": str(tmp_path / "orders.db"),
        "ENABLE_KWORK_IMAP": False,
        "ENABLE_KWORK": False,
    }
    values.update(extra)
    return Settings(_env_file=None, **values)


def _notifier(settings: Settings, bot: FakeBot) -> Notifier:
    notifier = Notifier(settings)
    notifier._bot = bot
    return notifier


def _card(number: int, title: str = "Python бот для Telegram") -> OrderCard:
    return OrderCard(
        source="kwork_api",
        external_id=str(number),
        title=f"{title} {number}",
        link=f"https://kwork.ru/projects/{number}",
        description="нужен бот на aiogram",
        price="15000",
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    return settings, SeenStorage(settings.db_file)


def test_telegram_down_keeps_card_unseen_and_resends_once(env):
    settings, storage = env
    bot = FakeBot(["down"])
    notifier = _notifier(settings, bot)
    first = asyncio.run(main_module._accept_cards(storage, notifier, [_card(1), _card(2)]))
    assert first["sent_notifications"] == 0 and first["queued"] == 2
    assert not storage.is_seen("kwork_api", "1") and not storage.is_seen("kwork_api", "2")
    assert storage.outbox_size() == 2
    assert notifier.telegram_ok is False

    later = datetime.now(tz=UTC) + timedelta(minutes=5)
    flushed = asyncio.run(main_module.flush_outbox(storage, notifier, later))
    assert flushed == {"sent": 2, "pending": 0, "blocked": 0}
    assert storage.is_seen("kwork_api", "1") and storage.is_seen("kwork_api", "2")
    again = asyncio.run(main_module._accept_cards(storage, notifier, [_card(1), _card(2)]))
    assert again["sent_notifications"] == 0
    assert len(bot.sent) == 2


def test_short_retry_after_is_waited_long_one_is_queued(env, monkeypatch):
    settings, storage = env
    waits: list[float] = []

    async def fake_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(notifier_module.asyncio, "sleep", fake_sleep)
    bot = FakeBot([("retry", 3)])
    notifier = _notifier(settings, bot)
    result = asyncio.run(main_module._accept_cards(storage, notifier, [_card(1)]))
    assert waits == [3] and result["sent_notifications"] == 1 and storage.is_seen("kwork_api", "1")

    bot.script = [("retry", 120)]
    now = datetime.now(tz=UTC)
    result = asyncio.run(main_module._accept_cards(storage, notifier, [_card(2), _card(3)]))
    assert result["sent_notifications"] == 0 and result["queued"] == 2
    row = {item["external_id"]: item for item in storage.outbox_due(now + timedelta(days=1))}
    retry_at = datetime.fromisoformat(row["2"]["next_attempt_at"])
    assert retry_at >= now + timedelta(seconds=115)
    assert asyncio.run(main_module.flush_outbox(storage, notifier, now + timedelta(seconds=30)))["sent"] == 1
    assert storage.is_seen("kwork_api", "3") and not storage.is_seen("kwork_api", "2")
    assert asyncio.run(main_module.flush_outbox(storage, notifier, now + timedelta(seconds=130)))["sent"] == 1
    assert [text.rsplit(" ", 1)[-1] for _chat, text in bot.sent].count("https://kwork.ru/projects/2") == 1


def test_pass_killed_midway_loses_nothing_and_sends_once(env):
    settings, storage = env
    bot = FakeBot(["ok", "halt"])
    notifier = _notifier(settings, bot)
    cards = [_card(1), _card(2), _card(3)]
    with pytest.raises(Halt):
        asyncio.run(main_module._accept_cards(storage, notifier, cards))
    restarted = SeenStorage(settings.db_file)
    assert restarted.is_seen("kwork_api", "1")
    assert restarted.outbox_has("kwork_api", "2") and not restarted.is_seen("kwork_api", "2")
    result = asyncio.run(main_module._accept_cards(restarted, _notifier(settings, bot), cards))
    assert result["sent_notifications"] == 2
    links = [text.splitlines()[-1] for _chat, text in bot.sent]
    assert sorted(links) == sorted(f"Ссылка: https://kwork.ru/projects/{n}" for n in (1, 2, 3))
    assert restarted.outbox_size() == 0


def test_rejected_message_gives_up_after_limit(env, monkeypatch):
    settings, storage = env
    monkeypatch.setattr(main_module, "OUTBOX_GIVE_UP_ATTEMPTS", 2)
    bot = FakeBot(["bad", "bad"])
    notifier = _notifier(settings, bot)
    asyncio.run(main_module._accept_cards(storage, notifier, [_card(1)]))
    assert storage.outbox_size() == 1
    asyncio.run(main_module.flush_outbox(storage, notifier, datetime.now(tz=UTC) + timedelta(hours=1)))
    assert storage.outbox_size() == 0 and storage.is_seen("kwork_api", "1")


def test_red_word_and_kind_are_journaled(env):
    settings, storage = env
    with storage._connect() as conn:
        conn.execute("INSERT INTO order_title_red VALUES ('изображен', 1, '2026-12-01')")
        conn.commit()
    notifier = _notifier(settings, FakeBot())
    cards = [
        _card(1, "Python обработка изображений"),
        _card(2, "Нарисовать логотип и баннер"),
    ]
    asyncio.run(main_module._accept_cards(storage, notifier, cards))
    rows = {row["order_id"]: row for row in storage.red_rejections()}
    assert rows["1"]["word"] == "изображен" and rows["1"]["kind"] == "title_dynamic"
    assert rows["2"]["kind"] == "builtin" and rows["2"]["word"]
    assert set(rows["1"]) == {"word", "kind", "title", "order_id", "rejected_at"}
    assert storage.red_rejections("2999-01-01") == []


def test_run_status_separates_failure_from_nothing_new(tmp_path):
    assert run_status(auth_error="временный сбой источника (HTTP 503)", found=0, new_sent=0) == "source_failed"
    assert run_status(auth_error="auth", found=0, new_sent=0) == "auth_failed"
    assert run_status(auth_error="", found=12, new_sent=0) == "no_new"
    assert run_status(auth_error="", found=12, new_sent=2) == "sent"
    storage = SeenStorage(tmp_path / "o.db")
    storage.save_run(
        started_at="x", source="kwork", found=0, passed=0, new_sent=0, parked=0,
        auth_error="временный сбой источника (HTTP 429), повтор через 2 мин", reasons={},
    )
    assert storage.runs()[0]["status"] == "source_failed"


def test_startup_message_retries_with_growing_pause(env, monkeypatch):
    settings, _storage = env
    monkeypatch.setattr(notifier_module, "STARTUP_BACKOFF_FIRST", 0.01)
    monkeypatch.setattr(notifier_module, "STARTUP_BACKOFF_MAX", 0.04)
    bot = FakeBot(["down", "down", "down"])
    notifier = _notifier(settings, bot)
    assert asyncio.run(notifier.announce_startup(asyncio.Event())) is True
    assert len(bot.sent) == 1 and notifier.telegram_ok


def test_start_without_telegram_keeps_kwork_polling(env, monkeypatch, tmp_path):
    """«Старт без Telegram»: every send fails, yet the process stays up and Kwork is polled."""
    settings, _storage = env
    monkeypatch.setattr(notifier_module, "STARTUP_BACKOFF_FIRST", 0.01)
    bot = FakeBot(["down"] * 1000)

    def notifier_factory(conf):
        return _notifier(conf, bot)

    async def no_listener(**_kwargs):
        return None

    stop = asyncio.Event()
    ticks: list[int] = []

    async def fake_tick(**_kwargs):
        from bot.kwork_api import KworkTickResult

        ticks.append(1)
        if len(ticks) >= 2:
            stop.set()
        return KworkTickResult()

    monkeypatch.setattr(main_module, "Notifier", notifier_factory)
    monkeypatch.setattr(main_module, "run_stats_listener", no_listener)
    monkeypatch.setattr(main_module, "_kwork_tick", fake_tick)
    monkeypatch.setattr(main_module, "run_kwork_loop", _fast_loop(main_module.run_kwork_loop))

    async def scenario():
        await asyncio.wait_for(main_module.main(stop), timeout=20)

    asyncio.run(scenario())
    assert len(ticks) >= 2
    heartbeat = (tmp_path / "heartbeat.json").read_text(encoding="utf-8")
    assert '"telegram_ok": false' in heartbeat and '"last_kwork_poll_at": "' in heartbeat


def _fast_loop(original):
    async def loop(**kwargs):
        kwargs["wait_seconds"] = lambda: (0.01, 0)
        return await original(**kwargs)

    return loop


def test_heartbeat_file_fields(tmp_path):
    beat = Heartbeat(tmp_path / "heartbeat.json", kwork_interval_seconds=900, loop_interval_seconds=180)
    beat.paused = True
    beat.kwork_polled(datetime(2026, 12, 20, 12, 0, tzinfo=UTC))
    import json

    data = json.loads((tmp_path / "heartbeat.json").read_text(encoding="utf-8"))
    assert data["pid"] == os.getpid()
    assert data["last_kwork_poll_at"] == "2026-12-20T12:00:00+00:00"
    assert data["kwork_interval_seconds"] == 900 and data["paused"] is True and data["telegram_ok"] is True
    assert not (tmp_path / "heartbeat.json.tmp").exists()


def test_empty_or_foreign_db_file_is_not_replaced(tmp_path):
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    with pytest.raises(DatabaseFileError):
        SeenStorage(empty)
    assert empty.stat().st_size == 0
    foreign = tmp_path / "foreign.db"
    foreign.write_bytes(b"not a database at all" * 10)
    with pytest.raises(DatabaseFileError):
        SeenStorage(foreign)
    broken = tmp_path / "broken.db"
    SeenStorage(broken)
    data = bytearray(broken.read_bytes())
    data[100:] = b"\xff" * (len(data) - 100)
    broken.write_bytes(bytes(data))
    with pytest.raises(DatabaseFileError):
        check_database_file(broken, deep=True)
    fresh = tmp_path / "fresh.db"
    SeenStorage(fresh)
    check_database_file(fresh, deep=True)


def _run_bot(tmp_path: Path, db: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update(
        {
            "DB_PATH": str(db),
            "TELEGRAM_BOT_TOKEN": "PLACEHOLDER",
            "ENABLE_KWORK_IMAP": "false",
            "PYTHONPATH": os.pathsep.join(path for path in sys.path if path),
            "PYTHONIOENCODING": "utf-8",
        }
    )
    code = "import sys; from bot.main import run; sys.exit(run())"
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


def test_empty_db_file_stops_the_bot_with_code_4(tmp_path):
    db = tmp_path / "data" / "order_hunter.db"
    db.parent.mkdir()
    db.write_bytes(b"")
    result = _run_bot(tmp_path, db)
    assert result.returncode == 4, result.stderr[-2000:]
    assert "пустой" in result.stderr
    assert db.stat().st_size == 0
    log = (db.parent / "logs" / "order-hunter.log").read_text(encoding="utf-8")
    assert "пустой" in log


def test_second_copy_exits_with_code_3(tmp_path):
    db = tmp_path / "data" / "order_hunter.db"
    db.parent.mkdir()
    held = acquire(db.parent / "bot.lock")
    assert held is not None
    try:
        assert is_locked(db.parent / "bot.lock")
        assert lock_pid(db.parent / "bot.lock") == os.getpid()
        assert acquire(db.parent / "bot.lock") is None
        result = _run_bot(tmp_path, db)
        assert result.returncode == 3, result.stderr[-2000:]
        assert "already running" in result.stderr
        assert not db.exists()
    finally:
        held.release()
    assert not is_locked(db.parent / "bot.lock")
    again = acquire(db.parent / "bot.lock")
    assert again is not None
    again.release()
