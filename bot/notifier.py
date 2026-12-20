from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from bot.config import Settings
from bot.kwork_filter import deadline_days
from bot.models import OrderCard
from bot.owner_commands import order_keyboard

logger = logging.getLogger("order_hunter.notifier")

RETRY_AFTER_WAIT_LIMIT = 60
STARTUP_BACKOFF_FIRST = 5
STARTUP_BACKOFF_MAX = 300


@dataclass(slots=True)
class Delivery:
    delivered: bool
    done_chats: list[int] = field(default_factory=list)
    retry_after: float | None = None
    permanent: bool = False
    error: str = ""
    dry_run: bool = False


class Notifier:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._bot = None if settings.dry_run else Bot(token=settings.TELEGRAM_BOT_TOKEN)
        self.telegram_ok = True

    @property
    def dry_run(self) -> bool:
        return self._bot is None

    async def close(self) -> None:
        if self._bot is not None:
            await self._bot.session.close()

    async def send_startup_test(self, text: str | None = None) -> None:
        text = text or "🧪 Order Hunter стартовал. Тестовое уведомление."
        if self._settings.dry_run or not self._settings.notify_chat_ids:
            logger.info("[DRY-RUN] %s", text)
            return
        for chat_id in self._settings.notify_chat_ids:
            await self._bot.send_message(chat_id=chat_id, text=text)

    async def announce_startup(self, stop_event: asyncio.Event, text: str | None = None) -> bool:
        """Retries the start message with a growing pause; the bot keeps working meanwhile."""
        delay = STARTUP_BACKOFF_FIRST
        while not stop_event.is_set():
            try:
                await self.send_startup_test(text)
                self.telegram_ok = True
                return True
            except Exception as error:
                self.telegram_ok = False
                logger.warning("Startup message failed (%s), retry in %ss", type(error).__name__, delay)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            delay = min(STARTUP_BACKOFF_MAX, delay * 2)
        return False

    async def deliver(self, card: OrderCard, done_chats: list[int] | None = None) -> Delivery:
        """Sends to every chat not yet done; stops at the first failure so the caller can queue the rest."""
        done = list(done_chats or [])
        text = render_order(card)
        if self._settings.dry_run or not self._settings.notify_chat_ids:
            logger.info("[DRY-RUN] %s", text)
            return Delivery(delivered=True, done_chats=done, dry_run=True)
        keyboard = order_keyboard(card)
        for chat_id in self._settings.notify_chat_ids:
            if chat_id in done:
                continue
            waited = False
            while True:
                try:
                    await self._bot.send_message(chat_id=chat_id, text=text, reply_markup=keyboard)
                    break
                except TelegramRetryAfter as error:
                    if not waited and error.retry_after <= RETRY_AFTER_WAIT_LIMIT:
                        waited = True
                        logger.warning("Telegram 429, waiting retry_after=%ss", error.retry_after)
                        await asyncio.sleep(error.retry_after)
                        continue
                    self.telegram_ok = True
                    return Delivery(False, done, retry_after=float(error.retry_after), error="TelegramRetryAfter")
                except (TelegramBadRequest, TelegramForbiddenError) as error:
                    self.telegram_ok = True
                    return Delivery(False, done, permanent=True, error=type(error).__name__)
                except Exception as error:
                    self.telegram_ok = False
                    return Delivery(False, done, error=type(error).__name__)
            done.append(chat_id)
        self.telegram_ok = True
        return Delivery(True, done)

    async def send_order(self, card: OrderCard) -> bool:
        text = render_order(card)
        if self._settings.dry_run or not self._settings.notify_chat_ids:
            logger.info("[DRY-RUN] %s", text)
            return False

        keyboard = order_keyboard(card)
        for chat_id in self._settings.notify_chat_ids:
            await self._bot.send_message(chat_id=chat_id, text=text, reply_markup=keyboard)
        return True

    async def send_owner_alert(self, text: str) -> None:
        if self._settings.dry_run or not self._settings.notify_chat_ids:
            logger.info("[DRY-RUN] %s", text)
            return
        for chat_id in self._settings.notify_chat_ids:
            await self._bot.send_message(chat_id=chat_id, text=text)


def render_order(card: OrderCard, *, now: datetime | None = None) -> str:
    lines = [
        f"🎯 Новый заказ ({card.source.upper()})",
        f"Название: {card.title}",
        f"Цена: {card.price}",
    ]
    days = deadline_days(card.title, card.description)
    if days is not None:
        lines.append(f"Срок: {days} дн.")
    if isinstance(card.offers, int) and not isinstance(card.offers, bool):
        lines.append(f"Откликов: {card.offers}")
    age = _age_hours(card.date_confirm, now or datetime.now(tz=UTC))
    if age is not None:
        lines.append(f"Возраст: {age} ч")
    lines.append(f"Ссылка: {card.link}")
    return "\n".join(lines)


def _age_hours(date_confirm: int | None, now: datetime) -> int | None:
    if not isinstance(date_confirm, int) or isinstance(date_confirm, bool) or date_confirm <= 0:
        return None
    confirmed = datetime.fromtimestamp(date_confirm, tz=UTC)
    return max(0, int((now - confirmed).total_seconds() // 3600))
