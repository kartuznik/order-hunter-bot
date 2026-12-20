"""Kwork mobile project list. The token is supplied by hand. This module never calls signIn."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp

from bot.config import get_settings
from bot.database import SeenStorage
from bot.models import OrderCard
from bot.notifier import Notifier

logger = logging.getLogger("order_hunter.kwork_api")

API_PROJECTS = "https://api.kwork.ru/projects"
USER_AGENT = "kwork-parser/0.1"
MAX_BYTES = 2 * 1024 * 1024
POLL_MIN_SECONDS = 300
POLL_MAX_SECONDS = 900
MISSING_TOKEN_HINT = (
    "Нет Kwork-токена. Обнови его командой signIn с домашней машины, это займёт две минуты."
)
TOKEN_STALE = (
    "Kwork-токен протух, обнови вручную с домашней машины (curl signIn) "
    "и положи новый KWORK_TOKEN в .env"
)
SHAPE_PROBLEM = "Kwork /projects вернул неожиданную форму ответа."
NOTICE_MISSING = "missing_token"
NOTICE_AUTH = "projects_auth"
NOTICE_SHAPE = "projects_shape"
NOTICE_LAST_MAX_ID = "kwork_last_max_id"
AUTH_ERROR_CODES = {118, 401, 403}
AUTH_HINTS = ("token", "auth", "токен", "авториз")
TRANSIENT_KINDS = {"transport", "rate_limit", "server", "html", "api_error"}
BACKOFF_BASE_SECONDS = 120
BACKOFF_MAX_SECONDS = 900
PAGE_PAUSE_SECONDS = 2.0


@dataclass(slots=True)
class KworkTickResult:
    found: int = 0
    auth_error: str = ""
    metrics: dict[str, Any] | None = None


class KworkRejected(Exception):
    def __init__(self, kind: str, *, status: int = 0, retry_after: float | None = None) -> None:
        self.kind = kind
        self.status = status
        self.retry_after = retry_after
        super().__init__(kind)

    @property
    def transient(self) -> bool:
        return self.kind in TRANSIENT_KINDS


class TransientBackoff:
    """Pause after 429/5xx/network failures: Retry-After when given, else 2, 4, 8 … up to 15 minutes."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self.failures = 0
        self._until = 0.0

    def failed(self, retry_after: float | None = None) -> int:
        self.failures += 1
        delay = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (self.failures - 1))
        if retry_after is not None and retry_after > 0:
            delay = min(BACKOFF_MAX_SECONDS, max(delay, int(retry_after)))
        self._until = self._clock() + delay
        return int(delay)

    def reset(self) -> None:
        self.failures = 0
        self._until = 0.0

    def remaining(self) -> int:
        if self.failures == 0:
            return 0
        return max(0, int(self._until - self._clock()))


BACKOFF = TransientBackoff()


def parse_retry_after(raw: str | None, *, now: datetime | None = None) -> float | None:
    if not raw:
        return None
    value = raw.strip()
    if value.isdigit():
        return float(value)
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - (now or datetime.now(tz=UTC))).total_seconds())


def _has_auth_hint(payload: dict[str, Any]) -> bool:
    if payload.get("error_code") in AUTH_ERROR_CODES:
        return True
    text = " ".join(str(payload.get(key) or "") for key in ("error", "message", "error_msg")).lower()
    return any(hint in text for hint in AUTH_HINTS)


def classify_response(status: int, content_type: str, body: bytes, retry_after: str | None) -> dict[str, Any]:
    """Returns the parsed JSON payload or raises KworkRejected with a transient or auth kind."""
    wait = parse_retry_after(retry_after)
    is_html = body.lstrip().startswith(b"<") or "html" in content_type.lower()
    if status == 429:
        raise KworkRejected("rate_limit", status=status, retry_after=wait)
    if status >= 500:
        raise KworkRejected("server", status=status, retry_after=wait)
    payload: Any = None
    if not is_html:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
    if status in {401, 403}:
        if status == 401 or (isinstance(payload, dict) and _has_auth_hint(payload)):
            raise KworkRejected("auth", status=status)
        raise KworkRejected("html" if is_html else "api_error", status=status, retry_after=wait)
    if is_html:
        raise KworkRejected("html", status=status, retry_after=wait)
    if not isinstance(payload, dict):
        raise KworkRejected("shape", status=status)
    if payload.get("success") is not True:
        if _has_auth_hint(payload):
            raise KworkRejected("auth", status=status)
        raise KworkRejected("api_error", status=status, retry_after=wait)
    return payload


