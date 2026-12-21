"""Read-only replay of green matches on rated orders and of red-word rejections.

Shown as the «🔎 Аудит» tab of /stats. The whole list is returned; the tab trims long text.
"""

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

from bot.config import GREEN_WEIGHTS
from bot.database import SeenStorage
from bot.kwork_filter import _green_hits, content_stems

# Variants of one meaning. A word found by any member is not "unique" to another member.
SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("telegram", "телеграм", "телеграмм", "телега", "тг"),
    ("бот", "bot", "чат-бот", "чатбот", "автобот", "телеграм-бот"),
    ("парсинг", "парсер", "скрапинг", "скрейпинг", "scraping", "crawler", "краулер"),
    ("ии", "ai", "нейросеть", "gpt", "chatgpt", "openai", "llm"),
    ("webhook", "вебхук"),
    ("python", "питон", "пайтон"),
    ("админка", "админ панель", "панель управления"),
    ("backend", "бэкенд", "бекенд"),
    ("postgresql", "postgres"),
    ("docker", "docker-compose"),
    ("deploy", "деплой"),
    ("yookassa", "юкасса"),
    ("автоматизация", "автоматизировать"),
)
RED_RECENT = timedelta(days=14)
RED_KINDS = {"title_dynamic": "заголовок", "builtin": "встроенное"}


def word_groups(words) -> dict[str, tuple[str, ...]]:
    """Map every word to its group: explicit synonyms, then words with equal content stems."""
    words = list(dict.fromkeys(words))
    parent = {word: word for word in words}

    def root(word: str) -> str:
        while parent[word] != word:
            word = parent[word]
        return word

    def join(a: str, b: str) -> None:
        ra, rb = root(a), root(b)
        if ra != rb:
            parent[rb] = ra

    for group in SYNONYM_GROUPS:
        present = [word for word in group if word in parent]
        for word in present[1:]:
            join(present[0], word)
    by_stems: dict[frozenset, str] = {}
    for word in words:
        key = frozenset(content_stems(word))
        if key in by_stems:
            join(by_stems[key], word)
        else:
            by_stems[key] = word
    members = defaultdict(list)
    for word in words:
        members[root(word)].append(word)
    return {word: tuple(members[root(word)]) for word in words}


def _label(members: tuple[str, ...]) -> str:
    if len(members) == 1:
        return members[0]
    return f"{members[0]} ({', '.join(members[1:])})"


def _rows(value) -> list:
    return value if isinstance(value, (list, tuple)) else []


def _red_rejections(storage: SeenStorage) -> list[dict]:
    method = getattr(storage, "red_rejections", None)
    if method is None:
        return []
    try:
        return [row for row in _rows(method("")) if isinstance(row, dict) and row.get("word")]
    except Exception:
        return []


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _green_lines(storage: SeenStorage) -> list[str]:
    extra = storage.dynamic_green_words()
    groups = word_groups([*GREEN_WEIGHTS, *extra])
    counts = {members: Counter() for members in groups.values()}
    votes = storage.feedback_since("")
    if not votes:
        return ["Зелёные слова: пока нет оценённых заказов."]
    missing = 0
    for vote in votes:
        hits = {groups[word] for word, _ in _green_hits(vote["title"], vote["description"], extra_green=extra)}
        if not hits:
            missing += 1
        for members in hits:
            counts[members]["relevant" if vote["verdict"] == "maybe" else vote["verdict"]] += 1
    keys = sorted(counts, key=lambda m: (-sum(counts[m].values()), m[0]))
    lines = [
        f"Зелёные слова сейчас • {len(votes)} оценённых заказов за всё время. Без совпадений: {missing}.",
        "Синонимы и формы считаются одной группой.",
        "Слово (синонимы): 👍 / 👎 · доля 👍",
    ]
    for members in keys:
        good, junk = counts[members]["relevant"], counts[members]["junk"]
        rate = f"{good / (good + junk):.0%}" if good + junk else "—"
        lines.append(f"{_label(members)}: {good} / {junk} · {rate}")
    return lines


def _red_lines(storage: SeenStorage, now: datetime) -> list[str]:
    rows = _red_rejections(storage)
    since = _stamp(now - RED_RECENT)
    total, recent, kinds = Counter(), Counter(), {}
    for row in rows:
        word = str(row["word"])
        total[word] += 1
        recent[word] += str(row.get("rejected_at") or "") >= since
        kinds.setdefault(word, str(row.get("kind") or ""))
    for word in _rows(storage.dynamic_red_words()):
        total.setdefault(str(word), 0)
        kinds.setdefault(str(word), "title_dynamic")
    if not total:
        return ["Отказов по красным словам пока не записано."]
    words = sorted(total, key=lambda w: (-total[w], -recent[w], w))
    lines = [
        f"Красные слова • отказов записано: {len(rows)}, за 14 дней: {sum(recent.values())}.",
        "Слово [вид]: всего · за 14 дней",
    ]
    for word in words:
        kind = RED_KINDS.get(kinds.get(word, ""), kinds.get(word) or "?")
        lines.append(f"{word} [{kind}]: {total[word]} · {recent[word]}")
    return lines


def filter_audit(storage: SeenStorage, *, now: datetime | None = None) -> str:
    moment = now or datetime.now(UTC)
    return "\n".join([*_green_lines(storage), "", *_red_lines(storage, moment)])
