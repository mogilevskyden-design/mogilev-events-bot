"""The Neighbourhood tour tracker (official Seated feed used by tour.thenbhd.com).

The tour site itself is a JavaScript globe; the dates come from a public
Seated API.  Parsing the API directly is faster and, unlike the site, works
from a datacenter without WebGL.
"""
from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import aiohttp

log = logging.getLogger(__name__)

API_URL = (
    "https://cdn.seated.com/api/public/v1/artists/"
    "d2e9696e-82f9-4cc2-9007-b1456b5f15d7/tour-events"
)
# Public token embedded in the tour site's JS bundle; CDN rejects requests
# without it (401) and rejects Accept: application/json (406).
API_TOKEN = "60c57301-98d9-4e48-b434-ccbe18371cbe"
SITE_URL = "https://tour.thenbhd.com/"
ARTIST = "The Neighbourhood — World Tour II"

STATUS_RU = {
    "available": "🎟 Билеты доступны",
    "not_yet": "⏳ Продажа билетов скоро",
    "waitlist": "⏳ Лист ожидания",
    "soldout": "🚫 Распродано",
    "unknown": "❓ Статус уточняется",
}


@dataclass
class TourEvent:
    event_id: str
    date: date | None
    date_label: str
    city: str
    country: str
    country_code: str
    venue: str
    info: str
    status: str
    button: str
    ticket_url: str
    vip_button: str
    vip_url: str
    exchange_url: str
    artist: str = ARTIST
    # Actual status from the ticket page (Seated alone can be misleading).
    ticket_status: str = "unknown"
    sale_note: str = ""
    ticket_final_url: str = ""

    @property
    def key(self) -> str:
        return f"nbhd:{self.event_id}"

    @property
    def effective_status(self) -> str:
        if self.ticket_status in {"not_yet", "available", "soldout"}:
            return self.ticket_status
        return self.status

    @property
    def is_kz(self) -> bool:
        return self.country_code.upper() in {"KZ", "KAZ"} or "kazakh" in self.country.lower()

    @property
    def place(self) -> str:
        parts = [p.strip() for p in (self.venue, self.city, self.country) if p.strip()]
        return ", ".join(dict.fromkeys(parts))

    def fingerprint(self) -> str:
        return "|".join([
            self.date_label, self.place, self.effective_status, self.button.lower(),
            self.ticket_url, self.vip_button.lower(), self.vip_url,
            self.exchange_url, self.info, self.sale_note.lower(),
        ])

    @property
    def status_label(self) -> str:
        return STATUS_RU.get(self.effective_status, STATUS_RU["unknown"])

    def as_row(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "title": self.artist,
            "date_label": self.date_label,
            "fingerprint": self.fingerprint(),
            "status": self.effective_status,
            "place": self.place,
            "is_kz": int(self.is_kz),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "date": self.date.isoformat() if self.date else None,
            "date_label": self.date_label,
            "city": self.city,
            "country": self.country,
            "country_code": self.country_code,
            "venue": self.venue,
            "info": self.info,
            "status": self.status,
            "button": self.button,
            "ticket_url": self.ticket_url,
            "vip_button": self.vip_button,
            "vip_url": self.vip_url,
            "exchange_url": self.exchange_url,
            "artist": self.artist,
            "ticket_status": self.ticket_status,
            "sale_note": self.sale_note,
            "ticket_final_url": self.ticket_final_url,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TourEvent":
        raw = data.get("date")
        try:
            when = date.fromisoformat(raw[:10]) if raw else None
        except (TypeError, ValueError):
            when = None
        return cls(
            event_id=_text(data.get("event_id")),
            date=when,
            date_label=_text(data.get("date_label")),
            city=_text(data.get("city")),
            country=_text(data.get("country")),
            country_code=_text(data.get("country_code")),
            venue=_text(data.get("venue")),
            info=_text(data.get("info")),
            status=_text(data.get("status")) or "unknown",
            button=_text(data.get("button")),
            ticket_url=_text(data.get("ticket_url")),
            vip_button=_text(data.get("vip_button")),
            vip_url=_text(data.get("vip_url")),
            exchange_url=_text(data.get("exchange_url")),
            artist=_text(data.get("artist")) or ARTIST,
            ticket_status=_text(data.get("ticket_status")) or "unknown",
            sale_note=_text(data.get("sale_note")),
            ticket_final_url=_text(data.get("ticket_final_url")),
        )


def _text(value: Any) -> str:
    return str(value or "").strip()


def _status(attrs: dict[str, Any]) -> str:
    button = _text(attrs.get("primary-button-text")).lower()
    sold_out = bool(attrs.get("is-sold-out"))
    if sold_out or "waitlist" in button or "liste" in button:
        if _text(attrs.get("exchange-listing-url")):
            return "available"
        return "waitlist"
    if "ticket" in button or _text(attrs.get("primary-link-url")):
        return "available"
    return "unknown"


class TourParser:
    """Fetch and normalise The Neighbourhood tour dates."""

    def __init__(self, api_url: str = API_URL, artist: str = ARTIST,
                 token: str = API_TOKEN):
        self.api_url = api_url
        self.artist = artist
        self.token = token or API_TOKEN

    async def collect(self, http: aiohttp.ClientSession) -> list[TourEvent]:
        payload = None
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                async with http.get(
                    self.api_url,
                    timeout=aiohttp.ClientTimeout(total=25),
                    headers={
                        "Accept": "application/vnd.api+json",
                        "Content-Type": "application/vnd.api+json",
                        "Authorization": self.token,
                        "Origin": "https://tour.thenbhd.com",
                        "Referer": "https://tour.thenbhd.com/",
                        "User-Agent": (
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/124.0 Safari/537.36"
                        ),
                    },
                ) as resp:
                    resp.raise_for_status()
                    payload = await resp.json(content_type=None)
                break
            except Exception as exc:
                last_error = exc
                log.warning("Тур: попытка %s/3 не удалась: %s", attempt + 1, exc)
                if attempt < 2:
                    await asyncio.sleep(1.0 + attempt)
        if payload is None:
            raise RuntimeError(f"API тура недоступен: {last_error}")

        rows = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise ValueError("Неожиданный формат ответа туров")

        events: list[TourEvent] = []
        for row in rows:
            attrs = row.get("attributes") or {}
            raw_date = _text(attrs.get("starts-at-date-local"))
            try:
                when = date.fromisoformat(raw_date[:10])
                label = when.strftime("%d.%m.%Y")
            except ValueError:
                when = None
                label = raw_date or "дата уточняется"

            end_raw = _text(attrs.get("ends-at-date-local"))
            if when and end_raw and end_raw[:10] != raw_date[:10]:
                try:
                    end = date.fromisoformat(end_raw[:10])
                    label = f"{label} – {end.strftime('%d.%m.%Y')}"
                except ValueError:
                    pass

            events.append(TourEvent(
                event_id=_text(row.get("id")),
                date=when,
                date_label=label,
                city=_text(attrs.get("venue-city")),
                country=_text(attrs.get("venue-country")),
                country_code=_text(attrs.get("venue-country-code")),
                venue=_text(attrs.get("venue-display-name") or attrs.get("venue-name")),
                info=_text(attrs.get("additional-info")),
                status=_status(attrs),
                button=_text(attrs.get("primary-button-text")),
                ticket_url=_text(attrs.get("primary-link-url")),
                vip_button=_text(attrs.get("promoted-button-text")),
                vip_url=_text(attrs.get("promoted-link-url")),
                exchange_url=_text(attrs.get("exchange-listing-url")),
                artist=self.artist,
            ))
        events.sort(key=lambda e: (e.date is None, e.date or date.max, e.is_kz is False))
        return events


def render_tour_event(event: TourEvent, reason: str = "") -> str:
    lines = [
        f"🎸 <b>{html.escape(event.artist)}</b>",
        event.status_label,
        f"📅 <b>{html.escape(event.date_label)}</b>",
        f"📍 {html.escape(event.place)}",
    ]
    if event.is_kz:
        lines.append("🇰🇿 <b>Казахстан — приоритетный концерт</b>")
    if event.effective_status == "not_yet" and event.sale_note:
        lines.append("🗓 <b>Старт продаж:</b> " + html.escape(event.sale_note))
    if event.info:
        lines.append("📝 " + html.escape(event.info))
    if reason:
        lines.append("🔔 " + html.escape(reason))

    links = []
    if event.ticket_url:
        label = {
            "available": "🎟 Купить билет",
            "not_yet": "🔔 Уведомить о продаже",
            "waitlist": "⏳ Лист ожидания",
            "soldout": "🚫 Распродано",
        }.get(event.effective_status, "🎟 Билеты")
        links.append(f'<a href="{html.escape(event.ticket_url)}">{label}</a>')
    if event.vip_url and event.vip_button:
        links.append(f'<a href="{html.escape(event.vip_url)}">💎 {html.escape(event.vip_button)}</a>')
    if event.exchange_url:
        links.append(f'<a href="{html.escape(event.exchange_url)}">🔁 Биржа билетов</a>')
    links.append(f'<a href="{SITE_URL}">📄 Официальный тур</a>')
    lines.append(" · ".join(links))
    return "\n".join(lines)


def render_tour_list(events: list[TourEvent], kz_only: bool = False,
                     limit: int = 20) -> str:
    today = datetime.now().date()
    upcoming = [e for e in events if e.date is None or e.date >= today]
    kz = [e for e in upcoming if e.is_kz]
    other = [e for e in upcoming if not e.is_kz]
    if kz_only:
        shown = kz
        header = "🇰🇿 <b>The Neighbourhood — концерты в Казахстане</b>"
    else:
        shown = kz + other
        header = "🌍 <b>The Neighbourhood — World Tour II</b>"

    if not shown:
        return header + "\n\nАктуальных дат пока нет."

    lines = [header, f"Всего: {len(kz)} в Казахстане, {len(other)} в других странах.", ""]
    for e in shown[:limit]:
        icon = "🇰🇿" if e.is_kz else "📍"
        lines.append(
            f"{icon} <b>{html.escape(e.date_label)}</b> · {html.escape(e.place)} · {e.status_label}"
        )
        if e.effective_status == "not_yet" and e.sale_note:
            lines.append("   🗓 старт продаж: " + html.escape(e.sale_note))
    if len(shown) > limit:
        more = "/kz" if kz_only else "/tour"
        lines.append(f"… и ещё {len(shown) - limit} дат. Напишите {more} для полного списка.")
    lines.append("")
    if kz_only:
        lines.append("Подписка: <code>/kz sub</code> (только Казахстан), "
                     "<code>/tour sub</code> (все даты), <code>/tour unsub</code>.")
    else:
        lines.append("Подписка: <code>/tour sub</code> (все), "
                     "<code>/kz sub</code> (только Казахстан), <code>/tour unsub</code>.")
    return "\n".join(lines)
