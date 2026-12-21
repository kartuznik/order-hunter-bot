import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.append(str(Path(__file__).resolve().parents[1]))

from bot.database import SeenStorage
from bot.filter_audit import filter_audit, word_groups


def test_filter_audit_counts_each_order_once():
    store = Mock(spec=SeenStorage)
    store.dynamic_green_words.return_value = {"auditword": 2}
    store.dynamic_red_words.return_value = ()
    store.red_rejections = Mock(return_value=[])
    store.feedback_since.return_value = [
        {"title": "FastAPI fastapi", "description": "fastapi", "verdict": "relevant"},
        {"title": "Both", "description": "fastapi auditword", "verdict": "junk"},
        {"title": "None", "description": "", "verdict": "junk"},
    ]
    text = filter_audit(store)
    assert "Без совпадений: 1" in text
    assert "fastapi: 1 / 1 · 50%" in text
    assert "auditword: 0 / 1 · 0%" in text
    assert "Both" not in text and "FastAPI fastapi" not in text


def test_filter_audit_without_votes_says_so():
    store = Mock(spec=SeenStorage)
    store.dynamic_green_words.return_value = {}
    store.dynamic_red_words.return_value = ()
    store.red_rejections = Mock(return_value=[])
    store.feedback_since.return_value = []
    text = filter_audit(store)
    assert "Зелёные слова: пока нет оценённых заказов." in text
    assert "Отказов по красным словам пока не записано." in text


def test_synonyms_are_one_group():
    groups = word_groups(["telegram", "тг", "телеграм", "бот", "bot", "парсер", "парсинг", "python", "питон"])
    assert groups["тг"] == groups["telegram"] == groups["телеграм"]
    assert groups["bot"] == groups["бот"] != groups["telegram"]
    assert groups["парсинг"] == groups["парсер"]
    store = Mock(spec=SeenStorage)
    store.dynamic_green_words.return_value = {}
    store.dynamic_red_words.return_value = ()
    store.red_rejections = Mock(return_value=[])
    store.feedback_since.return_value = [
        {"title": "Парсер и парсинг сайта", "description": "", "verdict": "relevant"},
        {"title": "Python питон скрипт", "description": "", "verdict": "junk"},
    ]
    text = filter_audit(store)
    parser_line = next(line for line in text.splitlines() if line.startswith("парсер"))
    assert "парсинг" in parser_line and "1 / 0" in parser_line
    python_line = next(line for line in text.splitlines() if line.startswith("python ("))
    assert "питон" in python_line and "пайтон" in python_line
    assert "0 / 1" in python_line


def test_stem_merge_joins_word_forms():
    groups = word_groups(["интеграция", "интеграции", "api"])
    assert groups["интеграция"] == groups["интеграции"]
    assert groups["api"] == ("api",)


def _red_store(rows, dynamic=("изображен",)):
    store = Mock(spec=SeenStorage)
    store.dynamic_green_words.return_value = {}
    store.dynamic_red_words.return_value = dynamic
    store.feedback_since.return_value = [{"title": "FastAPI", "description": "", "verdict": "junk"}]
    store.red_rejections = Mock(return_value=rows)
    return store


def test_red_word_section_counts_kinds_and_recent():
    from datetime import UTC, datetime

    now = datetime(2026, 12, 20, tzinfo=UTC)
    rows = [
        {"word": "изображен", "kind": "title_dynamic", "title": "Обработка изображений", "order_id": "1",
         "rejected_at": "2026-12-19T10:00:00+00:00"},
        {"word": "изображен", "kind": "title_dynamic", "title": "Старое изображение", "order_id": "2",
         "rejected_at": "2026-11-01T10:00:00+00:00"},
        {"word": "php", "kind": "builtin", "title": "Сайт на PHP", "order_id": "3",
         "rejected_at": "2026-12-18T10:00:00+00:00"},
    ]
    store = _red_store(rows, dynamic=("изображен", "текстов"))
    text = filter_audit(store, now=now)
    assert "отказов записано: 3, за 14 дней: 2" in text
    assert "изображен [заголовок]: 2 · 1" in text
    assert "php [встроенное]: 1 · 1" in text
    assert "текстов [заголовок]: 0 · 0" in text


def test_red_section_without_storage_method():
    store = Mock(spec=SeenStorage)
    store.dynamic_green_words.return_value = {}
    store.dynamic_red_words.return_value = ()
    store.feedback_since.return_value = []
    if hasattr(store, "red_rejections"):
        store.red_rejections = Mock(return_value=[])
    assert "пока не записано" in filter_audit(store)
