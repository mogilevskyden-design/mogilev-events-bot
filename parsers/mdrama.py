"""Early alerts from the official Mogilev Drama Theatre (WordPress REST API).

The public calendar is rendered by JS, but announcements ("гастроли", "премьеры")
are exposed as regular REST posts with dates in the text.  This parser picks them
up weeks before they reach the city agenda — exactly what is needed to be first.
"""
from __future__ import annotations

import asyncio
import html as html_mod
import logging
import re
from datetime import date, datetime, timedelta
from urllib.parse import urljoin

import aiohttp
from bs4 import BeautifulSoup

from models import MSK, Event, Session
from .mogilev_in import MONTHS

log = logging.getLogger(__name__)

BASE = "https://mdrama.by"
API = f"{BASE}/wp-json/wp/v2"
TICKET_URL = "http://kinoteatr.megamag.by/index.php?cPath=198213"
VENUE = "Могилёвский драмтеатр"

DATE_RE = re.compile(
    r"(?P<day>\d{1,2})\s+(?P<month>[а-яё]+)(?:\s+(?P<year>\d{4}))?"
    r"(?:[^\d]{0,12}(?P<time>\d{1,2}[.:]\d{2}))?",
    re.I,
)


class MdramaParser:
    name = "mdrama.by"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36",
    }

    def __init__(self, lookahead_days: int = 60):
        self.lookahead_days = lookahead_days

    async def collect(self, session: aiohttp.ClientSession) -> list[Event]:
        params = {
            "per_page": 50,
            "orderby": "modified",
            "order": "desc",
            "_embed": 1,
        }
        try:
            async with session.get(
                f"{API}/class", params=params, headers=self.headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as r:
                r.raise_for_status()
                posts = await r.json(content_type=None)
        except Exception as exc:
            log.warning("mdrama.by недоступен: %s", exc)
            return []

        posts = posts if isinstance(posts, list) else []
        images = await asyncio.gather(
            *(self._post_image(session, post) for post in posts),
            return_exceptions=True,
        )

        out: list[Event] = []
        for post, image in zip(posts, images):
            if isinstance(image, Exception):
                image = None
            event = self._parse_post(post, image)
            if event and event.sessions:
                out.append(event)

        log.info("mdrama.by: собрано %s анонсов", len(out))
        return out

    async def _post_image(self, session: aiohttp.ClientSession, post: dict) -> str | None:
        """The event page carries the real poster in img.wcs-single__image."""
        link = post.get("link")
        if link:
            try:
                async with session.get(
                    link, headers=self.headers, timeout=aiohttp.ClientTimeout(total=20)
                ) as r:
                    r.raise_for_status()
                    soup = BeautifulSoup(await r.text(encoding="utf-8", errors="replace"), "html.parser")
                    poster = soup.select_one("img.wcs-single__image")
                    if poster and poster.get("src"):
                        return urljoin(link, poster["src"])
            except Exception as exc:
                log.debug("Не нашли постер на странице %s: %s", link, exc)

        """Fallback: gallery attachments."""
        raw = post.get("content", {}).get("rendered", "")
        ids = re.search(r"images=[^\d]*([\d,]+)", raw)
        params = {"parent": post["id"], "per_page": 4} if not ids else {
            "include": ids.group(1), "per_page": 4,
        }
        try:
            async with session.get(
                f"{API}/media", params=params, headers=self.headers,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as r:
                r.raise_for_status()
                media = await r.json(content_type=None)
        except Exception as exc:
            log.debug("Не получили фото для %s: %s", post.get("id"), exc)
            return None
        for item in media if isinstance(media, list) else []:
            if item.get("media_type") != "image":
                continue
            sizes = item.get("media_details", {}).get("sizes", {})
            for key in ("large", "medium_large", "medium"):
                url = sizes.get(key, {}).get("source_url")
                if url:
                    return url
            if item.get("source_url"):
                return item["source_url"]
        return None

    def _parse_post(self, post: dict, image_url: str | None = None) -> Event | None:
        title = html_mod.unescape(
            BeautifulSoup(post.get("title", {}).get("rendered", ""), "html.parser").get_text(" ", strip=True)
        )
        raw_content = post.get("content", {}).get("rendered", "")
        text = html_mod.unescape(
            BeautifulSoup(raw_content, "html.parser").get_text(" ", strip=True)
        )
        if not title:
            return None

        today = datetime.now(MSK).date()
        sessions: list[Session] = []
        for match in DATE_RE.finditer(text):
            day = int(match.group("day"))
            month_name = match.group("month").lower().replace("ё", "е")
            months = [m.replace("ё", "е") for m in MONTHS]
            if month_name not in months:
                continue
            month = months.index(month_name)
            year = int(match.group("year")) if match.group("year") else today.year
            if month < today.month - 6:
                year += 1
            try:
                d = date(year, month, day)
            except ValueError:
                continue
            if not (today <= d <= today + timedelta(days=self.lookahead_days)):
                continue

            time_value = ""
            if match.group("time"):
                time_value = match.group("time").replace(".", ":")
                if len(time_value) == 4:
                    time_value = "0" + time_value

            existing = next((s for s in sessions if s.date == d), None)
            if existing is None:
                existing = Session(date_label=f"{d.day} {MONTHS[d.month]}", date=d, venue=VENUE)
                sessions.append(existing)
            if time_value and time_value not in existing.times:
                existing.times.append(time_value)

        if not sessions:
            return None

        if not image_url:
            img_match = re.search(r"https?://[^\"'\s>]+\.(?:jpg|jpeg|png|webp)", raw_content, re.I)
            if img_match:
                image_url = img_match.group(0)
        if not image_url:
            embedded = post.get("_embedded", {}).get("wp:featuredmedia", [])
            if embedded and embedded[0].get("source_url"):
                image_url = embedded[0]["source_url"]

        price = self._price(text)
        for s in sessions:
            if not s.price:
                s.price = price

        link = post.get("link") or f"{BASE}/calendar/"
        return Event(
            source=self.name,
            event_id=str(post.get("id", re.sub(r"\W+", "_", title)[:40])),
            title=title,
            category="🎭 Спектакли",
            url=link,
            image_url=image_url,
            sessions=sessions,
            description=text[:1500],
            ticket_url=TICKET_URL,
        )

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
