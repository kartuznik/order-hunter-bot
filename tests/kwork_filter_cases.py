from __future__ import annotations

import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from bot.database import SeenStorage
from bot.kwork_api import cards_from_payload
from bot.kwork_filter import (
    _matched_red,
    REASON_ACCEPT,
    REASON_GRAY,
    REASON_LOW,
    REASON_NO_PROFILE,
    REASON_RED,
    calculate_green_score,
    decide_card,
    title_hash,
)
from bot.models import OrderCard


def card(title: str, description: str = "", price: str = "5000") -> OrderCard:
    return OrderCard(
        source="kwork_api",
        external_id="1",
        title=title,
        link="https://kwork.ru/projects/1",
        description=description,
        price=price,
    )


def expect(order: OrderCard, reason: str, *, repeat: bool = False, gray: bool = False) -> None:
    decision = decide_card(order, title_repeat=repeat)
    assert decision.reason == reason, (decision.reason, reason, order.title)
    assert decision.accept is (reason in {REASON_ACCEPT, REASON_GRAY, REASON_LOW})
    assert decision.gray is gray


def test_green_scores() -> None:
    assert calculate_green_score("телеграм бот", "") == 4
    assert calculate_green_score("парсер python", "") == 6
    assert calculate_green_score("django сайт", "") == 3
    assert calculate_green_score("просто телеграм", "") == 2
    assert calculate_green_score("api интеграция", "") == 2
    assert calculate_green_score("python api", "") == 4
    assert calculate_green_score("telegram bot", "") == 4
    assert calculate_green_score("ai llm python", "") == 9
    assert calculate_green_score("openai интеграция", "") == 3
    assert calculate_green_score("scraping парсер", "") == 5
    assert calculate_green_score("github actions deploy", "") == 1


def test_cyrillic_inflections_keep_dictionary_weight() -> None:
    assert calculate_green_score("Юкассы", "") == calculate_green_score("юкасса", "") == 1
    assert calculate_green_score("юкассы", "") == 1
    assert calculate_green_score("Юкассе", "") == 1
    assert calculate_green_score("интеграции", "") == calculate_green_score("интеграция", "") == 1
    assert calculate_green_score("интеграцию", "") == 1
    assert calculate_green_score("парсеров", "") == calculate_green_score("парсер", "") == 3
    assert calculate_green_score("парсинга", "") == calculate_green_score("парсинг", "") == 3
    assert calculate_green_score("бота", "") == calculate_green_score("бот", "") == 2
    assert calculate_green_score("сервера", "") == calculate_green_score("сервер", "") == 0


def test_stemmer_does_not_match_latin_substrings() -> None:
    assert calculate_green_score("email", "") == 0
    assert calculate_green_score("robot", "") == 0
    assert calculate_green_score("makeup", "") == 0
    assert calculate_green_score("fastapi", "") == 3
    assert calculate_green_score("chatgpt", "") == 3
    expect(card("Рассылка email"), REASON_NO_PROFILE)
    expect(card("Makeup для визитки"), REASON_NO_PROFILE)


def test_email_does_not_match_red_ml() -> None:
    assert _matched_red("email") is None
    assert _matched_red("рассылка email") is None
    decision = decide_card(card("Python email"), title_repeat=False)
    assert decision.reason == REASON_ACCEPT
    assert decision.matched_red == ""


def test_owner_inflected_title_reaches_threshold() -> None:
    title = "Настройка API интеграции и экваринга Юкассы"
    assert calculate_green_score(title, "") == 3
    expect(card(title), REASON_ACCEPT)


def test_low_score_is_rejected() -> None:
    expect(card("просто телеграм"), REASON_LOW)
    expect(card("api интеграция"), REASON_LOW)
    expect(card("github actions deploy"), REASON_LOW)
    expect(card("Нарисовать баннер", "для кафе"), REASON_NO_PROFILE)
    expect(card("Починить email", "нужен парсер"), REASON_ACCEPT)
    expect(card("Только claude", "без стека"), REASON_LOW)


