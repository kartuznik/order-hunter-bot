"""Texts and buttons for /stats, /filters, /pause and /health. No Telegram calls here.

Tabs: /stats has Прогоны, Оценки (with «Релевантно, но…»), Отказы, Аудит. /filters has Предложения,
Блэклист, Парковка. The active tab is named in the heading, not on its button. Long text is trimmed
to TAB_TEXT_LIMIT; the «📄 Полностью» button sends the rest as separate messages.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.database import SeenStorage
from bot.filter_audit import filter_audit
from bot.keyboard_layout import head_and_rest, split_text
from bot.kwork_api import NOTICE_AUTH
from bot.kwork_token import render_token_status
from bot.owner_commands import OwnerCommands, format_feedback_stats, format_parked, format_source_run
from bot.restart_requests import supervisor_line
from bot.suggestions import apply_suggestion, decline_suggestion, refresh_suggestions, suggestion_lines

STATS_TABS = ("r", "v", "j", "a")
FILTERS_TABS = ("s", "b", "p")
MAX_SUGGESTION_BUTTONS = 6
MAX_BLACKLIST_BUTTONS = 8
TITLES = {"s": "📊 Статистика", "f": "🧰 Фильтры"}
TAB_NAMES = {
    "r": "🏃 Прогоны",
    "v": "👍 Оценки",
    "j": "🚫 Отказы",
    "a": "🔎 Аудит",
    "s": "💡 Предложения",
    "b": "⛔ Блэклист",
    "p": "🅿️ Парковка",
}
# Tab navigation: one tuple per button row, at most two tabs per row.
STATS_NAV: tuple[tuple[str, ...], ...] = (("r", "v"), ("j", "a"))
FILTERS_NAV: tuple[tuple[str, ...], ...] = (("s", "b"), ("p",))

Button = tuple[str, str]
Target = tuple[str, str, bool]


@dataclass(frozen=True)
class Page:
    text: str
    markup: InlineKeyboardMarkup
    rest: list[str]


def valid_tab(scope: str, tab: str) -> bool:
    return (scope == "s" and tab in STATS_TABS) or (scope == "f" and tab in FILTERS_TABS)


def digest(value: str) -> str:
    """Short stable id of a blacklist pattern for callback_data (limit 64 bytes)."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _markup(rows: list[list[Button]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[_button(text, data) for text, data in row] for row in rows])


def _nav_rows(scope: str, layout: tuple[tuple[str, ...], ...]) -> list[list[Button]]:
    return [[(TAB_NAMES[tab], f"tab:{scope}:{tab}") for tab in row] for row in layout]


def _stats_body(tab: str, storage: SeenStorage, commands: OwnerCommands, now: datetime) -> str:
    if tab == "r":
        stats = storage.read_stats()
        counters = (
            "Счётчики с начала работы:\n"
            f"просмотрено заказов: {stats['total_seen']}\n"
            f"прошло фильтр: {stats['total_filtered']}\n"
            f"отсеяно минус-словами: {stats['total_blocked_negative']}\n"
            f"отсеяно логикой «И»: {stats['total_rejected_and']}\n"
            f"отправлено уведомлений: {stats['total_notified']}"
        )
        return f"{counters}\n\n{commands.run_stats()}"
    if tab == "v":
        return format_feedback_stats(storage, now=now)
    if tab == "j":
        return commands.rejected_stats(now=now)
    return filter_audit(storage, now=now)


def _filters_body(tab: str, storage: SeenStorage, now: datetime, confirm: bool) -> tuple[str, list[list[Button]]]:
    if tab == "s":
        refresh_suggestions(storage, now=now)
        lines = suggestion_lines(storage)
        if not lines:
            return "Предложений нет.", []
        body = "\n\n".join(text for _suggestion_id, text in lines)
        actions = [
            [("✅ Применить", f"tab:ok:{suggestion_id}"), ("❌ Отклонить", f"tab:no:{suggestion_id}")]
            for suggestion_id, _text in lines[:MAX_SUGGESTION_BUTTONS]
        ]
        return body, actions
    if tab == "b":
        entries = storage.blacklist_entries()
        if not entries:
            return "Блэклист пуст. Добавить: /filters blacklist add текст.", []
        body = (
            f"Блэклист ({len(entries)}). Добавить: /filters blacklist add текст. "
            "Убрать: кнопка под списком.\n" + "\n".join(storage.blacklist_patterns())
        )
        actions = [
            [(f"🗑 {pattern[:20]}", f"tab:bd:{digest(pattern)}")] for pattern, _source in entries[:MAX_BLACKLIST_BUTTONS]
        ]
        return body, actions
    body = format_parked(storage, now=now)
    if not storage.parked_list(now):
        return body, []
    if confirm:
        return body, [[("✅ Да, очистить", "tab:py"), ("↩️ Отмена", "tab:pn")]]
    return body, [[("🗑 Очистить парковку", "tab:pc")]]


