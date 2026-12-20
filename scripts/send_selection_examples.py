"""Send selection examples with mark buttons and record the presses.

Sends only the messages from the examples file: no Kwork polling, no startup message.
Run from the repository root:
    python scripts/send_selection_examples.py <examples.json> [--listen-minutes N]
Examples file: {"intro": "...", "examples": [{"id": "O1", "text": "..."}]}
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter

from bot.config import get_settings
from bot.selection_marks import handle_mark, mark_keyboard, marks_path, parse_mark

logger = logging.getLogger("order_hunter.selection_examples")

SEND_PAUSE_SECONDS = 1.0
MAX_RETRY_AFTER = 30
MAX_POLL_ERRORS = 10


async def send_examples(bot: Bot, chat_ids: list[int], data: dict) -> int:
    messages = [(data.get("intro") or "", None)] if data.get("intro") else []
    messages += [(item["text"], mark_keyboard(item["id"])) for item in data["examples"]]
    sent = 0
    for text, markup in messages:
        for chat_id in chat_ids:
            try:
                await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup, disable_web_page_preview=True)
            except TelegramRetryAfter as error:
                if error.retry_after > MAX_RETRY_AFTER:
                    raise
                await asyncio.sleep(error.retry_after)
                await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup, disable_web_page_preview=True)
        if markup is not None:
            sent += 1
        await asyncio.sleep(SEND_PAUSE_SECONDS)
    return sent


async def listen(bot: Bot, chat_ids: list[int], wanted: set[str], minutes: float) -> set[str]:
    marked: set[str] = set()
    deadline = time.monotonic() + minutes * 60
    offset: int | None = None
    errors = 0
    while marked < wanted and time.monotonic() < deadline:
        try:
            updates = await bot.get_updates(offset=offset, timeout=25, allowed_updates=["callback_query"])
            errors = 0
        except Exception as error:
            errors += 1
            logger.warning("getUpdates failed (%s/%s): %s", errors, MAX_POLL_ERRORS, type(error).__name__)
            if errors >= MAX_POLL_ERRORS:
                break
            await asyncio.sleep(5)
            continue
        for update in updates:
            offset = update.update_id + 1
            query = update.callback_query
            if query is None or parse_mark(query.data or "") is None:
                continue
            message = query.message
            chat_id = message.chat.id if message is not None else None
            if chat_id not in chat_ids:
                await _answer(bot, query.id, "Недостаточно прав.")
                continue
            answer, markup = handle_mark(query.data or "")
            example_id = parse_mark(query.data or "")[0]
            marked.add(example_id)
            logger.info("Mark recorded: %s", answer)
            await _answer(bot, query.id, answer)
            try:
                await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message.message_id, reply_markup=markup)
            except Exception as error:
                logger.info("Keyboard not updated: %s", type(error).__name__)
    if offset is not None:
        try:
            await bot.get_updates(offset=offset, timeout=0, allowed_updates=["callback_query"])
        except Exception:
            pass
    return marked


async def _answer(bot: Bot, query_id: str, text: str) -> None:
    try:
        await bot.answer_callback_query(query_id, text=text[:180])
    except Exception as error:
        logger.info("Callback answer failed: %s", type(error).__name__)


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("examples")
    parser.add_argument("--listen-minutes", type=float, default=180)
    args = parser.parse_args()

    settings = get_settings()
    if settings.dry_run or not settings.notify_chat_ids:
        logger.error("Telegram token or chat is not configured, nothing sent")
        return 2
    data = json.loads(Path(args.examples).read_text(encoding="utf-8"))
    wanted = {item["id"] for item in data["examples"]}
    bot = Bot(token=settings.TELEGRAM_BOT_TOKEN)
    try:
        try:
            await asyncio.wait_for(bot.get_me(), timeout=15)
            pending = await asyncio.wait_for(bot.get_updates(timeout=0), timeout=15)
        except Exception as error:
            logger.error("Telegram is unreachable, nothing sent: %s", type(error).__name__)
            return 2
        logger.info("Pending updates before sending: %s", len(pending))
        try:
            sent = await send_examples(bot, settings.notify_chat_ids, data)
        except Exception as error:
            logger.error("Sending stopped, no retries: %s", type(error).__name__)
            return 3
        logger.info("Examples sent: %s of %s; marks file: %s", sent, len(wanted), marks_path().name)
        marked = await listen(bot, settings.notify_chat_ids, wanted, args.listen_minutes)
        logger.info("Listening finished: marked %s of %s", len(marked), len(wanted))
        return 0
    finally:
        await bot.session.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
