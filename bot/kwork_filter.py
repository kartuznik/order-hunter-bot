from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from functools import lru_cache

from bot.config import (
    GRAY_BUDGET_RUB,
    GRAY_KEYWORDS,
    GRAY_MODULE_COUNT,
    GRAY_STEM_KEYWORDS,
    GREEN_SCORE_THRESHOLD,
    GREEN_WEIGHTS,
    RED_KEYWORDS,
)
from bot.models import OrderCard

GRAY_TITLE_PREFIX = "[⚠️ СЕРЫЙ] "
LOW_SCORE_PREFIX = "[⚠️ НИЗКИЙ СКОР] "

REASON_RED = "blocked_by_red_list"
REASON_BLACKLIST = "blocked_by_blacklist"
REASON_NO_PROFILE = "no_profile_match"
REASON_LOW = "low_score"
REASON_ACCEPT = "accept"
REASON_GRAY = "gray"

_TOKEN_RE = re.compile(r"(?<!\w)[\w]+(?!\w)")
_RU_ENDINGS = (
    "иями",
    "ями",
    "ами",
    "ого",
    "ему",
    "ыми",
    "ими",
    "ией",
    "иях",
    "ах",
    "ях",
    "ов",
    "ев",
    "ей",
    "ой",
    "ом",
    "ам",
    "ми",
    "ый",
    "ий",
    "ые",
    "ое",
    "а",
    "я",
    "ы",
    "и",
    "е",
    "у",
    "ю",
    "о",
)
_DAY = r"д(?:ень|ня|ней)"
_DEADLINE_RES = (
    re.compile(rf"\bза\s+(\d+)\s+{_DAY}\b"),
    re.compile(rf"\bсрок\w*\s*[:\-]?\s*(\d+)\s+{_DAY}\b"),
    re.compile(r"\bдедлайн\w*\s*[:\-]?\s*(\d+)"),
    re.compile(r"\bdeadline\s*[:\-]?\s*(\d+)"),
)
_MODULE_RE = re.compile(r"\b(\d+)\s+(?:модул|страниц|экран)")
_REMOTE_RE = re.compile(r"\bremote\b|(?<!\w)удален")


_TELEGRAM_FAMILY = frozenset({"telegram", "телеграм", "телеграмм", "телега", "тг"})


@dataclass(slots=True)
class FilterDecision:
    accept: bool
    reason: str
    gray: bool = False
    score: int = 0
    matched_red: str = ""
    matched_green: str = ""


