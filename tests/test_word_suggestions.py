import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from bot.database import SeenStorage
from bot.suggestions import apply_suggestion, refresh_suggestions, suggestion_lines


class WordSuggestions(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SeenStorage(Path(tmp.name) / "votes.db")
        self.now = datetime(2026, 12, 20, tzinfo=UTC)
        self.index = 0

    def vote(self, title, reason="stack", description="", age=0):
        self.index += 1
        self.store.save_feedback(
            order_id=str(self.index), title=title, description=description, user_id=None, username="",
            price_rub=9000, reason=reason, verdict="relevant" if reason is None else "junk",
            created_at=(self.now - timedelta(days=age)).isoformat(timespec="seconds"),
        )

    def red_votes(self):
        self.vote("Python", "customer")
        for i in range(5):
            word = "картинки" if i % 2 else "картинок"
            self.vote(f"Собрать {word} Python", description="Керамика")

    def test_only_titles_merge_forms_ignore_stopwords_and_confirm(self):
        self.red_votes()
        created, = refresh_suggestions(self.store, now=self.now)
        self.assertEqual(created["payload"]["forms"], ["картинк", "картинок"])
        self.assertIn("мусор — 5, подходящие — 0", suggestion_lines(self.store)[0][1])
        self.assertFalse(self.store.dynamic_red_words())
        apply_suggestion(self.store, created["id"], now=self.now)
        self.assertEqual(set(self.store.dynamic_red_words()), {"картинк", "картинок"})
        self.assertFalse(refresh_suggestions(self.store, now=self.now))

    def test_stale_positive_in_description_vetoes_before_apply(self):
        self.red_votes()
        created, = refresh_suggestions(self.store, now=self.now)
        self.vote("Python", None, description="картинок", age=160)
        self.assertIn("устарело", apply_suggestion(self.store, created["id"], now=self.now))
        self.assertFalse(self.store.dynamic_red_words())
        refresh_suggestions(self.store, now=self.now)
        self.assertFalse(self.store.pending_suggestions())

    def test_even_older_title_collision_hidden_and_not_applied(self):
        self.red_votes()
        created, = refresh_suggestions(self.store, now=self.now)
        self.vote("Картинки Python", None, age=200)
        self.assertFalse(suggestion_lines(self.store))
        self.assertIn("устарело", apply_suggestion(self.store, created["id"], now=self.now))
        self.assertFalse(self.store.dynamic_red_words())

    def test_insufficient_lift(self):
        self.red_votes()
        self.vote("Python картинки", "customer")
        self.assertFalse(refresh_suggestions(self.store, now=self.now))

    def test_green_precision_threshold_delta_and_confirmation(self):
        for _ in range(4):
            self.vote("Бот для личного кабинета", None)
        self.vote("Бот: личный кабинет", "budget")
        created, = refresh_suggestions(self.store, now=self.now)
        self.assertEqual(created["payload"]["word"], "личный кабинет")
        line = suggestion_lines(self.store)[0][1]
        self.assertIn("4/5 (80%)", line)
        self.assertIn("Достигнут порога: мусор — 1, подходящие — 4", line)
        self.assertFalse(self.store.dynamic_green_words())
        apply_suggestion(self.store, created["id"], now=self.now)
        self.assertEqual(self.store.dynamic_green_words(), {"личный кабинет": 1})
        self.assertFalse(refresh_suggestions(self.store, now=self.now))

    def test_no_conflicting_or_builtin_green(self):
        for _ in range(5):
            self.vote("aiogram fastapi n8n чат-бот webhook вебхук мини-приложение", None)
        created = refresh_suggestions(self.store, now=self.now)
        # n8n left the red list, so it is the only non-builtin, non-red candidate here.
        self.assertEqual([item["payload"]["word"] for item in created], ["n8n"])

    def test_green_that_lifts_only_junk_is_marked_not_hidden(self):
        for _ in range(4):
            self.vote("Python бот crm", None)
        self.vote("Таблица crm", "stack")
        created, = refresh_suggestions(self.store, now=self.now)
        self.assertEqual(created["payload"]["word"], "crm")
        line = suggestion_lines(self.store)[0][1]
        self.assertTrue(line.split(": ", 1)[1].startswith("добавить"))
        self.assertIn("⚠️ Нет выигрыша", line)
        self.assertIn("Новые отправки: мусор — 1, подходящие — 0", line)

    def test_green_with_real_gain_has_no_warning(self):
        for _ in range(4):
            self.vote("Бот для личного кабинета", None)
        refresh_suggestions(self.store, now=self.now)
        self.assertNotIn("Нет выигрыша", suggestion_lines(self.store)[0][1])

    def test_budget_is_inert(self):
        for _ in range(3):
            self.vote("Python", "budget")
        refresh_suggestions(self.store, now=self.now)
        self.assertIn("мусор — 0, подходящие — 0", suggestion_lines(self.store)[0][1])
