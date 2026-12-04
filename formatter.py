"""Turn parsed events into readable Telegram cards and digests."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import date

from models import Event, Session


@dataclass
class Card:
    key: str
    date_label: str
    date: date | None
    title: str
    category: str
    lines: list[str] = field(default_factory=list)
    prices: list[str] = field(default_factory=list)
    ticket_url: str | None = None
    url: str = ""
    image_url: str | None = None
    hot: bool = False
    hits: list[str] = field(default_factory=list)
    status: str = ""
    source: str = ""
    priority: bool = True
    summary: str = ""
    seat_url: str | None = None

    def fingerprint(self) -> str:
        return "|".join([self.title, self.date_label, *self.lines, *self.prices, self.status])


LABELS = ("Режиссер", "Год", "Страна", "Жанр", "Возраст", "Время")


def make_summary(event: Event) -> str:
    """One compact, informative line under the event title."""
    text = event.description or ""
    if not text:
        return ""
    text = re.sub(r"\[[^\]]+\]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    parts: list[str] = []
    for label in ("Жанр", "Возраст", "Время"):
        m = re.search(
            rf"{label}\s*(.+?)(?=\s+(?:{'|'.join(LABELS)})\b|$)",
            text, re.I,
        )
        if m:
            value = re.sub(r"\s+", " ", m.group(1)).strip(" .;")
            value = re.split(r"\bКассы\b|\bкассы\b", value)[0].strip(" .;")[:40]
            if value and value not in parts:
                parts.append(value)
    if parts:
        return " · ".join(parts[:3])[:180]

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    summary = " ".join(sentences[:2])
    return summary[:200]


def build_cards(event: Event, hot: bool, hits: list[str], status: str) -> list[Card]:
    groups: dict[str, list[Session]] = {}
    for s in event.sessions:
        label = s.date_label or "даты уточняются"
        groups.setdefault(label, []).append(s)

    seance_by_date: dict[str, dict] = {}
    for seat in event.seances or []:
        iso = seat.get("iso")
        if iso and iso not in seance_by_date:
            seance_by_date[iso] = seat

    cards: list[Card] = []
    for label, sessions in groups.items():
        lines: list[str] = []
        prices: list[str] = []
        for s in sessions:
            times = ", ".join(s.times) if s.times else (s.note or "время уточняется")
            venue = s.venue or "Могилёв"
            lines.append(f"📍 {html.escape(venue)} — {html.escape(times)}")
            if s.price and s.price not in prices:
                prices.append(html.escape(s.price))
        if len(lines) > 6:
            lines = lines[:6] + [f"… и ещё {len(lines) - 6} площадок"]

        # For the theatre, each card gets the booking widget of that exact date.
        ticket_url = event.ticket_url
        seat = seance_by_date.get(sessions[0].date.isoformat()) if sessions[0].date else None
        if seat and seat.get("url") and event.category.startswith("🎭"):
            ticket_url = seat["url"]

        cards.append(Card(
            key=event.key,
            date_label=label,
            date=sessions[0].date,
            title=html.escape(event.title),
            category=event.category,
            lines=lines,
            prices=prices,
            ticket_url=ticket_url,
            url=event.url,
            image_url=event.image_url,
            hot=hot,
            hits=[html.escape(h) for h in hits],
            status=status,
            source=event.source,
            priority=hot or event.category.startswith(("🎭", "🎪")),
            summary=make_summary(event),
            seat_url=event.seat_url,
        ))

    if len(cards) > 6:
        rest = len(cards) - 6
        cards = cards[:6]
        cards[-1].lines.append(f"… и ещё {rest} дат — все даты на афише")
    return cards


def render_card(card: Card) -> str:
    head = "🚨 <b>СРОЧНО · ВАШЕ КЛЮЧЕВОЕ СЛОВО</b>" if card.hot else "📢 <b>Новое событие</b>"
    if card.hits:
        head += f"  <i>({', '.join(card.hits[:3])})</i>"

    parts = [head, f"{card.category} <b>{card.title}</b>", f"📅 <b>{html.escape(card.date_label)}</b>"]
    parts.extend(card.lines)
    if card.summary:
        parts.append("📝 " + html.escape(card.summary[:180]))
    price_text = " · ".join(card.prices[:4]) if card.prices else "уточняйте в кассе"
    parts.append("💰 " + price_text)

    links: list[str] = []
    if card.ticket_url:
        links.append(f'<a href="{html.escape(card.ticket_url)}">🎟 Купить билет</a>')
    if card.url:
        links.append(f'<a href="{html.escape(card.url)}">📄 Афиша</a>')
    if links:
        parts.append(" · ".join(links))
    if card.status and not ("уточняйте в кассе" in price_text and "уточняйте" in card.status):
        parts.append(card.status)

    text = "\n".join(parts)
    return text[:1000]


def render_digest(cards: list[Card], day_label: str) -> str:
    if not cards:
        return f"📋 <b>Афиша на {html.escape(day_label)}</b>\n\nПока ничего не нашлось."

    blocks: list[str] = []
    for card in cards[:40]:
        price = card.prices[0] if card.prices else "цена не указана"
        where = card.lines[0].replace("📍 ", "") if card.lines else "Могилёв"
        link = f' · <a href="{html.escape(card.ticket_url or card.url)}">билеты</a>' if (card.ticket_url or card.url) else ""
        short = html.escape(card.summary[:90]) + "\n" if card.summary else ""
        blocks.append(
            f"{card.category} <b>{card.title}</b>\n"
            f"   🕓 {html.escape(card.date_label)} · {where}\n"
            f"   💰 {price}{link}\n"
            f"   {short}".rstrip()
        )
    tail = "" if len(cards) <= 40 else f"\n… и ещё {len(cards) - 40} событий"
    return f"📋 <b>Афиша на {html.escape(day_label)}</b>\n\n" + "\n\n".join(blocks) + tail


def render_watchlist(hot: list[tuple[str, bool]], extra: list[tuple[str, bool]]) -> str:
    lines = ["🔔 <b>Следим за словами</b>", "", "<b>Мгновенно:</b>"]
    lines += ["• " + html.escape(w) for w, _ in hot] or ["• —"]
    lines += ["", "<b>В дайджесте:</b>"]
    lines += ["• " + html.escape(w) for w, _ in extra] or ["• —"]
    lines += ["", "Добавить: <code>/add слово</code> (или <code>/add! слово</code> — мгновенно)",
              "Удалить: <code>/del слово</code>"]
    return "\n".join(lines)


HELP = """🤖 <b>Афиша Могилёва — бот</b>

