"""Text and buttons for the owner commands. This module does not talk to Telegram."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.database import SeenStorage
from bot.kwork_filter import parse_budget_rub
from bot.models import OrderCard
from bot.restart_requests import BUTTONS as RESTART_BUTTONS
from bot.restart_requests import RESTART_PREFIX, STATUS_CODE, request_restart, status_text
from bot.run_control import RunControl
from bot.suggestions import apply_suggestion, decline_suggestion, refresh_suggestions

REFRESH_TIMES = (time(10, 0), time(20, 0))
REFRESH_SLOT_KEY = "suggestions_slot"
FEEDBACK_WINDOW = timedelta(days=30)
PARK_DAYS = 7
JUNK_VOTES = 3
REASON_LABELS = {
    "stack": "не мой стек",
    "profile": "не мой профиль",
    "scope": "нереальный срок/объём",
    "budget": "низкий бюджет",
    "customer": "не тот заказчик",
    "spam": "спам / скам / серое",
    "duplicate": "дубль",
    "none": "без причины",
    "unclear_spec": "мутное ТЗ",
    "small_budget": "маловат бюджет",
    "tight_deadline": "срок / объём",
    "many_offers": "много откликов",
    "weak_customer": "слабый заказчик",
    "stale": "протухло",
}
# Multi-select reasons: code -> (stored reason, button). Codes live in callback_data, keep them stable.
JUNK_REASONS = {
    "t": ("stack", "🧰 Не мой стек"),
    "p": ("profile", "🚫 Не профиль"),
    "w": ("scope", "⏰ Нереальный срок"),
    "b": ("budget", "💸 Низкий бюджет"),
    "c": ("customer", "👤 Не тот клиент"),
    "s": ("spam", "⚠️ Спам / скам"),
    "d": ("duplicate", "🔁 Дубль"),
    "n": ("none", "🤐 Без причины"),
}
MAYBE_REASONS = {
    "u": ("unclear_spec", "🧩 Мутное ТЗ"),
    "l": ("small_budget", "💸 Мал бюджет"),
    "e": ("tight_deadline", "⏰ Срок / объём"),
    "o": ("many_offers", "👥 Конкуренция"),
    "k": ("weak_customer", "👤 Слабый клиент"),
    "x": ("stale", "⌛ Протухло"),
}
# Rows of reason buttons. A row holds at most two buttons and fits 30 width (keyboard_layout.check_rows).
# Pairs that would overflow the bubble on a phone stay single; the report lists them as a deviation.
JUNK_LAYOUT = (("t", "p"), ("w",), ("b",), ("c",), ("s", "d"), ("n",))
MAYBE_LAYOUT = (("u", "l"), ("e", "o"), ("k",), ("x",))
MULTI = {
    "fbj:": ("junk", JUNK_REASONS, JUNK_LAYOUT),
    "fbm:": ("maybe", MAYBE_REASONS, MAYBE_LAYOUT),
}
# Reason buttons of older cards (fb:n:<code>:<key>), one reason per tap.
REASON_CODES = {
    "t": "stack",
    "b": "budget",
    "c": "customer",
    "s": "spam",
    "d": "duplicate",
    "n": "none",
}
COMMANDS = {
    "/search",
    "/pause",
    "/stats",
    "/filters",
    "/health",
    "/restart",
    "/help",
}


def moscow_tz() -> tzinfo:
    try:
        return ZoneInfo("Europe/Moscow")
    except ZoneInfoNotFoundError:
        # Moscow has stayed on UTC+3 without DST since 2014.
        return timezone(timedelta(hours=3), "MSK")


def latest_refresh_slot(now: datetime, tz: tzinfo | None = None) -> datetime:
    zone = tz or moscow_tz()
    current = (now if now.tzinfo is not None else now.replace(tzinfo=UTC)).astimezone(zone)
    for day in (current.date(), current.date() - timedelta(days=1)):
        for moment in sorted(REFRESH_TIMES, reverse=True):
            slot = datetime.combine(day, moment, tzinfo=zone)
            if slot <= current:
                return slot.astimezone(UTC)
    raise AssertionError("unreachable: yesterday's last slot is always in the past")


def command_name(text: str) -> str | None:
    token = text.strip().split(maxsplit=1)[0].lower()
    name = token.split("@", 1)[0]
    if name in COMMANDS:
        return name
    return None


def callback_key(external_id: str) -> str:
    return hashlib.sha256(external_id.encode("utf-8")).hexdigest()[:16]


def card_keyboard(card_key: str) -> InlineKeyboardMarkup:
    """Rating buttons only: the order link is already in the card text."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="👍 Релевантно", callback_data=f"fb:r:{card_key}"),
                InlineKeyboardButton(text="👎 Мусор", callback_data=f"fb:j:{card_key}"),
            ],
            [InlineKeyboardButton(text="🤔 Релевантно, но…", callback_data=f"fb:m:{card_key}")],
        ]
    )