def title_hash(title: str) -> str:
    normalized = " ".join(_normalize(title).split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def parse_budget_rub(price: str) -> int | None:
    compact = _normalize(price).replace(" ", "").replace("\u00a0", "")
    if compact in {"", "-"}:
        return None
    match = re.search(r"\d+", compact)
    if match is None:
        return None
    return int(match.group(0))


def username_blocked(username: str, patterns: tuple[str, ...]) -> str | None:
    haystack = username.casefold()
    if not haystack:
        return None
    for pattern in patterns:
        needle = pattern.strip().casefold()
        if needle and needle in haystack:
            return pattern
    return None


def content_stems(text: str) -> set[str]:
    return {_stem_token(token) for token in _TOKEN_RE.findall(_normalize(text))}


def green_stems() -> frozenset[str]:
    stems: set[str] = set()
    for term in GREEN_WEIGHTS:
        stems.update(content_stems(term))
    return frozenset(stems)


def red_stems() -> frozenset[str]:
    stems: set[str] = set()
    for term in RED_KEYWORDS:
        stems.update(content_stems(term))
    return frozenset(stems)


def deadline_days(title: str, description: str) -> int | None:
    return _deadline_days(_normalize(f"{title}\n{description}"))


def decide_card(
    card: OrderCard,
    *,
    title_repeat: bool = False,
    blacklist_patterns: tuple[str, ...] = (),
    score_penalty: int = 0,
    extra_red: tuple[str, ...] = (),
    extra_green: dict[str, int] | None = None,
    budget_drop_rub: int | None = None,
) -> FilterDecision:
    del title_repeat, score_penalty, budget_drop_rub
    blocked = username_blocked(card.username, blacklist_patterns)
    if blocked is not None:
        return FilterDecision(False, REASON_BLACKLIST, matched_red=blocked)

    text = _normalize(f"{card.title}\n{card.description}")
    hits = _green_hits(card.title, card.description, extra_green)
    score = sum(weight for _, weight in hits)
    matched_green = ", ".join(term for term, _ in hits)
    # Dynamic entries are already stems. Stemming twice changes e.g. «текстов» to «текст».
    title_stems = content_stems(card.title) if extra_red else set()
    matched_red = next((s for s in extra_red if s in title_stems), None) or _matched_red(text)

    def decision(accept: bool, reason: str, *, gray: bool = False, red: str = "") -> FilterDecision:
        return FilterDecision(
            accept,
            reason,
            gray=gray,
            score=score,
            matched_red=red,
            matched_green=matched_green,
        )

    if matched_red is not None:
        return decision(False, REASON_RED, red=matched_red)
    if score <= 0:
        return decision(False, REASON_NO_PROFILE)
    if score < GREEN_SCORE_THRESHOLD:
        return decision(True, REASON_LOW)
    budget = parse_budget_rub(card.price)
    if _is_gray(text, budget=budget, modules=_module_count(text)):
        return decision(True, REASON_GRAY, gray=True)
    return decision(True, REASON_ACCEPT)


def calculate_green_score(title: str, description: str) -> int:
    return sum(weight for _, weight in _green_hits(title, description))


def _green_hits(title: str, description: str, extra_green: dict[str, int] | None = None) -> list[tuple[str, int]]:
    text = _normalize(f"{title}\n{description}")
    stems = [_stem_token(token) for token in _TOKEN_RE.findall(text)]
    hits: list[tuple[str, int]] = []
    family_counted = False
    weights = {**extra_green, **GREEN_WEIGHTS} if extra_green else GREEN_WEIGHTS
    for term, weight in weights.items():
        if not _weight_term_matches(text, stems, term):
            continue
        if term in _TELEGRAM_FAMILY:
            if family_counted:
                continue
            family_counted = True
        hits.append((term, weight))
    return hits


def _normalize(value: str) -> str:
    return value.lower().replace("ё", "е")


def _stem_token(token: str) -> str:
    if not _has_cyrillic(token):
        return token
    for ending in _RU_ENDINGS:
        if len(token) > len(ending) + 2 and token.endswith(ending):
            return token[: -len(ending)]
    return token


def _has_cyrillic(value: str) -> bool:
    return any("а" <= ch <= "я" for ch in value)


def _weight_term_matches(text: str, stems: list[str], term: str) -> bool:
    parts = [part for part in re.split(r"[^\w]+", _normalize(term).strip()) if part]
    if not parts or any(not _has_cyrillic(part) for part in parts):
        return _has(text, term)
    wanted = [_stem_token(part) for part in parts]
    width = len(wanted)
    return any(stems[index : index + width] == wanted for index in range(len(stems) - width + 1))


def _matched_red(text: str) -> str | None:
    stems = [_stem_token(token) for token in _TOKEN_RE.findall(text)]
    for term in RED_KEYWORDS:
        if _weight_term_matches(text, stems, term):
            return term
    if _has(text, "москва") and _REMOTE_RE.search(text) is None:
        return "москва"
    if _has(text, "санкт-петербург") and _REMOTE_RE.search(text) is None:
        return "санкт-петербург"
    return None


def _has_green_core(text: str) -> bool:
    stems = [_stem_token(token) for token in _TOKEN_RE.findall(text)]
    return any(
        weight >= 3 and _weight_term_matches(text, stems, term)
        for term, weight in GREEN_WEIGHTS.items()
    )


def _is_gray(text: str, *, budget: int | None, modules: int | None) -> bool:
    if _has_any(text, GRAY_KEYWORDS):
        return True
    stems = [_stem_token(token) for token in _TOKEN_RE.findall(text)]
    if any(_weight_term_matches(text, stems, term) for term in GRAY_STEM_KEYWORDS):
        return True
    if _has(text, "claude") and _has(text, "python"):
        return True
    if budget is not None and budget < GRAY_BUDGET_RUB and _has_green_core(text):
        return True
    return budget is None and modules is not None and modules > GRAY_MODULE_COUNT


def _deadline_days(text: str) -> int | None:
    found = [int(match.group(1)) for pattern in _DEADLINE_RES for match in pattern.finditer(text)]
    if not found:
        return None
    return min(found)


def _module_count(text: str) -> int | None:
    found = [int(match.group(1)) for match in _MODULE_RE.finditer(text)]
    if not found:
        return None
    return max(found)


def _has_any(text: str, terms: tuple[str, ...]) -> bool:
    return any(_has(text, term) for term in terms)


def _has(text: str, term: str) -> bool:
    return _pattern(term).search(text) is not None


@lru_cache(maxsize=256)
def _pattern(term: str) -> re.Pattern[str]:
    normalized = _normalize(term).strip()
    body = re.escape(normalized).replace(r"\ ", r"\s+")
    start = r"\b" if normalized[:1].isalnum() else r"(?<!\w)"
    if len(normalized) <= 3 and normalized[:1].isalnum():
        start = r"(?<!\.)" + start
    end = r"\b" if normalized[-1:].isalnum() else r"(?!\w)"
    return re.compile(start + body + end)
