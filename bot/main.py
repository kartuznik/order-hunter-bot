from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

from bot.config import get_settings
from bot.database import DatabaseFileError, OUTBOX_GIVE_UP_ATTEMPTS, SeenStorage, check_database_file
from bot.heartbeat import Heartbeat
from bot.kwork_api import POLL_MAX_SECONDS, _kwork_tick, run_kwork_loop
from bot.kwork_token import WARN_INTERVAL, maybe_warn_token_expiry
from bot.kwork_filter import (
    GRAY_TITLE_PREFIX,
    LOW_SCORE_PREFIX,
    REASON_BLACKLIST,
    REASON_LOW,
    REASON_NO_PROFILE,
    REASON_RED,
    decide_card,
)
from bot.kwork_html import fetch_kwork_orders
from bot.kwork_imap import fetch_kwork_mail
from bot.models import OrderCard
from bot.notifier import Delivery, Notifier
from bot.owner_commands import OwnerCommands, callback_key
from bot.restart_requests import clear_notice, notice_text, read_notice
from bot.run_control import RunControl
from bot.single_instance import acquire
from bot.stats_listener import run_stats_listener

logger = logging.getLogger("order_hunter")

EXIT_ALREADY_RUNNING = 3
EXIT_BAD_DATABASE = 4
OUTBOX_RETRY_SECONDS = 120
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 5


class _LocalTimeFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):  # noqa: N802 - logging API name
        return datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="milliseconds")


def setup_logging(log_dir: Path) -> None:
    formatter = _LocalTimeFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root.addHandler(console)
    log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        log_dir / "order-hunter.log",
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUPS,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)


async def _collect_orders() -> tuple[list[OrderCard], str]:
    """Mail and the HTML listing. Neither holds the run lock, so a slow mailbox never blocks the Kwork API."""
    settings = get_settings()
    cards, error = await fetch_kwork_mail()
    if settings.ENABLE_KWORK:
        try:
            cards.extend(await fetch_kwork_orders(settings.KWORK_PROJECTS_URL))
        except Exception as failure:
            logger.warning("Kwork HTML listing failed: %s", type(failure).__name__)
            error = error or f"сбой страницы Kwork: {type(failure).__name__}"
    return cards, error


def _outbox_payload(card: OrderCard, decision) -> dict:
    return {
        "card": asdict(card),
        "decision": {"reason": decision.reason, "score": decision.score, "gray": decision.gray},
    }


async def _deliver_queued(
    storage: SeenStorage,
    notifier: Notifier,
    card: OrderCard,
    done_chats: list[int],
    now: datetime,
) -> Delivery:
    result = await notifier.deliver(card, done_chats)
    if result.delivered:
        storage.outbox_complete(
            source=card.source,
            external_id=card.external_id,
            title=card.title,
            link=card.link,
            price=card.price,
        )
        return result
    if result.done_chats != done_chats:
        storage.outbox_chat_done(card.source, card.external_id, result.done_chats)
    wait = result.retry_after if result.retry_after else OUTBOX_RETRY_SECONDS
    attempts = storage.outbox_failed(
        card.source,
        card.external_id,
        error=result.error,
        next_attempt_at=now + timedelta(seconds=wait),
    )
    if result.permanent and attempts >= OUTBOX_GIVE_UP_ATTEMPTS:
        logger.error(
            "Order id=%s dropped after %s rejected sends (%s)", card.external_id, attempts, result.error
        )
        storage.outbox_complete(
            source=card.source,
            external_id=card.external_id,
            title=card.title,
            link=card.link,
            price=card.price,
        )
    else:
        logger.warning(
            "Order id=%s queued, send failed (%s), attempt %s", card.external_id, result.error, attempts
        )
    return result


async def flush_outbox(storage: SeenStorage, notifier: Notifier, now: datetime | None = None) -> dict[str, int]:
    moment = now or datetime.now(tz=UTC)
    sent = 0
    blocked = 0
    for row in storage.outbox_due(moment):
        if storage.is_seen(row["source"], row["external_id"]):
            storage.outbox_complete(
                source=row["source"], external_id=row["external_id"], title="", link="", price=""
            )
            continue
        card = OrderCard(**row["payload"]["card"])
        result = await _deliver_queued(storage, notifier, card, row["done_chats"], moment)
        if result.delivered:
            if not result.dry_run:
                sent += 1
        elif not result.permanent:
            blocked = 1
            break
    return {"sent": sent, "pending": storage.outbox_size(), "blocked": blocked}