def order_keyboard(card: OrderCard) -> InlineKeyboardMarkup:
    return card_keyboard(callback_key(card.external_id))


def _mask_codes(table: dict, mask: int) -> list[str]:
    return [code for index, code in enumerate(table) if mask & (1 << index)]


def multi_reason_keyboard(prefix: str, card_key: str, mask: int) -> InlineKeyboardMarkup:
    """Reason rows from the layout; a tap toggles ✅, «Готово» saves all selected."""
    _verdict, table, layout = MULTI[prefix]
    selected = set(_mask_codes(table, mask))

    def button(code: str) -> InlineKeyboardButton:
        text = table[code][1]
        if code in selected:
            text = "✅ " + text.split(" ", 1)[1]
        return InlineKeyboardButton(text=text, callback_data=f"{prefix}t:{mask:x}:{code}:{card_key}")

    rows: list[list[InlineKeyboardButton]] = [[button(code) for code in line] for line in layout]
    done = f"✔️ Готово ({len(selected)})" if selected else "✔️ Готово"
    rows.append([InlineKeyboardButton(text=done, callback_data=f"{prefix}ok:{mask:x}:{card_key}")])
    rows.append([InlineKeyboardButton(text="↩️ Отменить оценку", callback_data=f"{prefix}u:{card_key}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _card_from_snapshot(snapshot: dict) -> OrderCard:
    return OrderCard(
        source=str(snapshot["source"]),
        external_id=str(snapshot["external_id"]),
        title=str(snapshot["title"]),
        link=str(snapshot["link"]),
        description=str(snapshot["description"]),
        price=str(snapshot["price"]),
        user_id=snapshot["user_id"],
        username=str(snapshot["username"] or ""),
    )


def restart_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data=f"{RESTART_PREFIX}{code}")] for code, text in RESTART_BUTTONS
        ]
    )


RUN_STATUS_LABELS = {
    "sent": "отправлено",
    "no_new": "новых нет",
    "source_failed": "сбой источника",
    "auth_failed": "ошибка авторизации",
}


def _run_header(row: dict, label: str) -> str:
    lines = [f"{label} {row['started_at']}"]
    status = RUN_STATUS_LABELS.get(row.get("status") or "")
    if status:
        lines.append(f"статус: {status}")
    if "polls_24h" in row:
        lines.append(f"опросов за 24 ч: {row['polls_24h']} (со сбоем: {row.get('failed_24h', 0)})")
    return "\n".join(lines)


def format_source_run(row: dict) -> str:
    label = "Kwork" if row["source"] == "kwork" else "Почта"
    header = _run_header(row, label)
    if row["auth_error"]:
        reason = "отказ авторизации" if row["auth_error"] == "auth" else row["auth_error"]
        return f"{header}\nпрогон не состоялся: {reason}."
    reasons = row["reasons"]
    return (
        f"{header}\n"
        f"найдено: {row['found']}\n"
        f"дошло до владельца: {row['new_sent']}\n"
        f"отсеяно красным списком: {int(reasons.get('blocked_by_red_list', 0))}\n"
        f"отсеяно блэклистом: {int(reasons.get('blocked_by_blacklist', 0))}\n"
        f"без слов профиля: {int(reasons.get('no_profile_match', 0))}"
    )


def format_run_now(*, found: int, new_sent: int, auth_error: str, reasons: dict[str, int]) -> str:
    if auth_error:
        reason = "отказ авторизации" if auth_error == "auth" else auth_error
        return f"Прогон Kwork не состоялся: {reason}."
    text = format_source_run(
        {
            "source": "kwork",
            "started_at": "",
            "found": found,
            "new_sent": new_sent,
            "auth_error": "",
            "reasons": reasons,
        }
    )
    return text.replace("Kwork \n", "Прогон Kwork\n", 1)


def format_run_stats(rows: list[dict]) -> str:
    if not rows:
        return "Прогонов ещё не было."
    return "\n\n".join(format_source_run(row) for row in rows)


