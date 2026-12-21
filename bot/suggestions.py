"""Owner-confirmed filter proposals. Nothing here changes a threshold by itself."""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta

from bot.config import BUDGET_DROP_RUB, GREEN_SCORE_THRESHOLD, GREEN_WEIGHTS, RED_KEYWORDS
from bot.database import SeenStorage
from bot.kwork_filter import (
    _TOKEN_RE, _normalize, _stem_token, _weight_term_matches, content_stems, decide_card, green_stems, red_stems,
)
from bot.models import OrderCard

WINDOW = timedelta(days=30)
POSITIVE_WINDOW = timedelta(days=180)
STACK_VOTES = 5
MIN_LIFT = 3
BUDGET_VOTES = 3
MIN_WORD = 4
GREEN_VOTES = 4
MIN_PRECISION = 0.30
TECH_WORDS = {
    "aiogram": 3, "fastapi": 3, "webhook": 1, "вебхук": 1, "crm": 1, "amocrm": 1,
    "n8n": 1, "чат-бот": 2, "мини-приложение": 1, "личный кабинет": 1,
    "rag": 2, "langchain": 2, "playwright": 2, "selenium": 2, "beautifulsoup": 2,
    "функция оплаты": 1, "уведомления": 1, "онлайн-запись": 1,
}
STOP_STEMS = content_stems(
    "быть собрать компания шаблон максимально большой примерно именно регулярно каждый договор стать "
    "искать другой далее много необходимость разный интересно предлагаем правки нужно нужен надо сделать "
    "создать разработать разработка написать написание настроить настройка доработка помощь срочно "
    "работа задача проект специалист требуется исправить добавить внедрение сервис сайт сайты сервисы "
    "внести убрать удалить подготовить ведение замена редактор цифровой серия чистка простой готовый "
    "заказ часть вопрос стоимость условия пункт описание пример показать требуется kwork nbsp"
)
# Only merge known variants. Persist actual content_stems tokens, never stem a stem again.
FAMILIES = (
    ("картинк", "картинок"), ("печат", "печать"), ("этикетк", "этикеток"),
    ("звонк", "звонок"), ("разов", "разова"), ("фотограф", "фотографи"),
    ("рисунк", "рисунок"), ("стать", "стат"),
)
FAMILY = {stem: forms for forms in FAMILIES for stem in forms}
STACK_REASONS = {"stack", "profile", "spam"}


def _reasons(vote: dict) -> list[str]:
    return list(vote.get("reasons") or ([vote["reason"]] if vote.get("reason") else []))


def _rated(history: list[dict]) -> list[dict]:
    """«Relevant, but…» is a relevant order with a caveat: it protects words and counts as a positive vote."""
    return [{**vote, "verdict": "relevant"} if vote["verdict"] == "maybe" else vote for vote in history]


def _stamp(now: datetime) -> str:
    current = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    return current.astimezone(UTC).isoformat(timespec="seconds")


