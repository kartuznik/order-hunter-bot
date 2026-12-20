"""/restart in the order bot: owner-only menu, one request file per tap, start message after a restart."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.append(str(Path(__file__).resolve().parents[1]))

import bot.main as main_module
from bot import stats_listener
from bot.config import Settings
from bot.database import SeenStorage
from bot.notifier import Notifier
from bot.owner_commands import OwnerCommands, command_name, restart_keyboard
from bot.restart_requests import NOTICE_FILE, REQUESTS_DIR
from bot.run_control import RunControl


async def _idle():
    return None


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str, object]] = []
        self.answers: list[str] = []

    async def send_message(self, *, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))

    async def answer_callback_query(self, query_id, text=""):
        self.answers.append(text)

    async def edit_message_reply_markup(self, **kwargs):
        return None


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None, TELEGRAM_BOT_TOKEN="123456:TEST", NOTIFY_CHAT_IDS="1",
        DB_PATH=str(tmp_path / "orders.db"), ENABLE_KWORK_IMAP=False, ENABLE_KWORK=False,
    )


def _commands(tmp_path: Path) -> OwnerCommands:
    return OwnerCommands(SeenStorage(tmp_path / "orders.db"), RunControl(), _idle, data_dir=tmp_path)


def _message(chat_id: int, text: str):
    return SimpleNamespace(callback_query=None, message=SimpleNamespace(chat=SimpleNamespace(id=chat_id), text=text))


def _callback(chat_id: int, data: str):
    message = SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=7)
    return SimpleNamespace(callback_query=SimpleNamespace(id="q", data=data, message=message), message=None)


def _requests(tmp_path: Path) -> list[dict]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in (tmp_path / REQUESTS_DIR).glob("*.json")]


def test_restart_menu_for_owner_only(tmp_path):
    settings, commands, bot = _settings(tmp_path), _commands(tmp_path), FakeBot()
    assert command_name("/restart") == "/restart"
    asyncio.run(stats_listener._handle_update(bot, settings, None, commands, _message(1, "/restart")))
    chat_id, text, markup = bot.sent[0]
    assert chat_id == 1 and text.startswith("Какого бота перезапустить?")
    assert [[b.text for b in row] for row in markup.inline_keyboard] == [
        ["🔄 Перезапустить бота вакансий"], ["🔄 Перезапустить бота заказов"], ["🔄 Перезапустить оба"], ["📟 Статус"],
    ]
    stranger = FakeBot()
    asyncio.run(stats_listener._handle_update(stranger, settings, None, commands, _message(99, "/restart")))
    assert [item[1] for item in stranger.sent] == ["Недостаточно прав."]


def test_restart_button_writes_request_and_answers(tmp_path):
    settings, commands, bot = _settings(tmp_path), _commands(tmp_path), FakeBot()
    asyncio.run(stats_listener._handle_callback(bot, settings, commands, _callback(1, "rst:v").callback_query))
    assert bot.answers[0].startswith("Запрос принят: перезапуск бота вакансий выполнит сторож")
    saved = _requests(tmp_path)
    assert len(saved) == 1 and saved[0]["target"] == "vacancy" and saved[0]["via"] == "order"
    asyncio.run(stats_listener._handle_callback(bot, settings, commands, _callback(1, "rst:v").callback_query))
    assert "уже принят" in bot.answers[1]
    assert len(_requests(tmp_path)) == 1


def test_stranger_button_writes_nothing(tmp_path):
    settings, commands, bot = _settings(tmp_path), _commands(tmp_path), FakeBot()
    asyncio.run(stats_listener._handle_callback(bot, settings, commands, _callback(99, "rst:b").callback_query))
    assert bot.answers == ["Недостаточно прав."]
    assert not (tmp_path / REQUESTS_DIR).exists()


def test_keyboard_callbacks():
    assert [row[0].callback_data for row in restart_keyboard().inline_keyboard] == ["rst:v", "rst:o", "rst:b", "rst:s"]


def test_start_message_after_watchdog_restart(tmp_path):
    settings = _settings(tmp_path)
    bot = FakeBot()
    notifier = Notifier(settings)
    notifier._bot = bot
    (tmp_path / NOTICE_FILE).write_text(json.dumps({"reason": "запрос из Telegram"}), encoding="utf-8")
    assert asyncio.run(main_module.announce_start(notifier, tmp_path, asyncio.Event())) is True
    assert [item[1] for item in bot.sent] == ["✅ Бот заказов снова запущен (причина перезапуска: запрос из Telegram)."]
    assert not (tmp_path / NOTICE_FILE).exists()
    asyncio.run(main_module.announce_start(notifier, tmp_path, asyncio.Event()))
    assert bot.sent[-1][1] == "🧪 Order Hunter стартовал. Тестовое уведомление."
