"""Refine Seated ticket status by checking the actual ticket page.

Seated sometimes reports "Tickets" while the destination page is only a
"leave your email" / "sales start on ..." pre-sale page.  We fetch the page
with Playwright (Cloudflare-protected) and look for strong unavailable/sale
signals.
"""
from __future__ import annotations

import logging
import re

from playwright.async_api import async_playwright

log = logging.getLogger(__name__)

MONTHS_RU = {
    "january": "января", "february": "февраля", "march": "марта",
    "april": "апреля", "may": "мая", "june": "июня", "july": "июля",
    "august": "августа", "september": "сентября", "october": "октября",
    "november": "ноября", "december": "декабря",
}
WEEKDAYS_RU = {
    "monday": "понедельник", "tuesday": "вторник", "wednesday": "среда",
    "thursday": "четверг", "friday": "пятница", "saturday": "суббота",
    "sunday": "воскресенье",
}

SOLD_OUT = [
    "sold out", "tickets are sold out", "no tickets available",
    "not available", "распродано", "нет билетов",
]

# Strong signals that sales have not opened yet.
PRESALE = [
    "join waitlist", "waitlist", "coming soon", "on sale soon",
    "sale starts", "sales start", "go on sale", "goes on sale",
    "tickets go on sale", "presale starts", "pre-sale starts", "on-sale",
    "скоро", "ожидани", "старт продаж",
]

# Weak signals: newsletters/footers often keep these after sales open.
PRESALE_WEAK = [
    "be the first to know", "leave your email", "notify me",
    "sign up for", "register for", "get notified", "продаж", "уведом",
]

AVAILABLE = [
    "buy tickets", "get tickets", "purchase tickets", "add to cart",
    "select tickets", "checkout", "book now", "on sale now",
    "tickets available", "ticketmaster.com",
]


async def resolve_ticket_url(url: str) -> dict:
    """Return {final_url, status, note} for a ticket link."""
    if not url:
        return {"final_url": url, "status": "unknown", "note": ""}

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            ctx = await browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                locale="en-US",
            )
            page = await ctx.new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                # Sale dates are often rendered a few seconds after the page.
                await page.wait_for_timeout(6500)
                final_url = page.url
                title = await page.title()
                text = ""
                try:
                    text = await page.evaluate("document.body ? document.body.innerText : ''")
                except Exception:
                    pass
            finally:
                await browser.close()
    except Exception as exc:
        log.debug("ticket page check failed for %s: %s", url, exc)
        return {"final_url": url, "status": "unknown", "note": ""}

    return {"final_url": final_url, **_classify(f"{title}\n{text}")}


def _classify(text: str) -> dict:
    # Keep line breaks: they stop a sale-note match from swallowing the next
    # paragraph (e.g. the concert date or the artist description).
    low = re.sub(r"[^\S\n]+", " ", text.lower())
    note = _sale_note(low)

    if any(s in low for s in SOLD_OUT):
        return {"status": "soldout", "note": ""}
    if any(s in low for s in PRESALE):
        return {"status": "not_yet", "note": note}
    # A real "buy tickets" button wins over newsletter / footer phrases.
    if any(s in low for s in AVAILABLE):
        return {"status": "available", "note": ""}
    if note:
        return {"status": "not_yet", "note": note}
    if any(s in low for s in PRESALE_WEAK):
        return {"status": "not_yet", "note": note}
    return {"status": "unknown", "note": ""}


def _sale_note(text: str) -> str:
    patterns = [
        r"(?:tickets?\s+(?:go|goes)\s+on\s+sale|sale\s+starts|sales\s+start|presale\s+starts|pre-sale\s+starts)[^.\n]{0,120}",
        r"(?:продаж[аи]\s+(?:начнутся|стартуют|откроются)|старт\s+продаж)[^.\n]{0,120}",
    ]
    candidates: list[str] = []
    for pat in patterns:
        for m in re.finditer(pat, text, re.I):
            note = re.sub(r"\s+", " ", m.group(0)).strip(" -:|")
            if note:
                candidates.append(note)
    if candidates:
        # Prefer the sentence with an actual date/time over a generic phrase.
        best = max(
            candidates,
            key=lambda s: (bool(re.search(r"\d{4}|\d{1,2}:\d{2}", s)), len(s)),
        )
        return _clean_note(best)[:140]
    # Only fall back to a date when it sits next to a sale phrase; otherwise
    # we would mistake the concert date for the sale date.
    m = re.search(
        r"(?:go(?:es)?\s+on\s+sale|sales?\s+start|on\s+sale|presale)[^.\n]{0,80}"
        r"\b\d{1,2}\s+(?:january|february|march|april|may|june|july|august|"
        r"september|october|november|december)\s+\d{4}[^\n,.]{0,50}",
        text, re.I,
    )
    if m:
        return _clean_note(m.group(0))[:140]
    return ""


def _clean_note(note: str) -> str:
    """Turn 'tickets go on sale. Tickets go on sale on Friday...' into a short note."""
    note = re.sub(r"\s+", " ", note).strip(" -:|")
    phrase = (
        r"(?:tickets?\s+(?:go|goes)\s+on\s+sale|sales?\s+start|"
        r"on\s+sale|presale\s+starts|pre-sale\s+starts)"
    )
    note = re.sub(rf"(?i)({phrase}\s*){{2,}}", r"\1", note)
    note = re.sub(rf"(?i)^{phrase}\s*[:\-]?\s*", "", note)
    note = re.sub(r"(?i)^on\s+", "", note)
    for en, ru in {**WEEKDAYS_RU, **MONTHS_RU}.items():
        note = re.sub(rf"\b{en}\b", ru, note, flags=re.I)
    note = re.sub(r"(?i)\bat\b", "в", note)
    note = re.sub(
        r"(?i)(\d{1,2}:\d{2})\s+almaty time\s*\(([^)]*)\)",
        r"\1 (время Алматы, \2)",
        note,
    )
    note = re.sub(r"(?i)\bcet\b", "CET", note)
    note = re.sub(r"\s+", " ", note).strip(" -:|")
    return "" if note.lower() in {"soon", "now", "скоро"} else note
