"""Starlight Cinema: film cards, seance dates and interactive hall links."""
from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urljoin

import aiohttp
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

BASE = "https://starcinema.by"
AFISHA = f"{BASE}/afisha"


class StarlightParser:
    name = "starcinema.by"

    async def collect(self, session: aiohttp.ClientSession) -> dict[str, list[dict]]:
        try:
            async with session.get(AFISHA, headers={"User-Agent": "Mozilla/5.0"},
                                   timeout=aiohttp.ClientTimeout(total=25)) as r:
                r.raise_for_status()
                soup = BeautifulSoup(await r.text(encoding="utf-8", errors="replace"), "html.parser")
        except Exception as exc:
            log.warning("Не получили афишу Starlight: %s", exc)
            return {}

        films: dict[str, str] = {}
        for card in soup.select(".film-card"):
            link = card.select_one("a.film-card_image[href]")
            title = card.select_one(".film-card__title")
            if link and title:
                films[title.get_text(" ", strip=True)] = urljoin(BASE, link["href"])

        from playwright.async_api import async_playwright

        async def seances(name: str, url: str, page):
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=25000)
                await page.wait_for_timeout(800)
                text = await page.evaluate("document.body.innerText")
            except Exception:
                return name, []
            section = text.split("Доступные сеансы:")[-1] if "Доступные сеансы:" in text else text
            section = section.split("АФИША")[0]
            months = {
                "января", "февраля", "марта", "апреля", "мая", "июня", "июля",
                "августа", "сентября", "октября", "ноября", "декабря",
            }
            items: list[dict] = []
            current = ""
            for token in re.findall(r"\d{1,2}\s+[а-яё]+|\d{2}:\d{2}", section, re.I):
                if ":" in token:
                    if current:
                        items.append({"date": current, "time": token,
                                      "url": f"{url}#{current}|{token}"})
                elif token.split()[-1].lower() in months:
                    current = token
            return name, items[:12]

        result: dict[str, list[dict]] = {}
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                page = await browser.new_page(viewport={"width": 1280, "height": 900})
                try:
                    for name, url in films.items():
                        pair = await seances(name, url, page)
                        result[pair[0]] = pair[1]
                finally:
                    await browser.close()
        except Exception as exc:
            log.warning("Playwright Starlight недоступен: %s", exc)
        log.info("starcinema.by: найдено %s фильмов", len(result))
        return result

    @staticmethod
    def match(title: str, maps: dict[str, list[dict]]) -> list[dict] | None:
        def words(t: str) -> set[str]:
            clean = re.sub(r"[^a-zа-яё0-9\s]+", " ", t.lower().replace("ё", "е"))
            return {w for w in clean.split() if len(w) >= 4 and w not in {
                "кино", "фильм", "мультфильм", "премьера", "возраст",
            }}
        target = words(title)
        best = None
        for name, items in maps.items():
            common = target & words(name)
            score = len(common) * 10 + max(map(len, common), default=0)
            if common and (best is None or score > best[0]):
                best = (score, items)
        return best[1] if best else None