def project_link(project_id: int) -> str:
    return f"https://kwork.ru/projects/{project_id}"


def next_wait_seconds() -> tuple[int, int]:
    delay = random.randint(POLL_MIN_SECONDS, POLL_MAX_SECONDS)
    return delay, delay - POLL_MIN_SECONDS


def cards_from_payload(payload: dict[str, Any]) -> list[OrderCard]:
    if payload.get("success") is not True:
        raise KworkRejected("auth")
    response = payload.get("response")
    if not isinstance(response, list):
        raise KworkRejected("shape")
    cards: list[OrderCard] = []
    for item in response:
        if not isinstance(item, dict):
            continue
        project_id = item.get("id")
        if not isinstance(project_id, int) or isinstance(project_id, bool):
            continue
        price = item.get("price")
        user_raw = item.get("user_id")
        user_id = user_raw if isinstance(user_raw, int) and not isinstance(user_raw, bool) else None
        username_raw = item.get("username")
        username = username_raw.strip() if isinstance(username_raw, str) else ""
        offers_raw = item.get("offers")
        offers = offers_raw if isinstance(offers_raw, int) and not isinstance(offers_raw, bool) else None
        confirmed_raw = item.get("date_confirm")
        date_confirm = confirmed_raw if isinstance(confirmed_raw, int) and not isinstance(confirmed_raw, bool) else None
        cards.append(
            OrderCard(
                source="kwork_api",
                external_id=str(project_id),
                title=str(item.get("title") or "Kwork project"),
                link=project_link(project_id),
                description=str(item.get("description") or ""),
                price=str(price) if isinstance(price, int) and not isinstance(price, bool) else "-",
                user_id=user_id,
                username=username,
                offers=offers,
                date_confirm=date_confirm,
            )
        )
    return cards


async def _read_capped(response: aiohttp.ClientResponse) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.content.iter_chunked(8192):
        total += len(chunk)
        if total > MAX_BYTES:
            raise KworkRejected("shape")
        chunks.append(chunk)
    return b"".join(chunks)


async def fetch_kwork_projects(token: str, page: int = 1) -> list[OrderCard]:
    timeout = aiohttp.ClientTimeout(total=45)
    headers = {
        "Authorization": aiohttp.encode_basic_auth("mobile_api", "qFvfRl7w"),
        "User-Agent": USER_AGENT,
        "Content-Type": "application/x-www-form-urlencoded",
    }
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                API_PROJECTS,
                params={"token": token, "categories": "all", "page": str(page)},
                headers=headers,
            ) as response:
                status = response.status
                content_type = response.headers.get("Content-Type", "")
                retry_after = response.headers.get("Retry-After")
                body = await _read_capped(response)
    except (aiohttp.ClientError, asyncio.TimeoutError) as error:
        raise KworkRejected("transport") from error

    try:
        payload = classify_response(status, content_type, body, retry_after)
    except KworkRejected as error:
        logger.error(
            "Kwork projects rejected http=%s kind=%s retry_after=%s",
            status,
            error.kind,
            error.retry_after,
        )
        raise
    return cards_from_payload(payload)


async def _alert_once(storage: SeenStorage, notifier: Notifier, key: str, text: str) -> None:
    if storage.get_notice(key) == "sent":
        return
    try:
        await notifier.send_owner_alert(text)
    except Exception as error:
        logger.error("Kwork alert failed kind=%s", type(error).__name__)
        return
    storage.set_notice(key, "sent")


async def run_kwork_loop(
    *,
    stop_event: asyncio.Event,
    run_once,
    should_pause,
    wait_seconds=next_wait_seconds,
    on_poll=None,
    backoff: TransientBackoff | None = None,
) -> None:
    pause = backoff or BACKOFF
    while not stop_event.is_set():
        if should_pause():
            logger.info("Kwork poll skipped: paused")
        else:
            try:
                await run_once()
            except Exception as error:
                logger.error("Kwork tick failed: %s", type(error).__name__)
            if on_poll is not None:
                try:
                    on_poll()
                except Exception as error:
                    logger.error("Kwork poll hook failed: %s", type(error).__name__)
        delay, _jitter = wait_seconds()
        backoff_left = pause.remaining()
        if backoff_left:
            delay = backoff_left
            logger.info("Kwork temporary failure #%s, retry in %ss", pause.failures, delay)
        else:
            logger.info(
                "Kwork next poll sleep=%s range=%s-%s",
                delay,
                POLL_MIN_SECONDS,
                POLL_MAX_SECONDS,
            )
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            continue


