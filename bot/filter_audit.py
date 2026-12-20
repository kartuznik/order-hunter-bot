"""Read-only replay of green matches on rated orders and of red-word rejections."""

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
PAGE = 30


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


def red_audit(storage: SeenStorage, page: int = 1, *, now: datetime | None = None) -> str:
    rows = _red_rejections(storage)
    since = _stamp((now or datetime.now(UTC)) - RED_RECENT)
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
        return "Отказов по красным словам пока не записано."
    words = sorted(total, key=lambda w: (-total[w], -recent[w], w))
    pages = (len(words) + PAGE - 1) // PAGE
    if not 1 <= page <= pages:
        return f"Страница от 1 до {pages}: /filter_audit red 1"
    lines = [
        f"Красные слова • отказов записано: {len(rows)}, за 14 дней: {sum(recent.values())}.",
        "Слово [вид]: всего · за 14 дней",
    ]
    for word in words[PAGE * (page - 1) : PAGE * page]:
        kind = RED_KINDS.get(kinds.get(word, ""), kinds.get(word) or "?")
        lines.append(f"{word} [{kind}]: {total[word]} · {recent[word]}")
    lines.append(f"Стр. {page}/{pages}. Заголовки: /filter_audit слово")
    if page < pages:
        lines.append(f"Далее: /filter_audit red {page + 1}")
    return "\n".join(lines)


def _red_detail(storage: SeenStorage, argument: str) -> str | None:
    wanted = argument.casefold()
    rows = [row for row in _red_rejections(storage) if str(row["word"]).casefold() == wanted]
    known = {str(word).casefold() for word in _rows(storage.dynamic_red_words())}
    if not rows and wanted not in known:
        return None
    rows.sort(key=lambda row: str(row.get("rejected_at") or ""), reverse=True)
    kind = RED_KINDS.get(str(rows[0].get("kind") or ""), "?") if rows else RED_KINDS["title_dynamic"]
    lines = [f"Красное «{argument}» [{kind}]: отказов {len(rows)}. Последние до 15:"]
    lines.extend(
        f"⛔ {str(row.get('rejected_at') or '')[:10]} {' '.join(str(row.get('title') or '').split())[:100]}"
        for row in rows[:15]
    )
    return "\n".join(lines)


def filter_audit(storage: SeenStorage, argument: str = "", *, now: datetime | None = None) -> str:
    parts = argument.split()
    if parts and parts[0].casefold() in {"red", "красные"}:
        number = parts[1] if len(parts) > 1 else "1"
        return red_audit(storage, int(number) if number.isdecimal() and len(number) <= 5 else 0, now=now)

    extra = storage.dynamic_green_words()
    groups = word_groups([*GREEN_WEIGHTS, *extra])
    counts = {members: Counter() for members in groups.values()}
    unique = defaultdict(list)
    votes = storage.feedback_since("")
    missing = 0
    for vote in votes:
        hits = {groups[word] for word, _ in _green_hits(vote["title"], vote["description"], extra_green=extra)}
        if not hits:
            missing += 1
        for members in hits:
            counts[members][vote["verdict"]] += 1
            if len(hits) == 1:
                mark = "👍" if vote["verdict"] == "relevant" else "👎"
                unique[members].append(f"{mark} {' '.join(vote['title'].split())[:100]}")

    keys = sorted(counts, key=lambda m: (-sum(counts[m].values()), m[0]))
    if argument and not argument.isdecimal():
        term = next((groups[w] for w in groups if w.casefold() == argument.casefold()), None)
        if term is None:
            red = _red_detail(storage, argument.strip())
            if red is not None:
                return red
            return "Слова нет в зелёном списке и среди красных отказов. Список: /filter_audit"
        if not votes:
            return "Пока нет оценённых заказов."
        rows = unique[term]
        return "\n".join([f"Только «{_label(term)}»: {len(rows)}. Последние до 15:", *rows[-15:][::-1]])

    if not votes:
        return "Пока нет оценённых заказов. Красные слова: /filter_audit red"
    page = int(argument) if argument and len(argument) <= 5 else 1
    pages = (len(keys) + PAGE - 1) // PAGE
    if not 1 <= page <= pages:
        return f"Страница от 1 до {pages}: /filter_audit 1"
    red_rows = _red_rejections(storage)
    lines = [
        f"Зелёные слова сейчас • {len(votes)} оценённых заказов за всё время. Без совпадений: {missing}.",
        "Синонимы и формы считаются одной группой.",
        "Слово (синонимы): 👍 / 👎 · доля 👍 · единственное зелёное совпадение",
    ]
    for members in keys[PAGE * (page - 1) : PAGE * page]:
        good, junk = counts[members]["relevant"], counts[members]["junk"]
        rate = f"{good / (good + junk):.0%}" if good + junk else "—"
        lines.append(f"{_label(members)}: {good} / {junk} · {rate} · {len(unique[members])}")
    lines.append(f"Стр. {page}/{pages}. Заголовки: /filter_audit слово")
    if page < pages:
        lines.append(f"Далее: /filter_audit {page + 1}")
    lines.append(f"Красные слова (отказов записано: {len(red_rows)}): /filter_audit red")
    return "\n".join(lines)
