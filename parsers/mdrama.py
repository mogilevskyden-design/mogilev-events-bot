"""Official Mogilev Drama Theatre schedule, posters and hall names.

The calendar page embeds the full schedule as JSON inside
``var EventsSchedule_N = {...}``.  That JSON is far more reliable than the old
WP REST endpoint (which times out) and gives exact dates, times, halls, posters
and permalinks.  A separate repertoire page supplies posters for productions
whose dates come from the Megamag seat list.
"""
from __future__ import annotations

import asyncio
import html as html_mod
import json
import logging
import re
from datetime import date, datetime, timedelta

import aiohttp
from bs4 import BeautifulSoup

from models import MSK, Event, Session
from .mogilev_in import MONTHS
from .seats import title_words

log = logging.getLogger(__name__)

BASE = "https://mdrama.by"
CALENDAR = f"{BASE}/calendar/"
REPERTOIRE = f"{BASE}/repertuar/"
VENUE = "Могилёвский драмтеатр"

SCHEDULE_RE = re.compile(r"var EventsSchedule_\d+\s*=\s*(\{.*?\});\s*\n", re.S)
AGE_RE = re.compile(r"\s*\d{1,2}\+$")


def clean_title(title: str) -> str:
    """Drop the age marker ("16+") and tidy whitespace from a list title."""
    title = re.sub(r"\s+", " ", title or "").strip()
    return AGE_RE.sub("", title).strip()


