from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime

from aiogram import Bot
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
    CallbackQuery,
    InlineKeyboardMarkup,
)

from bot import panels
from bot.config import Settings
from bot.database import SeenStorage
from bot.owner_commands import OwnerCommands, command_name, restart_keyboard
from bot.restart_requests import MENU_TEXT as RESTART_MENU_TEXT
from bot.restart_requests import RESTART_PREFIX, STATUS_CODE
from bot.selection_marks import handle_mark

logger = logging.getLogger("order_hunter.stats_listener")

STATUS_CALLBACK = f"{RESTART_PREFIX}{STATUS_CODE}"
POLL_BACKOFF_FIRST = 5
POLL_BACKOFF_MAX = 300

COMMAND_MENU = (
    ("search", "Запустить поиск Kwork сейчас"),
    ("pause", "Пауза и продолжение автопрогонов"),
    ("stats", "Прогоны, оценки, отказы, аудит"),
    ("filters", "Предложения, блэклист, парковка"),
    ("health", "Состояние бота, Kwork-токен, база"),
    ("restart", "Перезапуск и статус бота"),
    ("help", "Список команд"),
)
BOT_COMMANDS = [BotCommand(command=name, description=text) for name, text in COMMAND_MENU]
HELP_TEXT = "\n".join(
    [
        "Команды Order Hunter:",
        "/search — запустить поиск Kwork сейчас",
        "/pause — пауза и продолжение автопрогонов (кнопка)",
        "/stats — прогоны, оценки, отказы, аудит (вкладки)",
        "/filters — предложения, блэклист, парковка (вкладки)",
        "/filters blacklist add текст — добавить в блэклист",
        "/filters blacklist remove текст — убрать из блэклиста",
        "/health — состояние бота, Kwork-токен, база, Telegram, супервизор",
        "/restart — перезапуск и статус бота",
        "/help — этот список",
    ]
)


async def _sleep_or_stop(stop_event: asyncio.Event, delay: float) -> None:
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(stop_event.wait(), timeout=delay)


async def register_commands(bot: Bot, stop_event: asyncio.Event) -> None:
    """Publish the command menu for both scopes; retries until Telegram accepts it."""
    delay = POLL_BACKOFF_FIRST
    while not stop_event.is_set():
        try:
            await bot.set_my_commands(BOT_COMMANDS, scope=BotCommandScopeDefault())
            await bot.set_my_commands(BOT_COMMANDS, scope=BotCommandScopeAllPrivateChats())
        except Exception as error:
            logger.warning("Setting Telegram commands failed: %s; retry in %ss", type(error).__name__, delay)
            await _sleep_or_stop(stop_event, delay)
            delay = min(POLL_BACKOFF_MAX, delay * 2)
            continue
        logger.info("Telegram command menu set: %s commands in both scopes", len(BOT_COMMANDS))
        return


async def _telegram_state(bot: Bot) -> str:
    try:
        await bot.get_me()
    except Exception as error:
        return f"недоступен ({type(error).__name__})"
    return "доступен"


async def run_stats_listener(
    *,
    settings: Settings,
    storage: SeenStorage,
    commands: OwnerCommands,
    stop_event: asyncio.Event,
) -> None:
    if settings.dry_run:
        logger.info("Stats listener disabled in dry-run mode")
        return

    bot = Bot(token=settings.TELEGRAM_BOT_TOKEN)
    registration = asyncio.create_task(register_commands(bot, stop_event))
    offset: int | None = None
    delay = POLL_BACKOFF_FIRST
    connected = False
    try:
        while not stop_event.is_set():
            try:
                updates = await bot.get_updates(
                    offset=offset,
                    timeout=25,
                    allowed_updates=["message", "callback_query"],
                )
            except Exception as error:
                logger.warning("Stats listener polling error: %s; retry in %ss", type(error).__name__, delay)
                connected = False
                await _sleep_or_stop(stop_event, delay)
                delay = min(POLL_BACKOFF_MAX, delay * 2)
                continue
            delay = POLL_BACKOFF_FIRST
            if not connected:
                logger.info("Telegram polling connected: owner commands and buttons are accepted")
                connected = True

            for upd in updates:
                offset = upd.update_id + 1
                try:
                    await _handle_update(bot, settings, storage, commands, upd)
                except Exception as error:
                    logger.warning("Owner update %s failed: %s", upd.update_id, type(error).__name__)
    finally:
        registration.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await registration
        await bot.session.close()