async def _accept_cards(
    storage: SeenStorage,
    notifier: Notifier,
    cards: list[OrderCard],
) -> dict[str, int]:
    settings = get_settings()
    now = datetime.now(tz=UTC)
    flushed = await flush_outbox(storage, notifier, now)
    telegram_down = bool(flushed["blocked"])
    seen_total = 0
    passed_filter = 0
    blocked_by_negative = 0
    rejected_by_and_logic = 0
    sent_notifications = flushed["sent"]
    queued = 0
    reasons: dict[str, int] = {}
    blacklist = storage.blacklist_needles()
    extra_red = storage.dynamic_red_words()
    extra_green = storage.dynamic_green_words()

    for card in cards:
        seen_total += 1
        decision = decide_card(
            card,
            blacklist_patterns=blacklist,
            extra_red=extra_red,
            extra_green=extra_green,
        )
        reasons[decision.reason] = reasons.get(decision.reason, 0) + 1
        if not decision.accept:
            if decision.reason in {REASON_RED, REASON_BLACKLIST, REASON_NO_PROFILE}:
                red_word = decision.matched_red if decision.reason == REASON_RED else ""
                storage.remember_rejection(
                    order_id=card.external_id,
                    title=card.title,
                    reason=decision.reason,
                    now=now,
                    matched_red=red_word,
                    red_kind=("title_dynamic" if red_word in extra_red else "builtin") if red_word else "",
                )
            if settings.DEBUG_FILTER_LOGS and decision.matched_red:
                logger.info(
                    'Kwork filter id=%s title=%s reason=%s score=%s matched_red="%s"',
                    card.external_id,
                    card.title.replace("\n", " ")[:60],
                    decision.reason,
                    decision.score,
                    decision.matched_red,
                )
            elif settings.DEBUG_FILTER_LOGS:
                logger.info(
                    "Kwork filter id=%s title=%s reason=%s score=%s",
                    card.external_id,
                    card.title.replace("\n", " ")[:60],
                    decision.reason,
                    decision.score,
                )
            elif decision.matched_red:
                logger.info(
                    'Kwork filter id=%s reason=%s matched_red="%s"',
                    card.external_id,
                    decision.reason,
                    decision.matched_red,
                )
            else:
                logger.info("Kwork filter id=%s reason=%s", card.external_id, decision.reason)
            if decision.reason == "blocked_by_red_list":
                blocked_by_negative += 1
            else:
                rejected_by_and_logic += 1
            continue
        passed_filter += 1
        logger.info(
            'Kwork filter id=%s title=%s accepted score=%s matched_green="%s"',
            card.external_id,
            card.title.replace("\n", " ")[:60],
            decision.score,
            decision.matched_green,
        )
        if storage.is_seen(card.source, card.external_id) or storage.outbox_has(card.source, card.external_id):
            continue
        storage.save_snapshot(
            callback_key=callback_key(card.external_id),
            external_id=card.external_id,
            source=card.source,
            title=card.title,
            description=card.description,
            link=card.link,
            price=card.price,
            user_id=card.user_id,
            username=card.username,
        )
        outgoing = card
        if decision.reason == REASON_LOW:
            outgoing = replace(card, title=f"{LOW_SCORE_PREFIX}{card.title}")
        elif decision.gray:
            outgoing = replace(card, title=f"{GRAY_TITLE_PREFIX}{card.title}")
        # Seen is written only after Telegram accepts the message; until then the card waits in the outbox.
        storage.outbox_add(
            source=outgoing.source,
            external_id=outgoing.external_id,
            payload=_outbox_payload(outgoing, decision),
            now=now,
        )
        if telegram_down:
            queued += 1
            continue
        result = await _deliver_queued(storage, notifier, outgoing, [], now)
        if result.delivered:
            if not result.dry_run:
                sent_notifications += 1
        elif not result.permanent:
            telegram_down = True
            queued += 1

    storage.bump_stats(
        seen=seen_total,
        filtered=passed_filter,
        blocked_negative=blocked_by_negative,
        rejected_and=rejected_by_and_logic,
        notified=sent_notifications,
    )
    if queued:
        logger.warning("Telegram unavailable: %s orders wait in the outbox", storage.outbox_size())
    return {
        "seen_total": seen_total,
        "passed_filter": passed_filter,
        "blocked_by_negative": blocked_by_negative,
        "rejected_by_and_logic": rejected_by_and_logic,
        "sent_notifications": sent_notifications,
        "queued": queued,
        "parked": 0,
        "reasons": reasons,
    }


async def _process_poll(storage: SeenStorage, notifier: Notifier) -> dict[str, int]:
    cards, _error = await _collect_orders()
    return await _accept_cards(storage, notifier, cards)


async def run_token_expiry_loop(
    *,
    storage: SeenStorage,
    notifier: Notifier,
    stop_event: asyncio.Event,
) -> None:
    while not stop_event.is_set():
        settings = get_settings()
        try:
            await maybe_warn_token_expiry(
                storage,
                notifier,
                token=settings.kwork_token,
                updated_raw=settings.KWORK_TOKEN_UPDATED_AT,
                warn_days=settings.KWORK_TOKEN_WARN_DAYS,
                now=datetime.now(tz=UTC),
            )
        except Exception as error:
            logger.error("Kwork token expiry check failed: %s", type(error).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=WARN_INTERVAL.total_seconds())
        except asyncio.TimeoutError:
            continue


async def announce_start(notifier: Notifier, data_dir: Path, stop_event: asyncio.Event) -> bool:
    """Start message; after a watchdog restart it says the bot is running again and why."""
    notice = read_notice(data_dir)
    text = notice_text("order", notice) if notice is not None else None
    if notice is not None:
        logger.info("Started after a watchdog restart: %s", notice.get("reason"))
    sent = await notifier.announce_startup(stop_event, text=text)
    if sent and notice is not None:
        clear_notice(data_dir)
    return sent


