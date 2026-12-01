"""The Neighbourhood tour tracker (official Seated feed used by tour.thenbhd.com).

The tour site itself is a JavaScript globe; the dates come from a public
Seated API.  Parsing the API directly is faster and, unlike the site, works
from a datacenter without WebGL.
"""
from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import aiohttp

API_URL = (
    "https://cdn.seated.com/api/public/v1/artists/"
    "d2e9696e-82f9-4cc2-9007-b1456b5f15d7/tour-events"
)
SITE_URL = "https://tour.thenbhd.com/"
ARTIST = "The Neighbourhood — Wourld Tour II"

STATUS_RU = {
    "available": "🎟 Билеты доступны",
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

    @property
    def key(self) -> str:
        return f"nbhd:{self.event_id}"

    @property
    def is_kz(self) -> bool:
        return self.country_code.upper() in {"KZ", "KAZ"} or "kazakh" in self.country.lower()

    @property
    def place(self) -> str:
        parts = [p.strip() for p in (self.venue, self.city, self.country) if p.strip()]
        return ", ".join(dict.fromkeys(parts))

    def fingerprint(self) -> str:
        return "|".join([
            self.date_label, self.place, self.status, self.button.lower(),
            self.ticket_url, self.vip_button.lower(), self.vip_url,
            self.exchange_url, self.info,
        ])

    @property
    def status_label(self) -> str:
        return STATUS_RU.get(self.status, STATUS_RU["unknown"])

    def as_row(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "title": self.artist,
            "date_label": self.date_label,
            "fingerprint": self.fingerprint(),
            "status": self.status,
            "place": self.place,
            "is_kz": int(self.is_kz),
        }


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

    def __init__(self, api_url: str = API_URL, artist: str = ARTIST):
        self.api_url = api_url
        self.artist = artist

    async def collect(self, http: aiohttp.ClientSession) -> list[TourEvent]:
        async with http.get(
            self.api_url,
            timeout=aiohttp.ClientTimeout(total=25),
            headers={"Accept": "application/json"},
        ) as resp:
            resp.raise_for_status()
            payload = await resp.json(content_type=None)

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
    if event.info:
        lines.append("📝 " + html.escape(event.info))
    if reason:
        lines.append("🔔 " + html.escape(reason))

    links = []
    if event.ticket_url and event.status != "waitlist":
        links.append(f'<a href="{html.escape(event.ticket_url)}">🎟 Купить билет</a>')
    elif event.ticket_url:
        links.append(f'<a href="{html.escape(event.ticket_url)}">⏳ Лист ожидания</a>')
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
        header = "🌍 <b>The Neighbourhood — Wourld Tour II</b>"

    if not shown:
        return header + "\n\nАктуальных дат пока нет."

    lines = [header, f"Всего: {len(kz)} в Казахстане, {len(other)} в других странах.", ""]
    for e in shown[:limit]:
        icon = "🇰🇿" if e.is_kz else "📍"
        lines.append(
            f"{icon} <b>{html.escape(e.date_label)}</b> · {html.escape(e.place)} · {e.status_label}"
        )
    if len(shown) > limit:
        lines.append(f"… и ещё {len(shown) - limit} дат. Напишите /tour для полного списка.")
    lines.append("")
    lines.append("Подписка: <code>/tour sub</code> (все), <code>/tour subkz</code> (только Казахстан), "
                 "<code>/tour unsub</code>.")
    return "\n".join(lines)