def _transient_text(error: KworkRejected, delay: int) -> str:
    detail = f"HTTP {error.status}" if error.status else "нет соединения"
    return f"временный сбой источника ({detail}), повтор через {max(1, round(delay / 60))} мин"


def _project_ids(cards: list[OrderCard]) -> list[int]:
    return [int(card.external_id) for card in cards if card.external_id.isdigit()]


def _reached_known(cards: list[OrderCard], storage: SeenStorage, last_max_id: int) -> bool:
    if any(project_id <= last_max_id for project_id in _project_ids(cards)):
        return True
    return any(storage.is_seen(card.source, card.external_id) for card in cards)


async def _fetch_with_catchup(storage: SeenStorage, token: str, max_pages: int) -> tuple[list[OrderCard], bool]:
    """Page 1, then further pages until a known project appears. Returns cards and whether the gap closed."""
    first = await fetch_kwork_projects(token, 1)
    raw = storage.get_notice(NOTICE_LAST_MAX_ID)
    last_max_id = int(raw) if raw and raw.isdigit() else 0
    cards = list(first)
    if not last_max_id or not first or _reached_known(first, storage, last_max_id):
        return cards, True
    known_ids = {card.external_id for card in cards}
    for page in range(2, max(1, max_pages) + 1):
        await asyncio.sleep(PAGE_PAUSE_SECONDS)
        try:
            batch = await fetch_kwork_projects(token, page)
        except KworkRejected as error:
            logger.warning("Kwork catch-up page=%s failed kind=%s; gap stays open", page, error.kind)
            return cards, False
        fresh = [card for card in batch if card.external_id not in known_ids]
        known_ids.update(card.external_id for card in fresh)
        cards.extend(fresh)
        logger.info("Kwork catch-up page=%s cards=%s", page, len(batch))
        if not batch or _reached_known(batch, storage, last_max_id):
            return cards, True
    logger.warning("Kwork catch-up stopped at the page limit %s; older projects are skipped", max_pages)
    return cards, True


async def _kwork_tick(
    *,
    storage: SeenStorage,
    notifier: Notifier,
    accept_cards,
    backoff: TransientBackoff | None = None,
) -> KworkTickResult:
    pause = backoff or BACKOFF
    settings = get_settings()
    token = settings.kwork_token
    if not token:
        if storage.get_notice(NOTICE_MISSING) != "sent":
            logger.error(MISSING_TOKEN_HINT)
        await _alert_once(storage, notifier, NOTICE_MISSING, MISSING_TOKEN_HINT)
        return KworkTickResult(auth_error="missing")
    storage.clear_notice(NOTICE_MISSING)

    try:
        cards, gap_closed = await _fetch_with_catchup(storage, token, settings.KWORK_MAX_CATCHUP_PAGES)
    except KworkRejected as error:
        if error.transient:
            delay = pause.failed(error.retry_after)
            logger.warning("Kwork projects temporary failure kind=%s; no token alert", error.kind)
            return KworkTickResult(auth_error=_transient_text(error, delay))
        pause.reset()
        logger.error("Kwork projects rejected kind=%s", error.kind)
        if error.kind == "auth":
            await _alert_once(storage, notifier, NOTICE_AUTH, TOKEN_STALE)
        elif error.kind == "shape":
            await _alert_once(storage, notifier, NOTICE_SHAPE, SHAPE_PROBLEM)
        return KworkTickResult(auth_error=error.kind)
    pause.reset()
    storage.clear_notice(NOTICE_AUTH)
    storage.clear_notice(NOTICE_SHAPE)
    logger.info("Kwork poll complete cards=%s", len(cards))
    metrics = await accept_cards(cards)
    ids = _project_ids(cards)
    if gap_closed and ids:
        raw = storage.get_notice(NOTICE_LAST_MAX_ID)
        previous = int(raw) if raw and raw.isdigit() else 0
        storage.set_notice(NOTICE_LAST_MAX_ID, str(max(previous, max(ids))))
    return KworkTickResult(found=len(cards), metrics=metrics)