def page(
    scope: str,
    tab: str,
    *,
    storage: SeenStorage,
    commands: OwnerCommands,
    now: datetime,
    confirm: bool = False,
) -> Page:
    if scope == "s":
        body = _stats_body(tab, storage, commands, now)
        actions: list[list[Button]] = []
        nav = _nav_rows("s", STATS_NAV)
    else:
        body, actions = _filters_body(tab, storage, now, confirm)
        nav = _nav_rows("f", FILTERS_NAV)
    heading = f"{TITLES[scope]} · {TAB_NAMES[tab]}"
    head, rest = head_and_rest(f"{heading}\n{body}")
    refresh: list[Button] = [("🔄 Обновить", f"tab:{scope}:{tab}")]
    if rest:
        refresh.append(("📄 Полностью", f"tab:full:{scope}:{tab}"))
    rows = [*actions, *nav, refresh]
    return Page(text=head, markup=_markup(rows), rest=split_text(rest) if rest else [])


def apply_action(data: str, *, storage: SeenStorage, commands: OwnerCommands, now: datetime) -> tuple[str, Target | None]:
    """Run the button action and return (toast, tab to show again). Navigation has no side effects."""
    parts = data.split(":")
    if len(parts) == 3 and valid_tab(parts[1], parts[2]):
        return "", (parts[1], parts[2], False)
    if len(parts) == 3 and parts[1] in {"ok", "no"} and parts[2].isdigit():
        suggestion_id = int(parts[2])
        if parts[1] == "ok":
            toast = apply_suggestion(storage, suggestion_id, now=now)
        else:
            toast = decline_suggestion(storage, suggestion_id, now=now)
        return toast, ("f", "s", False)
    if len(parts) == 3 and parts[1] == "bd":
        pattern = next((item for item, _source in storage.blacklist_entries() if digest(item) == parts[2]), None)
        if pattern is None:
            return "Паттерн уже удалён.", ("f", "b", False)
        removed = storage.blacklist_remove(pattern)
        return ("Паттерн удалён." if removed else "Паттерн не найден."), ("f", "b", False)
    if data == "tab:pc":
        return "", ("f", "p", True)
    if data == "tab:pn":
        return "", ("f", "p", False)
    if data == "tab:py":
        return commands.parked_clear(), ("f", "p", False)
    return "Кнопка устарела.", None


def pause_page(paused: bool) -> tuple[str, InlineKeyboardMarkup]:
    if paused:
        text = "⏸ Автоматические прогоны на паузе.\n/search по-прежнему запускает Kwork."
        label = "▶️ Возобновить"
    else:
        text = "▶️ Автоматические прогоны идут по расписанию.\nПауза останавливает таймер и почтовый опрос."
        label = "⏸ Пауза"
    return text, _markup([[(label, "pz:t")]])


def health_markup() -> InlineKeyboardMarkup:
    return _markup([[("🔄 Обновить", "hlt:r")]])


def health_text(*, storage: SeenStorage, settings, commands: OwnerCommands, now: datetime, telegram: str) -> str:
    try:
        database = storage.quick_check()
    except Exception as error:
        database = f"ошибка проверки: {type(error).__name__}"
    kwork = next((row for row in storage.runs() if row.get("source") == "kwork"), None)
    last = f"Последний прогон Kwork:\n{format_source_run(kwork)}" if kwork else "Прогонов Kwork ещё не было."
    token = render_token_status(
        token=settings.kwork_token,
        updated_raw=settings.KWORK_TOKEN_UPDATED_AT,
        now=now,
        warn_days=settings.KWORK_TOKEN_WARN_DAYS,
        auth_failed=storage.get_notice(NOTICE_AUTH) == "sent",
    )
    if commands.data_dir is None:
        supervisor = "⚠️ Супервизор — нет данных: не задана папка данных."
    else:
        supervisor = supervisor_line(commands.data_dir, "order")
    automatic = "на паузе" if commands.run_control.paused else "идут по расписанию"
    return "\n\n".join(
        [
            "🩺 Здоровье бота",
            f"Telegram: {telegram}",
            f"База данных: {database}",
            f"Автопрогоны: {automatic}",
            token.strip(),
            last,
            supervisor,
        ]
    )
