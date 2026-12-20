from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime

from aiogram import Bot
from aiogram.types import CallbackQuery

from bot.config import Settings
from bot.database import SeenStorage
from bot.filter_audit import filter_audit
from bot.kwork_api import NOTICE_AUTH
from bot.kwork_token import render_token_status
from bot.owner_commands import OwnerCommands, command_name, restart_keyboard
from bot.restart_requests import MENU_TEXT as RESTART_MENU_TEXT
from bot.restart_requests import RESTART_PREFIX, STATUS_CODE

STATUS_CALLBACK = f"{RESTART_PREFIX}{STATUS_CODE}"
from bot.selection_marks import handle_mark

logger = logging.getLogger("order_hunter.stats_listener")

POLL_BACKOFF_FIRST = 5
POLL_BACKOFF_MAX = 300


def _render_stats_text(stats: dict[str, int]) -> str:
    return (
        "📊 Order Hunter stats\n"
        f"seen_total: {stats['total_seen']}\n"
        f"passed_filter: {stats['total_filtered']}\n"
        f"blocked_by_negative: {stats['total_blocked_negative']}\n"
        f"rejected_by_and_logic: {stats['total_rejected_and']}\n"
        f"sent_notifications: {stats['total_notified']}"
    )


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
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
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
        await bot.session.close()


async def _handle_update(bot: Bot, settings: Settings, storage: SeenStorage, commands: OwnerCommands, upd) -> None:
    if upd.callback_query is not None:
        await _handle_callback(bot, settings, commands, upd.callback_query)
        return
    message = upd.message
    if message is None or not message.text:
        return
    parts = message.text.split(maxsplit=1)
    if not parts:
        return
    token = parts[0].split("@", 1)[0].lower()
    name = token if token == "/filter_audit" else command_name(message.text)
    if name is None:
        return
    chat_id = message.chat.id
    if chat_id not in settings.notify_chat_ids:
        with contextlib.suppress(Exception):
            await bot.send_message(chat_id=chat_id, text="Недостаточно прав.")
        return
    if name == "/restart":
        await bot.send_message(chat_id=chat_id, text=RESTART_MENU_TEXT, reply_markup=restart_keyboard())
        return
    if name == "/suggestions":
        markups = commands.suggestion_markups()
        if not markups:
            await bot.send_message(chat_id=chat_id, text="Предложений нет.")
        for suggestion_text, markup in markups:
            await bot.send_message(chat_id=chat_id, text=suggestion_text, reply_markup=markup)
        return
    text = await _command_text(name, message.text, settings, storage, commands)
    if text:
        await bot.send_message(chat_id=chat_id, text=text)


async def _command_text(
    name: str,
    text: str,
    settings: Settings,
    storage: SeenStorage,
    commands: OwnerCommands,
) -> str:
    if name == "/stats":
        return _render_stats_text(storage.read_stats())
    if name == "/kwork_token_status":
        return render_token_status(
            token=settings.kwork_token,
            updated_raw=settings.KWORK_TOKEN_UPDATED_AT,
            now=datetime.now(tz=UTC),
            warn_days=settings.KWORK_TOKEN_WARN_DAYS,
            auth_failed=storage.get_notice(NOTICE_AUTH) == "sent",
        )
    if name == "/run_now":
        return await commands.run_now()
    if name == "/run_stats":
        return commands.run_stats()
    if name == "/pause":
        return commands.pause()
    if name == "/resume":
        return commands.resume()
    if name == "/feedback_stats":
        return commands.feedback_stats()
    if name == "/filter_audit":
        parts = text.split(maxsplit=1)
        return await asyncio.to_thread(filter_audit, storage, parts[1].strip() if len(parts) > 1 else "")
    if name == "/blacklist":
        return commands.blacklist(text)
    if name == "/parked":
        return commands.parked()
    if name == "/parked_clear":
        return commands.parked_clear()
    if name == "/rejected_stats":
        return commands.rejected_stats()
    return ""


async def _handle_callback(bot: Bot, settings: Settings, commands: OwnerCommands, query: CallbackQuery) -> None:
    message = query.message
    chat_id = message.chat.id if message is not None else None
    if chat_id not in settings.notify_chat_ids:
        with contextlib.suppress(Exception):
            await bot.answer_callback_query(query.id, text="Недостаточно прав.")
        return
    if (query.data or "") == STATUS_CALLBACK:
        with contextlib.suppress(Exception):
            await bot.answer_callback_query(query.id)
        with contextlib.suppress(Exception):
            await bot.send_message(chat_id=chat_id, text=commands.status())
        return
    selection = handle_mark(query.data or "")
    answer, markup = selection if selection is not None else commands.handle_callback(query.data or "")
    with contextlib.suppress(Exception):
        await bot.answer_callback_query(query.id, text=answer[:180])
    if markup is not None and message is not None:
        with contextlib.suppress(Exception):
            await bot.edit_message_reply_markup(
                chat_id=chat_id,
                message_id=message.message_id,
                reply_markup=markup,
            )