def _payload(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def _proposals(storage: SeenStorage, now: datetime) -> list[dict]:
    history = _rated(storage.feedback_since(""))
    since = _stamp(now - WINDOW)
    votes = [v for v in history if v["created_at"] >= since]
    recent = [v for v in history if v["created_at"] >= _stamp(now - POSITIVE_WINDOW)]
    red, green = storage.dynamic_red_words(), storage.dynamic_green_words()
    blocked = set(red)
    for term in (*green, *TECH_WORDS):
        blocked.update(content_stems(term))
    candidates = _stack_proposals(votes, recent, blocked)
    candidates.extend(_green_proposals(recent, red, green))
    forecasts = _forecasts(storage, history, candidates)
    return _budget_proposals(storage, votes) + [p for p in candidates if _key(p) in forecasts]


def refresh_suggestions(storage: SeenStorage, *, now: datetime) -> list[dict]:
    since = _stamp(now - WINDOW)
    proposals = _proposals(storage, now)
    current = {(proposal["kind"], _payload(proposal["payload"])) for proposal in proposals}
    for row in storage.pending_suggestions():
        if (row["kind"], row["payload"]) not in current:
            storage.delete_pending(int(row["id"]))
    created: list[dict] = []
    for proposal in proposals:
        payload = _payload(proposal["payload"])
        if storage.find_suggestion(proposal["kind"], payload, "pending") is not None:
            continue
        if storage.find_suggestion(proposal["kind"], payload, "declined", since) is not None:
            continue
        if storage.find_suggestion(proposal["kind"], payload, "accepted") is not None:
            continue
        suggestion_id = storage.insert_suggestion(
            kind=proposal["kind"],
            payload=payload,
            created_at=_stamp(now),
        )
        created.append({"id": suggestion_id, "kind": proposal["kind"], "payload": proposal["payload"]})
    return created


def _budget_proposals(storage: SeenStorage, votes: list[dict]) -> list[dict]:
    current = storage.budget_override()
    floor = BUDGET_DROP_RUB if current is None else current
    lows = [
        vote
        for vote in votes
        if vote["verdict"] == "junk" and "budget" in _reasons(vote) and vote["price_rub"] is not None
    ]
    orders = {vote["order_id"] for vote in lows}
    if len(orders) < BUDGET_VOTES:
        return []
    proposed = max(int(vote["price_rub"]) for vote in lows)
    if proposed <= floor:
        return []
    return [{"kind": "budget", "payload": {"value": proposed}}]


def _stack_proposals(votes: list[dict], history=None, excluded=()) -> list[dict]:
    blocked = green_stems() | red_stems() | STOP_STEMS | set(excluded)
    checks = votes if history is None else history
    for vote in checks:
        if vote["verdict"] == "relevant":
            blocked |= content_stems(f"{vote['title']}\n{vote['description']}")
    stack, other = Counter(), Counter()
    n_stack = 0
    for vote in votes:  # order_feedback has a unique order_id
        is_stack = vote["verdict"] == "junk" and not STACK_REASONS.isdisjoint(_reasons(vote))
        n_stack += is_stack
        families = {FAMILY.get(s, (s,)) for s in content_stems(vote["title"])}
        (stack if is_stack else other).update(families)
    n_other = len(votes) - n_stack
    proposals = []
    for forms, count in sorted(stack.items()):
        if count < STACK_VOTES or not n_other or not blocked.isdisjoint(forms):
            continue
        if any(len(s) < MIN_WORD or not s.isalpha() for s in forms):
            continue
        # Compare title prevalence with the disjoint control group, not a
        # population that already contains the stack votes.
        if count * n_other < MIN_LIFT * other[forms] * n_stack:
            continue
        payload = {"word": forms[0]}
        if len(forms) > 1:
            payload["forms"] = list(forms)
        proposals.append({"kind": "red_word", "payload": payload})
    return proposals


def _matched_terms(vote: dict, terms) -> list[str]:
    text = _normalize(f"{vote['title']}\n{vote['description']}")
    # Russian phrases must match in order, not merely as a bag of words.
    stems = [_stem_token(token) for token in _TOKEN_RE.findall(text)]
    return [term for term in terms if _weight_term_matches(text, stems, term)]


def _green_proposals(votes: list[dict], red: tuple, green: dict) -> list[dict]:
    terms = [word for word in TECH_WORDS if word not in GREEN_WEIGHTS and word not in green
             and word not in RED_KEYWORDS and content_stems(word).isdisjoint(red)]
    counts = {word: Counter() for word in terms}
    for vote in votes:
        for word in _matched_terms(vote, terms):
            counts[word][vote["verdict"]] += 1
    proposals = []
    for word, matches in counts.items():
        liked = matches["relevant"]
        if liked >= GREEN_VOTES and liked / sum(matches.values()) >= MIN_PRECISION:
            proposals.append({"kind": "green_word", "payload": {"word": word, "weight": TECH_WORDS[word]}})
    return proposals


def _key(proposal: dict) -> tuple[str, str]:
    return proposal["kind"], _payload(proposal["payload"])


def no_gain(newly_accepted: Counter, promoted: Counter) -> bool:
    """A green word that lifts only junk orders on past ratings."""
    lifted_good = newly_accepted["relevant"] + promoted["relevant"]
    return not lifted_good and newly_accepted["junk"] + promoted["junk"] > 0


def _forecasts(storage: SeenStorage, history: list[dict], proposals: list[dict]) -> dict:
    """Replay only possible matches. Keep changing counts out of the proposal identity."""
    red, green = storage.dynamic_red_words(), storage.dynamic_green_words()
    blacklist = storage.blacklist_needles()
    forecasts = {}
    for proposal in proposals:
        kind, payload = proposal["kind"], proposal["payload"]
        word = payload["word"]
        forms = tuple(payload.get("forms", [word]))
        counts = Counter()
        promoted = Counter()
        newly_accepted = Counter()
        matches = Counter()
        for vote in history:
            if kind == "red_word":
                if content_stems(vote["title"]).isdisjoint(forms):
                    continue
            elif not _matched_terms(vote, (word,)):
                continue
            verdict = vote["verdict"]
            matches[verdict] += 1
            card = OrderCard(
                source="kwork_api", external_id=vote["order_id"], title=vote["title"], link="",
                description=vote["description"], price=str(vote["price_rub"] or ""), username=vote["username"],
            )
            before = decide_card(card, extra_red=red, extra_green=green, blacklist_patterns=blacklist)
            after = decide_card(
                card, extra_red=red + forms if kind == "red_word" else red,
                extra_green={**green, word: payload["weight"]} if kind == "green_word" else green,
                blacklist_patterns=blacklist,
            )
            if before.accept and not after.accept:
                counts[verdict] += 1
            if not before.accept and after.accept:
                newly_accepted[verdict] += 1
            if after.accept and before.score < GREEN_SCORE_THRESHOLD <= after.score:
                promoted[verdict] += 1
        if counts["relevant"] or (kind == "red_word" and not counts["junk"]):
            continue
        text = f"Отсеет: мусор — {counts['junk']}, подходящие — {counts['relevant']}."
        if kind == "green_word":
            total = sum(matches.values())
            if not total:
                continue
            text += (
                f" Точность: {matches['relevant']}/{total} ({matches['relevant']/total:.0%})."
                f" Новые отправки: мусор — {newly_accepted['junk']}, подходящие — {newly_accepted['relevant']}."
                f" Достигнут порога: мусор — {promoted['junk']}, подходящие — {promoted['relevant']}."
            )
            if no_gain(newly_accepted, promoted):
                text = f"⚠️ Нет выигрыша: на прошлых оценках поднимает только мусор. {text}"
        forecasts[_key(proposal)] = text
    return forecasts


def apply_suggestion(storage: SeenStorage, suggestion_id: int, *, now: datetime) -> str:
    row = storage.suggestion(suggestion_id)
    if row is None or row["status"] != "pending":
        return "Предложение не найдено."
    payload = json.loads(row["payload"])
    stamp = _stamp(now)
    if row["kind"] == "budget":
        value = int(payload["value"])
        storage.set_budget_override(value, suggestion_id=suggestion_id, applied_at=stamp)
        storage.set_suggestion_status(suggestion_id, "accepted", stamp)
        return f"Применено: порог бюджета {value} ₽."
    if row["kind"] in ("red_word", "green_word"):
        if (row["kind"], row["payload"]) not in {_key(p) for p in _proposals(storage, now)}:
            return "Предложение устарело или небезопасно. Откройте /filters, вкладка «Предложения»."
        word = str(payload["word"])
        if row["kind"] == "green_word":
            storage.add_dynamic_green(word, int(payload["weight"]), suggestion_id=suggestion_id, added_at=stamp)
            label = "зелёный"
        else:
            for form in payload.get("forms", [word]):
                storage.add_dynamic_red(form, suggestion_id=suggestion_id, added_at=stamp)
            label = "красный"
        storage.set_suggestion_status(suggestion_id, "accepted", stamp)
        return f"Применено: в {label} список добавлено «{word}»."
    return "Предложение не найдено."


def decline_suggestion(storage: SeenStorage, suggestion_id: int, *, now: datetime) -> str:
    row = storage.suggestion(suggestion_id)
    if row is None or row["status"] != "pending":
        return "Предложение не найдено."
    storage.set_suggestion_status(suggestion_id, "declined", _stamp(now))
    return "Предложение отклонено."


def suggestion_lines(storage: SeenStorage) -> list[tuple[int, str]]:
    current = storage.budget_override()
    floor = BUDGET_DROP_RUB if current is None else current
    lines = []
    rows = storage.pending_suggestions()
    words = [{"kind": r["kind"], "payload": json.loads(r["payload"])}
             for r in rows if r["kind"] in ("red_word", "green_word")]
    forecasts = _forecasts(storage, _rated(storage.feedback_since("")), words)
    for row in rows:
        payload = json.loads(row["payload"])
        if row["kind"] == "budget":
            text = (
                f"Предложение #{row['id']}: поднять порог бюджета до {payload['value']} ₽. "
                f"Сейчас {floor} ₽. Отсеет: мусор — 0, подходящие — 0 (порог не участвует в отборе)."
            )
        else:
            forecast = forecasts.get((row["kind"], row["payload"]))
            if not forecast:
                continue
            if row["kind"] == "green_word":
                action = f"добавить в зелёный список «{payload['word']}» (+{payload['weight']})"
            else:
                forms = "», «".join(payload.get("forms", [payload["word"]]))
                action = f"добавить в красный список «{forms}» (только заголовок)"
            text = f"Предложение #{row['id']}: {action}. {forecast}"
        lines.append((int(row["id"]), text))
    return lines