class MdramaParser:
    name = "mdrama.by"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36",
    }

    def __init__(self, lookahead_days: int = 60):
        self.lookahead_days = lookahead_days
        self.posters: dict[str, str] = {}

    async def _get(self, session: aiohttp.ClientSession, url: str) -> str:
        last: Exception | None = None
        for attempt in range(3):
            try:
                async with session.get(
                    url, headers=self.headers,
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as r:
                    r.raise_for_status()
                    return await r.text(encoding="utf-8", errors="replace")
            except Exception as exc:
                last = exc
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
        log.warning("mdrama.by недоступен (%s): %s", url, last)
        return ""

    async def collect(self, session: aiohttp.ClientSession) -> list[Event]:
        calendar_text, repertoire_text = await asyncio.gather(
            self._get(session, CALENDAR),
            self._get(session, REPERTOIRE),
        )
        if repertoire_text:
            self.posters = self._posters_from_html(repertoire_text)
        if not calendar_text:
            return []

        data = self._schedule(calendar_text)
        if not isinstance(data, dict):
            log.warning("mdrama.by: не нашли расписание в календаре")
            return []

        feed = data.get("feed")
        if not isinstance(feed, list):
            return []

        today = datetime.now(MSK).date()
        limit = today + timedelta(days=self.lookahead_days)
        groups: dict[tuple[str, str], list[tuple[datetime, dict]]] = {}
        for item in feed:
            if not isinstance(item, dict) or not item.get("visible", True):
                continue
            title = clean_title(BeautifulSoup(
                str(item.get("title") or ""), "html.parser").get_text(" ", strip=True))
            start = self._start(item.get("start"))
            if not title or start is None:
                continue
            day = start.date()
            if not (today <= day <= limit):
                continue
            room = self._room(item)
            groups.setdefault((title.lower(), room), []).append((start, item))

        out: list[Event] = []
        for (_key, room), items in groups.items():
            first = items[0][1]
            title = clean_title(BeautifulSoup(
                str(first.get("title") or ""), "html.parser").get_text(" ", strip=True))
            sessions_by_day: dict[date, Session] = {}
            for start, _item in items:
                day = start.date()
                session = sessions_by_day.get(day)
                if session is None:
                    session = Session(
                        date_label=f"{day.day} {MONTHS[day.month]}",
                        date=day,
                        venue=f"Драмтеатр · {room}" if room else VENUE,
                    )
                    sessions_by_day[day] = session
                hhmm = start.strftime("%H:%M")
                if hhmm not in session.times:
                    session.times.append(hhmm)

            sessions = sorted(sessions_by_day.values(), key=lambda s: s.date or date.max)
            for session in sessions:
                session.times.sort()

            description = self._excerpt(first)
            price = self._price(description)
            for session in sessions:
                session.price = price

            image = first.get("thumbnail") or self.poster_for(title)
            link = first.get("permalink") or f"{BASE}/calendar/"
            out.append(Event(
                source=self.name,
                event_id=str(first.get("id") or re.sub(r"\W+", "_", title)[:40]),
                title=title,
                category="🎭 Спектакли",
                url=link,
                image_url=image,
                sessions=sessions,
                description=description[:1500],
                ticket_url=None,
            ))

        log.info("mdrama.by: собрано %s спектаклей, %s постеров",
                 len(out), len(self.posters))
        return out

    @staticmethod
    def _schedule(text: str) -> dict | None:
        match = SCHEDULE_RE.search(text)
        if not match:
            return None
        try:
            data = json.loads(match.group(1))
        except Exception as exc:
            log.warning("mdrama.by: битое расписание: %s", exc)
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _start(value) -> datetime | None:
        if not value:
            return None
        try:
            # The calendar stores local wall time with a +00:00 offset.  Keep the
            # time as-is (18:30 show stays 18:30) instead of shifting a timezone.
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None

    @staticmethod
    def _room(item: dict) -> str:
        rooms = (item.get("terms") or {}).get("wcs_room") or []
        if rooms and isinstance(rooms[0], dict):
            return str(rooms[0].get("name") or "").strip()
        return ""

    @staticmethod
    def _excerpt(item: dict) -> str:
        raw = item.get("excerpt") or ""
        text = BeautifulSoup(str(raw), "html.parser").get_text(" ", strip=True)
        return re.sub(r"\s+", " ", html_mod.unescape(text)).strip()

    def _posters_from_html(self, text: str) -> dict[str, str]:
        posters: dict[str, str] = {}
        soup = BeautifulSoup(text, "html.parser")
        for img in soup.find_all("img"):
            alt = (img.get("alt") or "").strip()
            src = img.get("src") or ""
            if not alt or "wp-content/uploads" not in src:
                continue
            low = alt.lower()
            if any(bad in low for bad in ("logo", "иконка", "герб", "modt")):
                continue
            key = re.sub(r"[^\w\s\-.,!?]+", "", alt).strip()
            if len(key) < 3:
                continue
            posters.setdefault(key, src)
        return posters

    def poster_for(self, title: str) -> str | None:
        """Best repertoire poster for a title (used for Megamag-only dates)."""
        words = title_words(title)
        if not words:
            key = re.sub(r"[^\w\s\-.,!?]+", "", title).strip().lower()
            for name, url in self.posters.items():
                if name.lower() == key:
                    return url
            return None
        best: tuple[int, str] | None = None
        for name, url in self.posters.items():
            common = words & title_words(name)
            if not common:
                continue
            score = len(common) * 10 + max(map(len, common))
            if score < 15:
                continue
            if best is None or score > best[0]:
                best = (score, url)
        return best[1] if best else None

    @staticmethod
    def _price(text: str) -> str:
        """Pull a price out of an announcement; fall back to the box office phone."""
        m = re.search(
            r"(?:билеты?|стоимость|цена|вход)[^.\n]{0,80}?от\s+(\d+(?:[.,]\d+)?)\s*(BYN|руб\.?|р\.)?",
            text, re.I,
        )
        if m:
            return f"от {m.group(1)} {m.group(2) or 'BYN'}"

        # "Цена билета: 22р./20р." and similar slash ranges.
        m = re.search(r"цена[^:\n]{0,20}:\s*([\d.,/\sрубBYNр]+)", text, re.I)
        if m:
            nums = re.findall(r"\d+(?:[.,]\d+)?", m.group(1))
            unit = "р." if "р" in m.group(1).lower() else ("BYN" if "BYN" in m.group(1).upper() else "р.")
            if nums:
                if len(nums) > 1:
                    return f"{min(nums)}–{max(nums)} {unit}"
                return f"{nums[0]} {unit}"

        m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:BYN|руб\.?|р\.)", text, re.I)
        if m:
            return f"от {m.group(1)} р."

        phone = re.search(r"\+?375[\s()\d-]{9,18}", text)
        if phone:
            return "цена в кассе: " + re.sub(r"\s+", " ", phone.group(0)).strip().rstrip(")")
        return ""
