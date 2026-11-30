"""Find the online seat-map link for an event in the Mogilev drama theatre.

The old Megamag page lists sessions; each session opens a public widget with
an interactive hall map where occupied seats are shown immediately.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from urllib.parse import urljoin

import aiohttp
from bs4 import BeautifulSoup

from models import MSK

MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
    "январь": 1, "февраль": 2, "март": 3, "апрель": 4, "июнь": 6,
    "июль": 7, "август": 8, "сентябрь": 9, "октябрь": 10, "ноябрь": 11, "декабрь": 12,
}

log = logging.getLogger(__name__)

URL = "https://old.megamag.by/index.php?cPath=198213"

BOILERPLATE = {
    "гастрол", "гастроли", "спектакл", "спектакли", "музыкальн", "музыкальная",
    "театр", "оперетт", "петербургск", "комеди", "комедия", "постановк",
    "премьер", "сказка", "сказки", "концерт", "выставк", "фестивал",
    "мероприят", "новогодн", "представлен", "драматическ",
}


def title_words(title: str) -> set[str]:
    text = re.sub(r"[^a-zа-яё0-9\s]+", " ", title.lower().replace("ё", "е"))
    return {w for w in text.split() if len(w) >= 4 and w not in BOILERPLATE}


def parse_seance_date(label: str) -> date | None:
    m = re.search(r"(\d{1,2})\s+([а-яё]+)", (label or "").lower())
    if not m:
        return None
    month = MONTHS.get(m.group(2))
    if not month:
        return None
    today = datetime.now(MSK).date()
    year = today.year + (1 if month < today.month - 6 else 0)
    try:
        return date(year, month, int(m.group(1)))
    except ValueError:
        return None


def bookable_seances(seances: list[dict]) -> list[dict]:
    """Online booking closes 24h before the show; keep dates at least 2 days ahead."""
    limit = datetime.now(MSK).date() + timedelta(days=1)
    out: list[dict] = []
    for s in seances:
        d = parse_seance_date(s.get("date", ""))
        if d and d > limit:
            out.append(s)
    return out


class SeatsParser:
    name = "megamag.by"

    async def collect(self, session: aiohttp.ClientSession) -> dict[str, list[dict[str, str]]]:
        try:
            async with session.get(
                URL, headers={"User-Agent": "Mozilla/5.0"},
                timeout=aiohttp.ClientTimeout(total=25),
            ) as r:
                r.raise_for_status()
                soup = BeautifulSoup(await r.text(encoding="utf-8", errors="replace"), "html.parser")
        except Exception as exc:
            log.warning("Не получили афишу Megamag: %s", exc)
            return {}

        current = ""
        result: dict[str, list[dict[str, str]]] = {}
        for anchor in soup.find_all("a"):
            cls = " ".join(anchor.parent.get("class", [])) if anchor.parent else ""
            text = anchor.get_text(" ", strip=True)
            if "eventsHeading" in cls and text and "[Подробнее]" not in text:
                current = text
            href = anchor.get("href") or ""
            if "seance.php" in href and current:
                seance_id = re.search(r"id=(\d+)", href)
                clean = (
                    f"https://old.megamag.by/seance.php?id={seance_id.group(1)}"
                    if seance_id else urljoin(URL, href)
                )
                row = anchor.find_parent("tr")
                row_text = row.get_text(" ", strip=True) if row else ""
                m = re.search(r"(\d{1,2})\s+([А-Яа-яё]+)", row_text)
                label = f"{m.group(1)} {m.group(2)}" if m else ""
                result.setdefault(current, []).append({
                    "date": label, "time": text, "url": clean,
                })

        log.info("megamag.by: найдено %s событий со схемами зала", len(result))
        return result

    @staticmethod
    def match(title: str, maps: dict[str, list[dict[str, str]]]) -> list[dict[str, str]] | None:
        words = title_words(title)
        if not words:
            return None
        best: tuple[int, list[dict[str, str]]] | None = None
        for name, links in maps.items():
            common = words & title_words(name)
            if not links or not (len(common) >= 2 or max(map(len, common), default=0) >= 5):
                continue
            score = len(common) * 10 + max(map(len, common))
            if best is None or score > best[0]:
                best = (score, links)
        return best[1] if best else None