def format_rejected_stats(report: dict) -> str:
    counts = report["counts"]
    lines = [
        "Отсев за 30 дней",
        f"красный список: {counts.get('blocked_by_red_list', 0)}",
        f"блэклист: {counts.get('blocked_by_blacklist', 0)}",
        f"нет слов профиля: {counts.get('no_profile_match', 0)}",
        "Последние без слов профиля:",
    ]
    titles = report["no_profile_titles"]
    if titles:
        lines.extend(f"- {title}" for title in titles)
    else:
        lines.append("нет")
    return "\n".join(lines)


def _reason_counts(votes: list[dict]) -> list[str]:
    counts: dict[str, int] = {}
    for vote in votes:
        for reason in vote.get("reasons") or ([vote["reason"]] if vote["reason"] else []):
            label = REASON_LABELS.get(str(reason), str(reason))
            counts[label] = counts.get(label, 0) + 1
    if not counts:
        return ["нет"]
    return [f"{label}: {count}" for label, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]


def format_feedback_stats(storage: SeenStorage, *, now: datetime) -> str:
    since = (now.astimezone(UTC) - FEEDBACK_WINDOW).isoformat(timespec="seconds")
    votes = storage.feedback_since(since)
    relevant = sum(1 for vote in votes if vote["verdict"] == "relevant")
    maybe = [vote for vote in votes if vote["verdict"] == "maybe"]
    junk = [vote for vote in votes if vote["verdict"] == "junk"]
    total = relevant + len(maybe) + len(junk)
    percent = 0 if total == 0 else round(100 * relevant / total)
    customers: dict[str, int] = {}
    for vote in junk:
        name = str(vote["username"] or "").strip() or (
            f"user {vote['user_id']}" if vote["user_id"] is not None else ""
        )
        if name:
            customers[name] = customers.get(name, 0) + 1
    lines = [
        "Фидбэк за 30 дней",
        f"оценок: {total}",
        f"релевантных: {percent}%",
        f"релевантно, но…: {len(maybe)}",
        f"мусор: {len(junk)}",
    ]
    lines.append("Причины мусора:")
    lines.extend(_reason_counts(junk))
    lines.append("Причины «релевантно, но…»:")
    lines.extend(_reason_counts(maybe))
    lines.append("Заказчики по мусору:")
    if customers:
        lines.extend(
            f"{name}: {count}" for name, count in sorted(customers.items(), key=lambda item: (-item[1], item[0]))[:5]
        )
    else:
        lines.append("нет")
    return "\n".join(lines)


def format_parked(storage: SeenStorage, *, now: datetime) -> str:
    rows = storage.parked_list(now)
    if not rows:
        return "Парковка пуста."
    lines = ["Парковка"]
    for row in rows[:30]:
        lines.append(
            f"#{row['order_id']} {row['title']} — {row['price']} ₽, балл {row['score']}, до {row['expires_at']}"
        )
    if len(rows) > 30:
        lines.append(f"ещё {len(rows) - 30}")
    return "\n".join(lines)


