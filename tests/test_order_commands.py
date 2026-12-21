"""Order bot command set (7), tabs of /stats and /filters, /pause, /health, command menu and mobile layout."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.append(str(Path(__file__).resolve().parents[1]))

from bot import panels, stats_listener
from bot.database import SeenStorage
from bot.keyboard_layout import TAB_TEXT_LIMIT, check_rows
from bot.kwork_api import KworkTickResult
from bot.owner_commands import COMMANDS, OwnerCommands, command_name, format_parked
from bot.run_control import RunControl

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
SEVEN = ["search", "pause", "stats", "filters", "health", "restart", "help"]


class FakeBot:
    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.answers: list[tuple] = []
        self.menus: list[tuple] = []
        self.get_me_calls = 0

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append({"chat_id": chat_id, "text": text, "markup": reply_markup})

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, "markup": reply_markup})

    async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": None, "markup": reply_markup})

    async def answer_callback_query(self, query_id, text=None):
        self.answers.append((query_id, text))

    async def set_my_commands(self, commands, scope=None):
        if self.failures:
            self.failures -= 1
            raise ConnectionError("temporary")
        self.menus.append((type(scope).__name__, [command.command for command in commands]))

    async def get_me(self):
        self.get_me_calls += 1
        return SimpleNamespace(id=1)


def _settings(chats=(1,)):
    return SimpleNamespace(
        notify_chat_ids=set(chats),
        dry_run=False,
        kwork_token="",
        KWORK_TOKEN_UPDATED_AT="",
        KWORK_TOKEN_WARN_DAYS=7,
    )


def _commands(tmp_path: Path) -> tuple[SeenStorage, OwnerCommands]:
    storage = SeenStorage(tmp_path / "orders.db")

    async def _idle():
        return KworkTickResult()

    return storage, OwnerCommands(storage, RunControl(), _idle, data_dir=tmp_path)


def _labels(markup) -> list[list[str]]:
    return [[button.text for button in row] for row in markup.inline_keyboard]


def _all_callbacks(markup) -> list[str]:
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def _update(text: str, chat: int = 1):
    return SimpleNamespace(
        callback_query=None,
        message=SimpleNamespace(text=text, chat=SimpleNamespace(id=chat)),
    )


def _query(data: str, chat: int = 1):
    return SimpleNamespace(id="q1", data=data, message=SimpleNamespace(chat=SimpleNamespace(id=chat), message_id=7))


def test_command_set_is_seven_and_removed_names_are_gone():
    assert COMMANDS == {"/search", "/pause", "/stats", "/filters", "/health", "/restart", "/help"}
    for old in (
        "/run_now", "/run_stats", "/resume", "/feedback_stats", "/kwork_token_status",
        "/parked", "/parked_clear", "/suggestions", "/rejected_stats", "/blacklist", "/filter_audit",
    ):
        assert command_name(old) is None, old
    assert command_name("/search@some_bot") == "/search"


def test_menu_is_set_in_default_and_private_scopes():
    bot = FakeBot()
    asyncio.run(stats_listener.register_commands(bot, asyncio.Event()))
    assert [scope for scope, _names in bot.menus] == ["BotCommandScopeDefault", "BotCommandScopeAllPrivateChats"]
    assert all(names == SEVEN for _scope, names in bot.menus)


def test_menu_retries_until_telegram_accepts(monkeypatch):
    monkeypatch.setattr(stats_listener, "POLL_BACKOFF_FIRST", 0)
    bot = FakeBot(failures=2)
    asyncio.run(stats_listener.register_commands(bot, asyncio.Event()))
    assert len(bot.menus) == 2


def test_every_tab_fits_the_phone_layout(tmp_path: Path):
    storage, commands = _commands(tmp_path)
    pages = [("s", tab) for tab in panels.STATS_TABS] + [("f", tab) for tab in panels.FILTERS_TABS]
    for scope, tab in pages:
        view = panels.page(scope, tab, storage=storage, commands=commands, now=NOW)
        assert view.text.splitlines()[0] == f"{panels.TITLES[scope]} · {panels.TAB_NAMES[tab]}"
        assert check_rows(_labels(view.markup)) == [], (scope, tab)
        assert all(len(data.encode("utf-8")) <= 64 for data in _all_callbacks(view.markup))
        assert "🔄 Обновить" in sum(_labels(view.markup), [])


def test_stats_tabs_show_the_four_views(tmp_path: Path):
    storage, commands = _commands(tmp_path)
    nav = sum(_labels(panels.page("s", "r", storage=storage, commands=commands, now=NOW).markup), [])
    assert {"🏃 Прогоны", "👍 Оценки", "🚫 Отказы", "🔎 Аудит"} <= set(nav)
    runs = panels.page("s", "r", storage=storage, commands=commands, now=NOW).text
    assert "просмотрено заказов: 0" in runs and "seen_total" not in runs
    evaluations = panels.page("s", "v", storage=storage, commands=commands, now=NOW).text
    assert "Фидбэк за 30 дней" in evaluations
    assert "Причины мусора:" in evaluations and "Причины «релевантно, но…»:" in evaluations
    assert "Отказов по красным словам пока не записано." in panels.page(
        "s", "a", storage=storage, commands=commands, now=NOW
    ).text
    assert "Отсев за 30 дней" in panels.page("s", "j", storage=storage, commands=commands, now=NOW).text


def test_long_tab_is_trimmed_and_full_button_sends_the_rest(tmp_path: Path):
    storage, commands = _commands(tmp_path)
    for index in range(400):
        storage.blacklist_add(f"паттерн номер {index} с длинным текстом", source="manual", added_at=NOW.isoformat())
    view = panels.page("f", "b", storage=storage, commands=commands, now=NOW)
    assert len(view.text) <= TAB_TEXT_LIMIT
    assert view.rest and all(len(chunk) <= TAB_TEXT_LIMIT for chunk in view.rest)
    assert "tab:full:f:b" in _all_callbacks(view.markup)
    removals = [data for data in _all_callbacks(view.markup) if data.startswith("tab:bd:")]
    assert len(removals) == panels.MAX_BLACKLIST_BUTTONS


def test_blacklist_button_removes_the_clean_pattern(tmp_path: Path):
    storage, commands = _commands(tmp_path)
    storage.blacklist_add("Bad", source="manual", added_at=NOW.isoformat())
    assert "Bad (вручную)" in panels.page("f", "b", storage=storage, commands=commands, now=NOW).text
    toast, target = panels.apply_action(
        f"tab:bd:{panels.digest('Bad')}", storage=storage, commands=commands, now=NOW
    )
    assert toast == "Паттерн удалён."
    assert target == ("f", "b", False)
    assert storage.blacklist_entries() == []


def test_parked_clear_needs_confirmation(tmp_path: Path):
    storage, commands = _commands(tmp_path)
    storage.park_order(order_id="15", title="Python api", price="5000", score=2, now=NOW, days=7)
    first = panels.page("f", "p", storage=storage, commands=commands, now=NOW)
    assert "tab:pc" in _all_callbacks(first.markup)
    toast, target = panels.apply_action("tab:pc", storage=storage, commands=commands, now=NOW)
    assert (toast, target) == ("", ("f", "p", True))
    asked = panels.page("f", "p", storage=storage, commands=commands, now=NOW, confirm=True)
    assert {"✅ Да, очистить", "↩️ Отмена"} <= set(sum(_labels(asked.markup), []))
    toast, _target = panels.apply_action("tab:py", storage=storage, commands=commands, now=NOW)
    assert toast == "Парковка очищена: 1."
    assert format_parked(storage, now=NOW) == "Парковка пуста."


def test_stale_and_unknown_buttons_are_refused(tmp_path: Path):
    storage, commands = _commands(tmp_path)
    assert panels.apply_action("tab:zz:9", storage=storage, commands=commands, now=NOW) == (
        "Кнопка устарела.",
        None,
    )
    toast, target = panels.apply_action("tab:ok:999", storage=storage, commands=commands, now=NOW)
    assert toast and target == ("f", "s", False)


def test_pause_button_toggles_both_ways():
    text, markup = panels.pause_page(False)
    assert "идут по расписанию" in text
    assert _labels(markup) == [["⏸ Пауза"]] and _all_callbacks(markup) == ["pz:t"]
    text, markup = panels.pause_page(True)
    assert "на паузе" in text and "/search" in text
    assert _labels(markup) == [["▶️ Возобновить"]]


def test_health_lists_every_check(tmp_path: Path):
    storage, commands = _commands(tmp_path)
    text = panels.health_text(storage=storage, settings=_settings(), commands=commands, now=NOW, telegram="доступен")
    assert "Telegram: доступен" in text
    assert "База данных: ok" in text
    assert "Kwork token" in text and "задан: нет" in text
    assert "Прогонов Kwork ещё не было." in text
    assert "Супервизор" in text
    assert "Автопрогоны: идут по расписанию" in text


def test_health_without_data_dir_says_so(tmp_path: Path):
    storage, commands = _commands(tmp_path)
    commands.data_dir = None
    text = panels.health_text(storage=storage, settings=_settings(), commands=commands, now=NOW, telegram="доступен")
    assert "не задана папка данных" in text


def test_quick_check_reports_ok(tmp_path: Path):
    storage, _unused = _commands(tmp_path)
    assert storage.quick_check() == "ok"


def test_messages_route_to_the_new_commands(tmp_path: Path):
    storage, commands = _commands(tmp_path)
    bot = FakeBot()
    settings = _settings()

    async def scenario():
        await stats_listener._handle_update(bot, settings, storage, commands, _update("/help"))
        await stats_listener._handle_update(bot, settings, storage, commands, _update("/pause"))
        await stats_listener._handle_update(bot, settings, storage, commands, _update("/stats"))
        await stats_listener._handle_update(bot, settings, storage, commands, _update("/filters"))
        await stats_listener._handle_update(bot, settings, storage, commands, _update("/health"))
        await stats_listener._handle_update(bot, settings, storage, commands, _update("/filters blacklist add Bad"))
        await stats_listener._handle_update(bot, settings, storage, commands, _update("/run_now"))
        await stats_listener._handle_update(bot, settings, storage, commands, _update("/stats", chat=99))

    asyncio.run(scenario())
    texts = [item["text"] for item in bot.sent]
    assert "/filters blacklist add" in texts[0] and "/health" in texts[0]
    assert _labels(bot.sent[1]["markup"]) == [["⏸ Пауза"]]
    assert texts[2].startswith("📊 Статистика · 🏃 Прогоны")
    assert texts[3].startswith("🧰 Фильтры · 💡 Предложения")
    assert texts[4].startswith("🩺 Здоровье бота")
    assert "Telegram: доступен" in texts[4]
    assert texts[5] == "Паттерн добавлен."
    assert storage.blacklist_entries() == [("Bad", "manual")]
    assert len(texts) == 7 and texts[6] == "Недостаточно прав."
    assert bot.get_me_calls == 1


def test_tab_callbacks_edit_the_message(tmp_path: Path):
    storage, commands = _commands(tmp_path)
    bot = FakeBot()
    settings = _settings()

    async def scenario():
        await stats_listener._handle_callback(bot, settings, commands, _query("tab:s:v"))
        await stats_listener._handle_callback(bot, settings, commands, _query("pz:t"))
        await stats_listener._handle_callback(bot, settings, commands, _query("hlt:r"))

    asyncio.run(scenario())
    assert bot.edits[0]["text"].startswith("📊 Статистика · 👍 Оценки")
    assert bot.edits[1]["text"].startswith("⏸ Автоматические прогоны на паузе")
    assert commands.run_control.paused is True
    assert bot.edits[2]["text"].startswith("🩺 Здоровье бота")
    assert bot.answers[0] == ("q1", None)
