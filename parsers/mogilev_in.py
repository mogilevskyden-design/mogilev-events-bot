"""Parser for the city agenda https://mogilev.in/afisha/.

The site renders a full HTML page for every date when ?requested_time=<unix>
is supplied (midnight Minsk time).  That makes it possible to scan not only
"today" but the whole coming fortnight without a browser.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, time, timedelta
from urllib.parse import urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup

from models import MSK, Event, Session

log = logging.getLogger(__name__)

BASE = "https://mogilev.in"
AFISHA = f"{BASE}/afisha/"
CATEGORY_URLS = [
    f"{AFISHA}theater/",
    f"{AFISHA}kino/",
    f"{AFISHA}fest/",
    f"{AFISHA}concert/",
    f"{AFISHA}exhibition/",
    f"{AFISHA}more/",
]

CATEGORY_MAP = {
    "theater": "🎭 Спектакли",
    "fest": "🎪 Фестивали",
    "concert": "🎵 Концерты",
    "kino": "🎬 Кино",
    "exhibition": "🖼 Выставки",
    "more": "📌 Другое",
}

MONTHS = [
    "", "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]

TICKET_HINTS = ("megamag", "ticketpro", "bilet", "kvitk", "kassir", "afisha.yandex", "kupticket")


def abs_url(url: str, base: str = BASE) -> str:
    if url.startswith("//"):
        return "https:" + url
    return urljoin(base, url)


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\u2009", " ").replace("\xa0", " ")).strip()


def date_label(d: date) -> str:
    return f"{d.day} {MONTHS[d.month]}"


def midnight_ts(d: date) -> int:
    return int(datetime.combine(d, time.min, tzinfo=MSK).timestamp())


class MogilevInParser:
    name = "mogilev.in"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36",
        "Accept-Language": "ru,be;q=0.9,en;q=0.8",
    }

    def __init__(self, lookahead_days: int = 14, concurrency: int = 4):
        self.lookahead_days = lookahead_days
        self.sem = asyncio.Semaphore(concurrency)

    async def _get(self, session: aiohttp.ClientSession, url: str, params: dict | None = None) -> str:
        async with self.sem:
            for attempt in range(3):
                try:
                    async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=25)) as r:
                        r.raise_for_status()
                        return await r.text(encoding="utf-8", errors="replace")
                except Exception as exc:
                    if attempt == 2:
                        raise
                    log.warning("mogilev.in retry %s (%s): %s", attempt + 1, url, exc)
                    await asyncio.sleep(1.5 * (attempt + 1))
        return ""

    async def collect(self, session: aiohttp.ClientSession, today: date | None = None) -> list[Event]:
        today = today or datetime.now(MSK).date()
        dates = [today + timedelta(days=i) for i in range(self.lookahead_days + 1)]

        pages = await asyncio.gather(
            *(self._get(session, AFISHA, {"requested_time": midnight_ts(d)}) for d in dates),
            return_exceptions=True,
        )

        merged: dict[str, Event] = {}
        for d, html in zip(dates, pages):
            if isinstance(html, Exception):
                log.warning("Не удалось получить афишу на %s: %s", d, html)
                continue
            for event in self.parse_list(html, d):
                existing = merged.get(event.key)
                if existing is None:
                    merged[event.key] = event
                    continue
                for s in event.sessions:
                    if s not in existing.sessions:
                        existing.sessions.append(s)

        # Категории показывают все ближайшие даты сразу (в том числе «Аладдин»),
        # чего нет в общей афише на конкретный день.
        category_pages = await asyncio.gather(
            *(self._get(session, url) for url in CATEGORY_URLS),
            return_exceptions=True,
        )
        for html in category_pages:
            if isinstance(html, Exception):
                log.warning("Не удалось получить категорию афиши: %s", html)
                continue
            for event in self.parse_list(html, today):
                if event.key not in merged:
                    merged[event.key] = event

        events = list(merged.values())
        log.info("mogilev.in: собрано %s событий за %s дней", len(events), len(dates))
        return events

    def parse_list(self, html: str, day: date) -> list[Event]:
        soup = BeautifulSoup(html, "html.parser")
        out: list[Event] = []
        for item in soup.select("div.safisha-item"):
            link = item.select_one("a.safisha-img-a")
            if not link or not link.get("href"):
                continue

            name_tag = item.select_one("a.safisha-name span") or item.select_one("a.safisha-name")
            title = clean(name_tag.get_text(" ", strip=True)) if name_tag else ""
            if not title:
                title = clean(link.get("title", ""))
            if not title:
                continue

            url = abs_url(link["href"])
            slug = re.search(r"/afisha/([a-z]+)/(\d+)", url)
            source_id = slug.group(2) if slug else re.sub(r"\W+", "_", url)[-40:]
            category_key = slug.group(1) if slug else "more"

            img = item.select_one("img.safisha-img")
            image_url = abs_url(img["src"]) if img and img.get("src") else None

            sessions: list[Session] = []
            for block in item.select("div.safisha-session"):
                place = block.select_one("a.safisha-session-place-name, span.safisha-session-place-name")
                price = block.select_one("span.safisha-session-price")
                times = [clean(t.get_text(" ", strip=True)) for t in block.select("span.safisha-time")]
                date_spans = [clean(x.get_text(" ", strip=True)) for x in block.select("span.safisha-dates")]
                label = "; ".join(date_spans) if date_spans else date_label(day)
                parsed = self._parse_day(label) or day
                sessions.append(Session(
                    date_label=label,
                    date=parsed,
                    venue=clean(place.get_text(" ", strip=True)) if place else "Могилёв",
                    price=clean(price.get_text(" ", strip=True)).replace(" ", " ") if price else "",
                    times=times,
                    note="; ".join(date_spans),
                ))

            out.append(Event(
                source=self.name,
                event_id=source_id,
                title=title,
                category=CATEGORY_MAP.get(category_key, "📌 Другое"),
                url=url,
                image_url=image_url,
                sessions=sessions,
                ticket_url=self._guess_ticket_url(title, sessions),
            ))
        return out

    async def enrich(self, session: aiohttp.ClientSession, event: Event) -> Event:
        """Fetch the detail page: full-size poster, exact dates, ticket link."""
        if not event.url:
            return event
        try:
            html = await self._get(session, event.url)
        except Exception as exc:
            log.warning("Не удалось обогатить %s: %s", event.url, exc)
            return event

        soup = BeautifulSoup(html, "html.parser")

        poster = soup.select_one("img.afi-img")
        if poster and poster.get("src"):
            event.image_url = abs_url(poster["src"], event.url)

        table = soup.select_one("table.afi-times")
        if table:
            sessions: list[Session] = []
            current = Session()
            for row in table.select("tr"):
                day_cell = row.select_one("td.afi-times-day")
                if day_cell:
                    if current.date_label:
                        sessions.append(current)
                    label = clean(day_cell.get_text(" ", strip=True))
                    parsed = self._parse_day(label)
                    current = Session(date_label=label, date=parsed)
                place = row.select_one("td.afi-times-place")
                price = row.select_one("td.afi-times-price")
                times = [clean(t.get_text(" ", strip=True)) for t in row.select("span.afi-time")]
                if place:
                    current.venue = clean(place.get_text(" ", strip=True))
                if price:
                    current.price = clean(price.get_text(" ", strip=True)).replace(" ", " ")
                current.times.extend(t for t in times if t not in current.times)
            if current.date_label:
                sessions.append(current)
            if sessions:
                event.sessions = sessions

        descr = soup.select_one("div.afi-descr")
        if descr:
            event.description = clean(descr.get_text(" ", strip=True))[:1500]

        for anchor in soup.find_all("a", href=True):
            href = abs_url(anchor["href"], event.url)
            low = href.lower()
            if any(h in low for h in TICKET_HINTS):
                event.ticket_url = href
                break

        if not event.ticket_url:
            event.ticket_url = self._guess_ticket_url(event.title, event.sessions)
        return event

    @staticmethod
    def _parse_day(label: str) -> date | None:
        m = re.search(r"(\d{1,2})\s+([а-яё]+)", label, re.I)
        if not m:
            return None
        day = int(m.group(1))
        month_name = m.group(2).lower().replace("ё", "е")
        months = [x.replace("ё", "е") for x in MONTHS]
        if month_name not in months:
            return None
        month = months.index(month_name)
        today = datetime.now(MSK).date()
        year = today.year
        if month < today.month - 6:
            year += 1
        try:
            return date(year, month, day)
        except ValueError:
            return None

    @staticmethod
    def _guess_ticket_url(title: str, sessions: list[Session]) -> str | None:
        text = " ".join([title, *(s.venue for s in sessions)]).lower()
        if "драмтеатр" in text or "драматическ" in text:
            return "http://kinoteatr.megamag.by/index.php?cPath=198213"
        return None