class OwnerCommands:
    def __init__(self, storage: SeenStorage, run_control: RunControl, run_kwork, data_dir: Path | None = None) -> None:
        self.storage = storage
        self.run_control = run_control
        self._run_kwork = run_kwork
        self.data_dir = data_dir

    async def run_now(self, *, now: datetime | None = None) -> str:
        moment = now or datetime.now(tz=UTC)
        async with self.run_control.lock:
            outcome = await self._run_kwork()
            self._record("kwork", outcome, moment)
        metrics = outcome.metrics or {}
        reasons = {} if outcome.auth_error else metrics.get("reasons", {})
        return format_run_now(
            found=0 if outcome.auth_error else outcome.found,
            new_sent=0 if outcome.metrics is None else int(metrics.get("sent_notifications", 0)),
            auth_error=outcome.auth_error,
            reasons={str(key): int(value) for key, value in reasons.items()},
        )

    def record_kwork(self, outcome, *, now: datetime | None = None) -> None:
        self._record("kwork", outcome, now or datetime.now(tz=UTC))

    def record_mail(self, metrics: dict, *, now: datetime | None = None) -> None:
        moment = now or datetime.now(tz=UTC)
        self.storage.save_run(
            started_at=moment.astimezone(UTC).isoformat(timespec="seconds"),
            source="mail",
            found=int(metrics["seen_total"]),
            passed=int(metrics["passed_filter"]),
            new_sent=int(metrics["sent_notifications"]),
            parked=int(metrics["parked"]),
            auth_error="",
            reasons={str(key): int(value) for key, value in metrics["reasons"].items()},
        )

    def _record(self, source: str, outcome, moment: datetime) -> None:
        metrics = outcome.metrics or {}
        reasons = metrics.get("reasons", {})
        self.storage.save_run(
            started_at=moment.astimezone(UTC).isoformat(timespec="seconds"),
            source=source,
            found=0 if outcome.auth_error else int(outcome.found),
            passed=0 if outcome.metrics is None else int(metrics.get("passed_filter", 0)),
            new_sent=0 if outcome.metrics is None else int(metrics.get("sent_notifications", 0)),
            parked=0 if outcome.metrics is None else int(metrics.get("parked", 0)),
            auth_error=outcome.auth_error,
            reasons={} if outcome.auth_error else {str(key): int(value) for key, value in reasons.items()},
        )

    def run_stats(self) -> str:
        return format_run_stats(self.storage.runs())

    def rejected_stats(self, *, now: datetime | None = None) -> str:
        return format_rejected_stats(self.storage.rejection_report(now or datetime.now(tz=UTC)))

    def pause(self) -> str:
        return self.run_control.pause()

    def resume(self) -> str:
        return self.run_control.resume()

    def feedback_stats(self, *, now: datetime | None = None) -> str:
        return format_feedback_stats(self.storage, now=now or datetime.now(tz=UTC))

    def blacklist(self, argument: str, *, now: datetime | None = None) -> str:
        """Argument of «/filters blacklist»: «add текст» or «remove текст»."""
        parts = argument.strip().split(maxsplit=1)
        action = parts[0].lower() if parts else ""
        pattern = parts[1].strip() if len(parts) > 1 else ""
        moment = (now or datetime.now(tz=UTC)).astimezone(UTC).isoformat(timespec="seconds")
        if action == "add":
            if not pattern:
                return "Укажи паттерн: /filters blacklist add текст"
            result = self.storage.blacklist_add(pattern, source="manual", added_at=moment)
            if result == "exists":
                return "Такой паттерн уже есть."
            return "Паттерн добавлен."
        if action == "remove":
            if not pattern:
                return "Укажи паттерн: /filters blacklist remove текст"
            if not self.storage.blacklist_remove(pattern):
                return "Паттерн не найден."
            return "Паттерн удалён."
        return "Формат: /filters blacklist add текст или /filters blacklist remove текст."

    def parked_clear(self) -> str:
        count = self.storage.clear_parked()
        return f"Парковка очищена: {count}."

    def refresh_daily(self, now: datetime) -> bool:
        """Refresh at 10:00 and 20:00 Moscow time; missed slots collapse into one refresh."""
        slot = latest_refresh_slot(now).isoformat(timespec="seconds")
        done = self.storage.get_notice(REFRESH_SLOT_KEY)
        if done is not None and done >= slot:
            return False
        refresh_suggestions(self.storage, now=now)
        self.storage.set_notice(REFRESH_SLOT_KEY, slot)
        return True

    def status(self, *, now: datetime | None = None) -> str:
        if self.data_dir is None:
            return "Статус недоступен: не задана папка данных."
        return status_text(self.data_dir, "order", now=now)

    def handle_callback(self, data: str, *, now: datetime | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
        moment = now or datetime.now(tz=UTC)
        if data == f"{RESTART_PREFIX}{STATUS_CODE}":
            return self.status(now=moment), None
        if data.startswith(RESTART_PREFIX):
            if self.data_dir is None:
                return "Перезапуск недоступен: не задана папка данных.", None
            return request_restart(self.data_dir, data[len(RESTART_PREFIX) :], via="order", now=moment), None
        if data.startswith("sg:"):
            return self._suggestion_callback(data, moment), None
        if data[:4] in MULTI:
            return self._multi_reason_callback(data, moment)
        if not data.startswith("fb:"):
            return "Неизвестная кнопка.", None
        parts = data.split(":")
        if len(parts) < 3:
            return "Неизвестная кнопка.", None
        kind = parts[1]
        if kind == "n":
            if len(parts) != 4:
                return "Неизвестная кнопка.", None
            reason = REASON_CODES.get(parts[2])
            card_key = parts[3]
            if reason is None:
                return "Неизвестная кнопка.", None
            snapshot = self.storage.snapshot(card_key)
            if snapshot is None or not self.storage.set_feedback_reason(snapshot["external_id"], reason):
                return "Сначала отметь заказ как мусор.", None
            refresh_suggestions(self.storage, now=moment)
            return f"Причина: {REASON_LABELS[reason]}.", order_keyboard(_card_from_snapshot(snapshot))
        card_key = parts[2]
        snapshot = self.storage.snapshot(card_key)
        if snapshot is None:
            return "Карточка не найдена.", None
        if kind == "r":
            self._write_feedback(snapshot, "relevant", None, moment)
            created = refresh_suggestions(self.storage, now=moment)
            note = " Есть новое предложение: /filters." if created else ""
            return f"Отмечено: релевантно.{note}", None
        if kind == "j":
            self._write_feedback(snapshot, "junk", None, moment)
            return "Отмечено: мусор. Отметь причины и нажми «Готово».", multi_reason_keyboard("fbj:", card_key, 0)
        if kind == "m":
            self._write_feedback(snapshot, "maybe", None, moment)
            refresh_suggestions(self.storage, now=moment)
            return (
                "Отмечено: релевантно, но… Отметь, что мешает, и нажми «Готово».",
                multi_reason_keyboard("fbm:", card_key, 0),
            )
        return "Неизвестная кнопка.", None

    def _multi_reason_callback(self, data: str, now: datetime) -> tuple[str, InlineKeyboardMarkup | None]:
        prefix, rest = data[:4], data[4:]
        verdict, table, _groups = MULTI[prefix]
        action, _, rest = rest.partition(":")
        if action == "i":
            return "Отметь причины ниже и нажми «Готово».", None
        if action == "u":
            snapshot = self.storage.snapshot(rest)
            if snapshot is None:
                return "Карточка не найдена.", None
            self.storage.delete_feedback(str(snapshot["external_id"]))
            refresh_suggestions(self.storage, now=now)
            return "Оценка отменена.", card_keyboard(rest)
        raw_mask, _, rest = rest.partition(":")
        try:
            mask = int(raw_mask, 16)
        except ValueError:
            return "Кнопка устарела.", None
        if action == "t":
            code, _, card_key = rest.partition(":")
            if code not in table or not card_key:
                return "Неизвестная причина.", None
            bit = 1 << list(table).index(code)
            mask ^= bit
            name = table[code][1].split(" ", 1)[1]
            return f"{name}: {'отмечено' if mask & bit else 'снято'}", multi_reason_keyboard(prefix, card_key, mask)
        if action != "ok":
            return "Кнопка устарела.", None
        if not mask:
            return "Отметь хотя бы одну причину.", None
        snapshot = self.storage.snapshot(rest)
        if snapshot is None:
            return "Карточка не найдена.", None
        reasons = [table[code][0] for code in _mask_codes(table, mask)]
        if not self.storage.set_feedback_reasons(str(snapshot["external_id"]), verdict, reasons):
            return "Оценка уже изменена: оцени заказ заново.", card_keyboard(rest)
        created = refresh_suggestions(self.storage, now=now)
        note = " Есть новое предложение: /filters." if created else ""
        labels = ", ".join(REASON_LABELS[reason] for reason in reasons)
        return f"Причины сохранены: {labels}.{note}", card_keyboard(rest)

    def _suggestion_callback(self, data: str, now: datetime) -> str:
        parts = data.split(":")
        if len(parts) != 3 or parts[1] not in {"a", "d"} or not parts[2].isdigit():
            return "Неизвестная кнопка."
        suggestion_id = int(parts[2])
        if parts[1] == "a":
            return apply_suggestion(self.storage, suggestion_id, now=now)
        return decline_suggestion(self.storage, suggestion_id, now=now)

    def _write_feedback(self, snapshot: dict, verdict: str, reason: str | None, now: datetime) -> None:
        self.storage.save_feedback(
            order_id=str(snapshot["external_id"]),
            verdict=verdict,
            reason=reason,
            created_at=now.astimezone(UTC).isoformat(timespec="seconds"),
            user_id=snapshot["user_id"],
            username=str(snapshot["username"] or ""),
            price_rub=parse_budget_rub(str(snapshot["price"])),
            title=str(snapshot["title"]),
            description=str(snapshot["description"]),
        )

    def penalty_for(self, user_id: int | None, *, now: datetime) -> int:
        del user_id, now
        return 0
