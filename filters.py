"""Keyword watchlist and ticket-availability heuristics."""
from __future__ import annotations

from models import Event

STATUS_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("🔴 распродано / аншлаг", ("распродано", "билетов нет", "аншлаг", "нет свободных мест")),
    ("🟠 осталось мало билетов", ("осталось мало", "мало билетов", "последние билеты", "заканчиваются")),
    ("🟢 продажа открыта", ("продажа открыта", "билеты в наличии", "открыта продажа", "купить онлайн")),
]


def detect_status(text: str) -> str:
    low = text.lower()
    for label, needles in STATUS_PATTERNS:
        if any(n in low for n in needles):
            return label
    return "⚪️ уточняйте в кассе"


def match_keywords(event: Event, hot: list[str], watch: list[str]) -> tuple[bool, list[str]]:
    """Return (is_hot, matched_keywords). Empty matches => not interesting.

    Hot words are matched only against the *title*, category and venue: a long
    description can mention "фестиваль" or "премьера" in passing and would
    otherwise turn every exhibition into a false alarm. "Чайка" is the one
    exception — it is worth catching even if it appears only in the text.
    """
    headline = " ".join([
        event.title,
        event.category,
        *(s.venue for s in event.sessions),
    ]).lower()
    hot_hits = [w for w in hot if w and w in headline]
    if not hot_hits:
        description = event.description.lower()
        hot_hits = [w for w in hot if w == "чайка" and w in description]
    if hot_hits:
        # "гастрол" и "гастро" совпадают с одним и тем же словом — оставляем длинное.
        unique: list[str] = []
        for word in sorted(hot_hits, key=len, reverse=True):
            if not any(word in kept for kept in unique):
                unique.append(word)
        return True, unique

    watch_hits = [w for w in watch if w and w in event.searchable_text()]
    return False, watch_hits