async def _handle_update(bot: Bot, settings: Settings, storage: SeenStorage, commands: OwnerCommands, upd) -> None:
    if upd.callback_query is not None:
        await _handle_callback(bot, settings, commands, upd.callback_query)
        return
    message = upd.message
    if message is None or not message.text:
        return
    name = command_name(message.text)
    if name is None:
        return
    chat_id = message.chat.id
    if chat_id not in settings.notify_chat_ids:
        with contextlib.suppress(Exception):
            await bot.send_message(chat_id=chat_id, text="Недостаточно прав.")
        return
    now = datetime.now(tz=UTC)
    if name == "/restart":
        await bot.send_message(chat_id=chat_id, text=RESTART_MENU_TEXT, reply_markup=restart_keyboard())
        return
    if name == "/help":
        await bot.send_message(chat_id=chat_id, text=HELP_TEXT)
        return
    if name == "/search":
        await bot.send_message(chat_id=chat_id, text=await commands.run_now())
        return
    if name == "/pause":
        text, markup = panels.pause_page(commands.run_control.paused)
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
        return
    if name == "/stats":
        view = panels.page("s", "r", storage=storage, commands=commands, now=now)
        await bot.send_message(chat_id=chat_id, text=view.text, reply_markup=view.markup)
        return
    if name == "/filters":
        parts = message.text.split(maxsplit=1)
        argument = parts[1].strip() if len(parts) > 1 else ""
        if argument:
            if argument.lower().startswith("blacklist"):
                reply = commands.blacklist(argument[len("blacklist") :], now=now)
            else:
                reply = "Вкладки открываются кнопками под /filters. Блэклист: /filters blacklist add|remove текст."
            await bot.send_message(chat_id=chat_id, text=reply)
            return
        view = panels.page("f", "s", storage=storage, commands=commands, now=now)
        await bot.send_message(chat_id=chat_id, text=view.text, reply_markup=view.markup)
        return
    if name == "/health":
        text = panels.health_text(
            storage=storage,
            settings=settings,
            commands=commands,
            now=now,
            telegram=await _telegram_state(bot),
        )
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=panels.health_markup())


async def _handle_callback(bot: Bot, settings: Settings, commands: OwnerCommands, query: CallbackQuery) -> None:
    message = query.message
    chat_id = message.chat.id if message is not None else None
    if chat_id not in settings.notify_chat_ids:
        with contextlib.suppress(Exception):
            await bot.answer_callback_query(query.id, text="Недостаточно прав.")
        return
    data = query.data or ""
    if data == STATUS_CALLBACK:
        with contextlib.suppress(Exception):
            await bot.answer_callback_query(query.id)
        with contextlib.suppress(Exception):
            await bot.send_message(chat_id=chat_id, text=commands.status())
        return
    if data.startswith("tab:"):
        await _tab_callback(bot, commands, query, chat_id)
        return
    if data.startswith("pz:"):
        await _pause_callback(bot, commands, query, chat_id)
        return
    if data == "hlt:r":
        await _health_callback(bot, settings, commands, query, chat_id)
        return
    selection = handle_mark(data)
    answer, markup = selection if selection is not None else commands.handle_callback(data)
    with contextlib.suppress(Exception):
        await bot.answer_callback_query(query.id, text=answer[:180])
    if markup is not None and message is not None:
        with contextlib.suppress(Exception):
            await bot.edit_message_reply_markup(
                chat_id=chat_id,
                message_id=message.message_id,
                reply_markup=markup,
            )


async def _tab_callback(bot: Bot, commands: OwnerCommands, query: CallbackQuery, chat_id: int) -> None:
    message = query.message
    if message is None:
        return
    data = query.data or ""
    now = datetime.now(tz=UTC)
    storage = commands.storage
    if data.startswith("tab:full:"):
        parts = data.split(":")
        if len(parts) != 4 or not panels.valid_tab(parts[2], parts[3]):
            with contextlib.suppress(Exception):
                await bot.answer_callback_query(query.id, text="Кнопка устарела.")
            return
        view = panels.page(parts[2], parts[3], storage=storage, commands=commands, now=now)
        with contextlib.suppress(Exception):
            await bot.answer_callback_query(query.id, text="Отправляю продолжение.")
        for chunk in view.rest:
            await bot.send_message(chat_id=chat_id, text=chunk)
        return
    toast, target = panels.apply_action(data, storage=storage, commands=commands, now=now)
    with contextlib.suppress(Exception):
        await bot.answer_callback_query(query.id, text=toast[:180] or None)
    if target is None:
        return
    scope, tab, confirm = target
    view = panels.page(scope, tab, storage=storage, commands=commands, now=now, confirm=confirm)
    with contextlib.suppress(Exception):
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message.message_id,
            text=view.text,
            reply_markup=view.markup,
        )


async def _pause_callback(bot: Bot, commands: OwnerCommands, query: CallbackQuery, chat_id: int) -> None:
    message = query.message
    if message is None:
        return
    toast = commands.resume() if commands.run_control.paused else commands.pause()
    text, markup = panels.pause_page(commands.run_control.paused)
    with contextlib.suppress(Exception):
        await bot.answer_callback_query(query.id, text=toast[:180])
    with contextlib.suppress(Exception):
        await bot.edit_message_text(chat_id=chat_id, message_id=message.message_id, text=text, reply_markup=markup)


async def _health_callback(
    bot: Bot,
    settings: Settings,
    commands: OwnerCommands,
    query: CallbackQuery,
    chat_id: int,
) -> None:
    message = query.message
    if message is None:
        return
    text = panels.health_text(
        storage=commands.storage,
        settings=settings,
        commands=commands,
        now=datetime.now(tz=UTC),
        telegram=await _telegram_state(bot),
    )
    markup: InlineKeyboardMarkup = panels.health_markup()
    with contextlib.suppress(Exception):
        await bot.answer_callback_query(query.id)
    with contextlib.suppress(Exception):
        await bot.edit_message_text(chat_id=chat_id, message_id=message.message_id, text=text, reply_markup=markup)
