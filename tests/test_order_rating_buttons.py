"""Rating buttons of an order card: 👍 / 👎 / 🤔, multi-select reasons, undo, old cards, word proposals."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from bot.config import GREEN_WEIGHTS, RED_KEYWORDS
from bot.database import SeenStorage
from bot.kwork_api import KworkTickResult
from bot.models import OrderCard
from bot.notifier import render_order
from bot.owner_commands import (
    JUNK_REASONS, MAYBE_REASONS, OwnerCommands, callback_key, multi_reason_keyboard, order_keyboard,
)
from bot.run_control import RunControl
from bot.keyboard_layout import check_rows
from bot.suggestions import TECH_WORDS, _green_proposals, _rated, suggestion_lines

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)


def _card(title: str, external_id: str = "1", **kwargs) -> OrderCard:
    return OrderCard(
        source="kwork_api", external_id=external_id, title=title, link=f"https://kwork.ru/projects/{external_id}",
        description=kwargs.pop("description", ""), price=kwargs.pop("price", "8000"),
        user_id=kwargs.pop("user_id", None), username=kwargs.pop("username", ""),
    )


def _setup(tmp_path: Path) -> tuple[SeenStorage, OwnerCommands]:
    storage = SeenStorage(tmp_path / "orders.db")

    async def _idle():
        return KworkTickResult()

    return storage, OwnerCommands(storage, RunControl(), _idle)


def _remember(storage: SeenStorage, card: OrderCard) -> str:
    key = callback_key(card.external_id)
    storage.save_snapshot(
        callback_key=key, external_id=card.external_id, source=card.source, title=card.title,
        description=card.description, link=card.link, price=card.price, user_id=card.user_id, username=card.username,
    )
    return key


def _texts(markup) -> list[list[str]]:
    return [[button.text for button in row] for row in markup.inline_keyboard]


def _pick(commands: OwnerCommands, prefix: str, key: str, codes: str) -> tuple[str, object]:
    """Tap each reason like the owner does, then «Готово»."""
    mask = 0
    markup = None
    for code in codes:
        answer, markup = commands.handle_callback(f"{prefix}t:{mask:x}:{code}:{key}", now=NOW)
        mask = int(markup.inline_keyboard[-2][0].callback_data.split(":")[2], 16)
    return commands.handle_callback(f"{prefix}ok:{mask:x}:{key}", now=NOW)


def _vote(storage: SeenStorage, order_id: str) -> dict:
    return next(vote for vote in storage.feedback_since("") if vote["order_id"] == order_id)


def test_card_has_three_rating_buttons_and_no_link_button():
    card = _card("Python бот", "15")
    markup = order_keyboard(card)
    assert _texts(markup) == [["👍 Релевантно", "👎 Мусор"], ["🤔 Релевантно, но…"]]
    key = callback_key("15")
    assert [b.callback_data for row in markup.inline_keyboard for b in row] == [f"fb:r:{key}", f"fb:j:{key}", f"fb:m:{key}"]
    assert all(button.url is None for row in markup.inline_keyboard for button in row)
    assert "Ссылка: https://kwork.ru/projects/15" in render_order(card)


def _suggestions(storage: SeenStorage) -> str:
    lines = suggestion_lines(storage)
    return "\n".join(text for _suggestion_id, text in lines) or "Предложений нет."


def test_junk_reasons_keyboard_layout():
    markup = multi_reason_keyboard("fbj:", "k" * 16, 0)
    assert _texts(markup) == [
        ["🧰 Не мой стек", "🚫 Не профиль"], ["⏰ Нереальный срок"], ["💸 Низкий бюджет"], ["👤 Не тот клиент"],
        ["⚠️ Спам / скам", "🔁 Дубль"], ["🤐 Без причины"],
        ["✔️ Готово"], ["↩️ Отменить оценку"],
    ]
    picked = multi_reason_keyboard("fbj:", "k" * 16, 0b100001)
    assert ["✅ Не мой стек", "🚫 Не профиль"] in _texts(picked)
    assert ["✅ Спам / скам", "🔁 Дубль"] in _texts(picked)
    assert ["✔️ Готово (2)"] in _texts(picked)


def test_reason_rows_fit_phone_width():
    for prefix in ("fbj:", "fbm:"):
        markup = multi_reason_keyboard(prefix, "k" * 16, 0)
        rows = [[button.text for button in row] for row in markup.inline_keyboard]
        assert check_rows(rows) == []


def test_maybe_reasons_two_per_row_with_short_labels():
    markup = multi_reason_keyboard("fbm:", "k" * 16, 0)
    assert _texts(markup) == [
        ["🧩 Мутное ТЗ", "💸 Мал бюджет"], ["⏰ Срок / объём", "👥 Конкуренция"],
        ["👤 Слабый клиент"], ["⌛ Протухло"], ["✔️ Готово"], ["↩️ Отменить оценку"],
    ]


def test_every_callback_fits_telegram_limit():
    key = callback_key("какой-то очень длинный идентификатор заказа" * 3)
    keyboards = [order_keyboard(_card("x", "9" * 40))]
    keyboards += [multi_reason_keyboard("fbj:", key, mask) for mask in (0, (1 << len(JUNK_REASONS)) - 1)]
    keyboards += [multi_reason_keyboard("fbm:", key, mask) for mask in (0, (1 << len(MAYBE_REASONS)) - 1)]
    for markup in keyboards:
        for row in markup.inline_keyboard:
            for button in row:
                assert len(button.callback_data.encode("utf-8")) <= 64


def test_junk_multi_select_saves_all_reasons(tmp_path):
    storage, commands = _setup(tmp_path)
    key = _remember(storage, _card("Python бот", "15", username="bad_buyer"))
    answer, markup = commands.handle_callback(f"fb:j:{key}", now=NOW)
    assert answer.startswith("Отмечено: мусор.")
    assert markup.inline_keyboard[0][0].text == "🧰 Не мой стек"
    assert _vote(storage, "15")["verdict"] == "junk"
    answer, markup = commands.handle_callback(f"fbj:t:0:p:{key}", now=NOW)
    assert answer == "Не профиль: отмечено"
    answer, _ = commands.handle_callback(f"fbj:t:2:p:{key}", now=NOW)
    assert answer == "Не профиль: снято"
    answer, markup = _pick(commands, "fbj:", key, "tsb")
    assert answer == "Причины сохранены: не мой стек, низкий бюджет, спам / скам / серое."
    assert _texts(markup) == [["👍 Релевантно", "👎 Мусор"], ["🤔 Релевантно, но…"]]
    vote = _vote(storage, "15")
    assert vote["reasons"] == ["stack", "budget", "spam"] and vote["reason"] == "stack"
    stats = commands.feedback_stats(now=NOW)
    for line in ("мусор: 1", "не мой стек: 1", "низкий бюджет: 1", "спам / скам / серое: 1", "bad_buyer: 1"):
        assert line in stats


def test_maybe_is_its_own_category_in_stats(tmp_path):
    storage, commands = _setup(tmp_path)
    liked = _remember(storage, _card("Python бот", "1"))
    commands.handle_callback(f"fb:r:{liked}", now=NOW)
    key = _remember(storage, _card("Telegram бот", "2"))
    answer, markup = commands.handle_callback(f"fb:m:{key}", now=NOW)
    assert answer.startswith("Отмечено: релевантно, но…")
    assert markup.inline_keyboard[0][0].text == "🧩 Мутное ТЗ"
    answer, _ = _pick(commands, "fbm:", key, "ux")
    assert answer == "Причины сохранены: мутное ТЗ, протухло."
    assert _vote(storage, "2")["verdict"] == "maybe"
    stats = commands.feedback_stats(now=NOW)
    assert "оценок: 2" in stats and "релевантных: 50%" in stats
    assert "релевантно, но…: 1" in stats and "мусор: 0" in stats
    tail = stats.split("Причины «релевантно, но…»:")[1]
    assert "мутное ТЗ: 1" in tail and "протухло: 1" in tail


def test_undo_removes_rating_and_reasons(tmp_path):
    storage, commands = _setup(tmp_path)
    for prefix, kind in (("fbj:", "j"), ("fbm:", "m")):
        key = _remember(storage, _card("Python бот", "7"))
        commands.handle_callback(f"fb:{kind}:{key}", now=NOW)
        _pick(commands, prefix, key, "u" if prefix == "fbm:" else "t")
        answer, markup = commands.handle_callback(f"{prefix}u:{key}", now=NOW)
        assert answer == "Оценка отменена."
        assert _texts(markup)[0] == ["👍 Релевантно", "👎 Мусор"]
        assert storage.feedback_since("") == []


def test_service_buttons_and_stale_presses(tmp_path):
    storage, commands = _setup(tmp_path)
    key = _remember(storage, _card("Python бот", "3"))
    assert commands.handle_callback("fbj:i", now=NOW) == ("Отметь причины ниже и нажми «Готово».", None)
    assert commands.handle_callback(f"fbj:ok:0:{key}", now=NOW) == ("Отметь хотя бы одну причину.", None)
    assert commands.handle_callback(f"fbj:t:zz:t:{key}", now=NOW) == ("Кнопка устарела.", None)
    assert commands.handle_callback(f"fbj:t:0:q:{key}", now=NOW) == ("Неизвестная причина.", None)
    assert commands.handle_callback("fbj:ok:1:0000000000000000", now=NOW) == ("Карточка не найдена.", None)
    commands.handle_callback(f"fb:r:{key}", now=NOW)
    answer, markup = commands.handle_callback(f"fbj:ok:1:{key}", now=NOW)
    assert answer == "Оценка уже изменена: оцени заказ заново."
    assert _vote(storage, "3")["verdict"] == "relevant"


def test_rerating_clears_old_reasons(tmp_path):
    storage, commands = _setup(tmp_path)
    key = _remember(storage, _card("Python бот", "4"))
    commands.handle_callback(f"fb:j:{key}", now=NOW)
    _pick(commands, "fbj:", key, "tb")
    commands.handle_callback(f"fb:r:{key}", now=NOW)
    vote = _vote(storage, "4")
    assert vote["verdict"] == "relevant" and vote["reasons"] == [] and vote["reason"] is None


def test_old_card_buttons_still_work(tmp_path):
    storage, commands = _setup(tmp_path)
    key = _remember(storage, _card("Python бот", "5"))
    commands.handle_callback(f"fb:j:{key}", now=NOW)
    answer, markup = commands.handle_callback(f"fb:n:s:{key}", now=NOW)
    assert answer == "Причина: спам / скам / серое."
    assert _texts(markup)[0] == ["👍 Релевантно", "👎 Мусор"]
    assert _vote(storage, "5")["reasons"] == ["spam"]


def test_profile_and_spam_feed_red_words_and_maybe_protects(tmp_path):
    storage, commands = _setup(tmp_path)
    commands.handle_callback(f"fb:r:{_remember(storage, _card('Python бот', '8'))}", now=NOW)
    for index, (title, codes) in enumerate((
        ("Python бот для битрикс", "p"), ("Django сервис битрикс", "s"), ("FastAPI и битрикс", "ps"),
        ("Битрикс и телеграм", "p"), ("Битрикс Python", "s"),
    ), start=1):
        key = _remember(storage, _card(title, str(index), user_id=index))
        commands.handle_callback(f"fb:j:{key}", now=NOW)
        _pick(commands, "fbj:", key, codes)
    assert "«битрикс»" in _suggestions(storage)
    maybe = _remember(storage, _card("Нужен битрикс и python бот", "9"))
    commands.handle_callback(f"fb:m:{maybe}", now=NOW)
    assert _suggestions(storage) == "Предложений нет."


def test_budget_and_customer_junk_do_not_make_red_words(tmp_path):
    storage, commands = _setup(tmp_path)
    commands.handle_callback(f"fb:r:{_remember(storage, _card('Python бот', '8'))}", now=NOW)
    for index in range(1, 6):
        key = _remember(storage, _card(f"Битрикс задача {index}", str(index), user_id=index, price="1000"))
        commands.handle_callback(f"fb:j:{key}", now=NOW)
        _pick(commands, "fbj:", key, "c")
    assert "битрикс" not in _suggestions(storage)


def test_maybe_counts_as_positive_for_green_words():
    word = next(w for w in TECH_WORDS if w not in GREEN_WEIGHTS and w not in RED_KEYWORDS and w.isalpha())
    votes = [{"order_id": str(i), "verdict": "maybe", "title": f"Проект {word}", "description": "", "reasons": []}
             for i in range(4)]
    assert _green_proposals(votes, (), {}) == []
    assert {"kind": "green_word", "payload": {"word": word, "weight": TECH_WORDS[word]}} in _green_proposals(
        _rated(votes), (), {}
    )