async def main(stop_event: asyncio.Event | None = None) -> None:
    settings = get_settings()
    storage = SeenStorage(settings.db_file)
    notifier = Notifier(settings)
    started_at = datetime.now(tz=UTC)
    heartbeat = Heartbeat(
        settings.db_file.parent / "heartbeat.json",
        kwork_interval_seconds=POLL_MAX_SECONDS,
        loop_interval_seconds=settings.POLL_INTERVAL_SECONDS,
    )
    heartbeat.write()

    logger.info(
        "Order hunter started: interval=%ss dry_run=%s enable_kwork_imap=%s enable_kwork=%s kwork_token=%s",
        settings.POLL_INTERVAL_SECONDS,
        settings.dry_run,
        settings.ENABLE_KWORK_IMAP,
        settings.ENABLE_KWORK,
        bool(settings.kwork_token),
    )

    stop_event = stop_event or asyncio.Event()
    run_control = RunControl()

    async def _accept_kwork(cards: list[OrderCard]) -> dict[str, int]:
        return await _accept_cards(storage, notifier, cards)

    async def _run_kwork():
        return await _kwork_tick(storage=storage, notifier=notifier, accept_cards=_accept_kwork)

    data_dir = settings.db_file.parent
    commands = OwnerCommands(storage, run_control, _run_kwork, data_dir=data_dir)
    startup_task = asyncio.create_task(announce_start(notifier, data_dir, stop_event))
    stats_task = asyncio.create_task(
        run_stats_listener(
            settings=settings,
            storage=storage,
            commands=commands,
            stop_event=stop_event,
        )
    )

    async def _run_scheduled_kwork() -> None:
        await commands.run_now()

    def _kwork_polled() -> None:
        heartbeat.paused = run_control.paused
        heartbeat.telegram_ok = notifier.telegram_ok
        heartbeat.kwork_polled()

    kwork_task = asyncio.create_task(
        run_kwork_loop(
            stop_event=stop_event,
            run_once=_run_scheduled_kwork,
            should_pause=lambda: run_control.paused,
            on_poll=_kwork_polled,
        )
    )
    token_task = asyncio.create_task(
        run_token_expiry_loop(storage=storage, notifier=notifier, stop_event=stop_event)
    )
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    try:
        while not stop_event.is_set():
            try:
                commands.refresh_daily(datetime.now(UTC))
            except Exception:
                logger.exception("Daily suggestions refresh failed")
            try:
                if run_control.paused:
                    logger.info("Mail poll skipped: paused")
                else:
                    cards, source_error = await _collect_orders()
                    async with run_control.lock:
                        metrics = await _accept_cards(storage=storage, notifier=notifier, cards=cards)
                        if source_error:
                            storage.save_run(
                                started_at=datetime.now(tz=UTC).isoformat(timespec="seconds"),
                                source="mail",
                                found=0,
                                passed=0,
                                new_sent=int(metrics["sent_notifications"]),
                                parked=0,
                                auth_error=source_error,
                                reasons={},
                            )
                        else:
                            commands.record_mail(metrics)
                    total = storage.read_stats()
                    runtime_minutes = int((datetime.now(tz=UTC) - started_at).total_seconds() // 60)
                    logger.info(
                        "Poll complete: seen_total=%s passed_filter=%s blocked_by_negative=%s "
                        "rejected_by_and_logic=%s sent_notifications=%s queued=%s totals_seen=%s "
                        "totals_passed=%s totals_blocked=%s totals_rejected_and=%s totals_notified=%s "
                        "runtime_minutes=%s",
                        metrics["seen_total"],
                        metrics["passed_filter"],
                        metrics["blocked_by_negative"],
                        metrics["rejected_by_and_logic"],
                        metrics["sent_notifications"],
                        metrics["queued"],
                        total["total_seen"],
                        total["total_filtered"],
                        total["total_blocked_negative"],
                        total["total_rejected_and"],
                        total["total_notified"],
                        runtime_minutes,
                    )
            except Exception as error:
                logger.exception("Poll cycle failed: %s", error)

            heartbeat.paused = run_control.paused
            heartbeat.telegram_ok = notifier.telegram_ok
            heartbeat.write()
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=settings.POLL_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                continue
    finally:
        stop_event.set()
        for task in (startup_task, stats_task, kwork_task, token_task):
            task.cancel()
        for task in (startup_task, stats_task, kwork_task, token_task):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await notifier.close()


def run() -> int:
    settings = get_settings()
    data_dir = settings.db_file.parent
    setup_logging(data_dir / "logs")
    lock = acquire(data_dir / "bot.lock")
    if lock is None:
        logger.error("Order hunter is already running for %s (bot.lock is held). This copy exits.", data_dir.name)
        return EXIT_ALREADY_RUNNING
    try:
        try:
            check_database_file(settings.db_file, deep=True)
        except DatabaseFileError as error:
            logger.error("%s", error)
            return EXIT_BAD_DATABASE
        asyncio.run(main())
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(run())