def test_red_still_wins() -> None:
    expect(card("Сайт на react", "и python"), REASON_RED)
    expect(card("Бот на n8n", "и python api"), REASON_ACCEPT)
    expect(card("Скрипт на n8n, либо любой другой ЯП"), REASON_LOW)
    expect(card("Нейросеть для текстов", "python"), REASON_ACCEPT)
    expect(card("Python, москва", "только этот город"), REASON_RED)
    expect(card("Нужен middle+ python", "в команду"), REASON_RED)


def test_score_then_budget_deadline_modules_and_gray() -> None:
    expect(card("Makeup лендинг", "python скрипт"), REASON_ACCEPT)
    expect(card("Python бот", price="1500"), REASON_GRAY, gray=True)
    expect(card("Python бот", price="4999"), REASON_ACCEPT)
    expect(card("Python бот", price="5000"), REASON_ACCEPT)
    expect(card("Python бот", "нужно за 1 день"), REASON_ACCEPT)
    expect(card("Python бот", "успеть за 2 дня"), REASON_GRAY, gray=True)
    expect(card("Python сервис", "6 модулей в личном кабинете", price="8000"), REASON_ACCEPT)
    expect(card("Python сервис", "6 модулей", price="15000"), REASON_ACCEPT)
    expect(card("Python сервис", "4 модуля", price="-"), REASON_GRAY, gray=True)
    expect(card("Нейросеть", "telegram bot на python"), REASON_ACCEPT)
    expect(card("Python", "москва, формат remote"), REASON_ACCEPT)
    expect(card("Claude помощник", "на python"), REASON_GRAY, gray=True)
    expect(card("Python интеграция", "обычная задача"), REASON_ACCEPT, repeat=True)
    expect(card("CI/CD для сервиса", "github actions и python"), REASON_ACCEPT)


def test_user_id_from_payload() -> None:
    parsed = cards_from_payload(
        {
            "success": True,
            "response": [
                {"id": 3, "title": "A", "description": "", "price": 100, "user_id": 42},
                {"id": 4, "title": "B", "description": "", "price": 100, "user_id": True},
            ],
        }
    )
    assert parsed[0].user_id == 42
    assert parsed[1].user_id is None


def test_telegram_family_is_counted_once() -> None:
    title = "Создать тг канал мах и телега новости"
    assert calculate_green_score(title, "") <= 2
    expect(card(title), REASON_LOW)


def test_mini_app_is_gray_not_red() -> None:
    expect(card("Telegram Mini App для бота на Python"), REASON_GRAY, gray=True)
    expect(card("Доработать VK mini app", "бэкенд на python, бот"), REASON_GRAY, gray=True)
    expect(card("TMA для телеграм бота", "python aiogram"), REASON_GRAY, gray=True)
    assert _matched_red("доработка mini apps") is None
    expect(card("Создание VK Mini App"), REASON_LOW)
    expect(card("Доработка Mini Apps"), REASON_LOW)


def test_russian_mini_app_is_gray_not_red() -> None:
    assert _matched_red("разработка мини-приложения для телеграм") is None
    expect(card("Мини-приложение для Telegram бота на Python"), REASON_GRAY, gray=True)
    expect(card("Доработка мини-приложения ВК", "бэкенд на python, бот"), REASON_GRAY, gray=True)
    expect(card("Создать мини приложение"), REASON_LOW)
    expect(card("Разработка мобильного приложения"), REASON_RED)


def test_video_and_mobile_are_red() -> None:
    mobile = card("Разработка мобильного приложения")
    montage = card("Монтаж YouTube роликов + AI сцены")
    expect(mobile, REASON_RED)
    expect(montage, REASON_RED)
    assert decide_card(montage, title_repeat=False).matched_red == "монтаж"
    expect(card("Python монтаж роликов"), REASON_RED)
    expect(card("Сделать мобильного приложения на заказ"), REASON_RED)


