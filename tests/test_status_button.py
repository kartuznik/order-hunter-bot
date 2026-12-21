"""«Статус» button in the order bot: owner only, a separate message with both bots."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.append(str(Path(__file__).resolve().parents[1]))

from bot import stats_listener
from bot.config import Settings
from bot.database import SeenStorage
from bot.owner_commands import OwnerCommands
from bot.restart_requests import REQUESTS_DIR, STATUS_FILE, status_text
from bot.run_control import RunControl

NOW = datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)


async def _idle():
    return None


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.answers: list[str] = []

    async def send_message(self, *, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text))

    async def answer_callback_query(self, query_id, text=""):
        self.answers.append(text)

    async def edit_message_reply_markup(self, **kwargs):
        return None


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None, TELEGRAM_BOT_TOKEN="123456:TEST", NOTIFY_CHAT_IDS="1",
        DB_PATH=str(tmp_path / "orders.db"), ENABLE_KWORK_IMAP=False, ENABLE_KWORK=False,
    )


def _query(chat_id: int, data: str = "rst:s"):
    return SimpleNamespace(id="q", data=data, message=SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=7))


def _write_status(order_dir: Path, vacancy_dir: Path) -> None:
    payload = {
        "checked_at": (NOW - timedelta(minutes=3)).isoformat(),
        "bots": {
            "vacancy": {"data_dir": str(vacancy_dir), "running": False, "status": "down", "started_at": None,
                        "commit": None, "last_restart": {"at": "2026-12-20T14:00:00+00:00", "reason": "бот не работал"}},
            "order": {"data_dir": str(order_dir), "running": True, "status": "ok",
                      "started_at": "2026-12-20T14:36:00+00:00",
                      "commit": {"hash": "def5678", "branch": "feature/x",
                                 "note": "код изменён после запуска, бот работает на прежней версии"},
                      "last_restart": {"at": "2026-12-20T14:36:00+00:00", "reason": "запрос из Telegram"}},
        },
    }
    (order_dir / STATUS_FILE).write_text(json.dumps(payload), encoding="utf-8")


def test_status_text_from_order_bot(tmp_path):
    _write_status(tmp_path, tmp_path / "vacancy")
    text = status_text(tmp_path, "order", now=NOW)
    assert "Бот вакансий: не работает (по последней проверке сторожа)" in text
    assert "• время запуска: нет данных" in text and "• коммит: не удалось определить" in text
    assert "• последний перезапуск сторожем: 20.12 17:00 МСК, причина: бот не работал" in text
    assert "Бот заказов: работает (отвечает на эту кнопку)" in text
    assert "• запущен: 20.12 17:36 МСК" in text
    assert "• коммит: def5678 (ветка feature/x) — код изменён после запуска, бот работает на прежней версии" in text
    assert "причина: запрос из Telegram" in text
    assert "без супервизора" not in text


def test_status_warns_when_bot_runs_without_supervisor(tmp_path):
    _write_status(tmp_path, tmp_path / "vacancy")
    payload = json.loads((tmp_path / STATUS_FILE).read_text(encoding="utf-8"))
    payload["bots"]["order"]["supervised"] = False
    payload["bots"]["vacancy"]["supervised"] = False
    (tmp_path / STATUS_FILE).write_text(json.dumps(payload), encoding="utf-8")
    text = status_text(tmp_path, "order", now=NOW)
    warning = "• ⚠️ работает без супервизора: если бот упадёт, его поднимет только сторож (до 5 минут)"
    assert text.count(warning) == 1
    order_part = text.split("Бот заказов:")[1]
    assert warning in order_part


def test_status_button_sends_message_to_owner(tmp_path):
    _write_status(tmp_path, tmp_path / "vacancy")
    commands = OwnerCommands(SeenStorage(tmp_path / "orders.db"), RunControl(), _idle, data_dir=tmp_path)
    bot = FakeBot()
    asyncio.run(stats_listener._handle_callback(bot, _settings(tmp_path), commands, _query(1)))
    assert bot.answers == [""]
    assert len(bot.sent) == 1 and bot.sent[0][0] == 1 and bot.sent[0][1].startswith("📟 Статус хантеров")
    assert not (tmp_path / REQUESTS_DIR).exists()


def test_status_button_denied_to_stranger(tmp_path):
    commands = OwnerCommands(SeenStorage(tmp_path / "orders.db"), RunControl(), _idle, data_dir=tmp_path)
    bot = FakeBot()
    asyncio.run(stats_listener._handle_callback(bot, _settings(tmp_path), commands, _query(99)))
    assert bot.answers == ["Недостаточно прав."] and bot.sent == []


def test_status_without_data_dir():
    commands = OwnerCommands(SimpleNamespace(), RunControl(), _idle)
    assert commands.handle_callback("rst:s") == ("Статус недоступен: не задана папка данных.", None)