Присылаю постер, дату, время, цену и прямую ссылку на билеты.

<b>Как это работает</b>
• 🔥 Слова из «горячего» списка (<i>чайка, гастрол, гастро, фестиваль, премьера…</i>) — мгновенный алерт, как только событие появилось на сайте.
• ☕️ Остальное — утром одним дайджестом, чтобы не заспамить.
• ♻️ Если время/цена/статус изменились — приходит обновление.
• 🛑 Кнопка «Не показывать» навсегда убирает событие.

<b>Отдельно: тур The Neighbourhood</b>
• 🇰🇿 Слежу за концертами в Казахстане и по всему миру (данные с tour.thenbhd.com).
• 🎟 Мгновенно сообщаю о новой дате, открытии продажи билетов и листе ожидания.
• /kz — отдельная команда только по Казахстану: даты, старт продаж, билеты.
• /kz sub — следить только за Казахстаном, /kz unsub — выключить.
• /tour — все даты мира, /tour sub — подписка на все, /tour unsub — выключить.

<b>Команды</b>
/now — всё на сегодня
/week — ближайшие 7 дней
/watch — список слов слежения
/add слово — следить (дайджест)
/add! слово — следить мгновенно
/del слово — перестать следить
/status — состояние бота
/seat [название] — актуальный скрин схемы зала
/tour [sub|unsub] — все даты тура The Neighbourhood
/kz [sub|unsub] — только Казахстан: даты и старт продаж
/help — эта справка

<b>Группа</b>
Просто добавьте бота в свою группу и напишите <code>/connect</code>.
"""