def test_relevant_bot_and_ai_check_still_pass() -> None:
    bot_title = "Разработка телеграмм бота"
    assert calculate_green_score(bot_title, "") >= 3
    expect(card(bot_title), REASON_ACCEPT)
    ai_title = "AI-проверка домашних заданий"
    assert calculate_green_score(ai_title, "") >= 3
    expect(card(ai_title), REASON_ACCEPT)


def test_rental_and_cyrillic_smm_descriptions_are_red() -> None:
    rental = card(
        "Аренда сервера на неделю",
        "VPS/VDS не подходят. оплата сразу за весь период.",
    )
    rental_decision = decide_card(rental, title_repeat=False)
    assert rental_decision.reason == REASON_RED
    rental_with_core = decide_card(card("Python аренда сервера"), title_repeat=False)
    assert rental_with_core.reason == REASON_RED
    assert rental_with_core.matched_red == "аренда"

    smm = card(
        "Раскрутка СММ",
        "нужно вести тг, ок, вк. оплата 10000/мес.",
    )
    smm_decision = decide_card(smm, title_repeat=False)
    assert smm_decision.reason == REASON_RED
    smm_with_core = decide_card(card("Python раскрутка смм"), title_repeat=False)
    assert smm_with_core.reason == REASON_RED
    assert smm_with_core.matched_red == "смм"


def test_python_bot_with_payment_still_passes() -> None:
    order = card("Python бот, оплата через Юкассу")
    decision = decide_card(order, title_repeat=False)
    assert decision.reason == REASON_ACCEPT
    assert decision.accept is True
    assert decision.matched_green == "python, бот, юкасса"


def test_title_score_blocks_description_only_hits() -> None:
    promo = card("Продвижение по поиску клиентов", "разработка ботов")
    assert decide_card(promo, title_repeat=False).reason == REASON_RED

    photo = card("Обработать фото undetectable.ai")
    assert calculate_green_score(photo.title, "") == 0
    assert decide_card(photo, title_repeat=False).reason == REASON_NO_PROFILE
    assert calculate_green_score("нужен ai бот", "") == 5

    finished = card("Доделать ботом интеграцию")
    finished_decision = decide_card(finished, title_repeat=False)
    assert finished_decision.reason == REASON_ACCEPT
    assert "бот" in finished_decision.matched_green

    parser = card("Парсер на python")
    assert calculate_green_score(parser.title, "") >= 2
    assert decide_card(parser, title_repeat=False).reason == REASON_ACCEPT

    amo = card("Модуль для риелторов amoCRM")
    assert calculate_green_score(amo.title, "") < 2
    assert decide_card(amo, title_repeat=False).reason == REASON_NO_PROFILE


def test_cheap_price_without_green_core_is_not_gray() -> None:
    expect(card("телеграм бот", price="5000"), REASON_ACCEPT)
    expect(card("телеграм бот", price="2500"), REASON_ACCEPT)
    expect(card("Python бот", price="2500"), REASON_GRAY, gray=True)
    expect(card("Python бот", price="5000"), REASON_ACCEPT)


def test_marketing_spam_is_blocked_and_dev_orders_pass() -> None:
    expect(card("Отметки пользователей в Telegram Stories"), REASON_RED)
    expect(card("Привод аудитории в тг бота"), REASON_RED)
    expect(card("Настроить поток пользователей через рекламу тг-бота"), REASON_RED)
    expect(card("Скопировать телеграм бота"), REASON_ACCEPT)
    expect(card("Создание сложного телеграм бота"), REASON_ACCEPT)
    expect(card("Разработка парсера для отдела кадров", "парсинг и деплой"), REASON_ACCEPT)


def test_title_repeat_window() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        storage = SeenStorage(Path(tmp) / "orders.db")
        digest = title_hash("  Python   Бот ")
        assert title_hash("python бот") == digest
        assert storage.title_seen_within(digest, 7) is False
        storage.remember_title(digest)
        assert storage.title_seen_within(digest, 7) is True
        old = (datetime.now(tz=UTC) - timedelta(days=8)).isoformat()
        with storage._connect() as conn, conn:
            conn.execute("UPDATE title_hashes SET seen_at = ?", (old,))
        assert storage.title_seen_within(digest, 7) is False
