"""Telegram bot: Mogilev events with posters, time, price and ticket links.

Run:  python main.py            (uses .env)
Test: python main.py --once --dry-run   (no token needed)
"""
from __future__ import annotations

import argparse
import asyncio
import html as html_mod
import json
import logging
import os
import re
import socket
import sys
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand, CallbackQuery, ChatMemberUpdated, InlineKeyboardButton,
    InlineKeyboardMarkup, Message,
)

from config import Config
from filters import detect_status, match_keywords
from formatter import HELP, Card, build_cards, render_card, render_digest, render_watchlist
from models import MSK, Event, Session
from parsers import MdramaParser, MogilevInParser, SeatsParser, StarlightParser, TourParser
from parsers.mogilev_in import MONTHS
from parsers.nbhd_tour import SITE_URL, TourEvent, render_tour_event, render_tour_list
from parsers.seats import bookable_seances, parse_seance_date
from parsers.ticket_status import resolve_ticket_url
from screenshots import grab_seat_screenshot
from sender import Sender
from storage import Storage

log = logging.getLogger("mogilev-bot")

PENDING_FILE = Path("pending.json")
GENERIC_POSTER = "https://mogilev.in/source/front/afisha/i/afisha-vk.png"
dp = Dispatcher()

_instance_socket: socket.socket | None = None


def acquire_single_instance() -> bool:
    """One bot per machine: a localhost port is released automatically on exit."""
    global _instance_socket
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 47891))
        sock.listen(1)
        _instance_socket = sock
        return True
    except OSError:
        sock.close()
        return False


def setup_logging(level: str) -> None:
    log_level = getattr(logging, level, logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        from logging.handlers import RotatingFileHandler
        handlers.append(RotatingFileHandler(
            "bot.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        ))
    except OSError:
        pass
    for handler in handlers:
        handler.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(log_level)
    root.handlers.clear()
    root.addHandler(handlers[0])
    for handler in handlers[1:]:
        root.addHandler(handler)


def card_to_dict(c: Card) -> dict:
    d = asdict(c)
    d["date"] = c.date.isoformat() if c.date else None
    return d


def card_from_dict(d: dict) -> Card:
    d = dict(d)
    raw = d.pop("date", None)
    d["date"] = date.fromisoformat(raw) if raw else None
    return Card(**d)


def load_pending() -> list[Card]:
    if not PENDING_FILE.exists():
        return []
    try:
        return [card_from_dict(x) for x in json.loads(PENDING_FILE.read_text(encoding="utf-8"))]
    except Exception as exc:
        log.warning("Не прочитали pending.json: %s", exc)
        return []


def save_pending(cards: list[Card]) -> None:
    try:
        PENDING_FILE.write_text(
            json.dumps([card_to_dict(c) for c in cards], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        log.warning("Не записали pending.json: %s", exc)


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-zа-яё0-9]+", "", title.lower().replace("ё", "е"))


BOILERPLATE = {
    "гастрол", "гастроли", "спектакл", "спектакли", "музыкальн", "музыкальная",
    "театр", "оперетт", "петербургск", "комеди", "комедия", "постановк",
    "премьер", "прекрасн", "сказка", "сказки", "концерт", "выставк",
    "фестивал", "мероприят", "новогодн", "представлен",
}


def title_words(title: str) -> set[str]:
    """Significant words used to match an announcement with the city afisha."""
    text = re.sub(r"[^a-zа-яё0-9\s]+", " ", title.lower().replace("ё", "е"))
    return {w for w in text.split() if len(w) >= 4 and w not in BOILERPLATE}


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.storage = Storage(cfg.db_path)
        self.bot: Bot | None = None
        if not cfg.dry_run and cfg.bot_token:
            self.bot = Bot(
                token=cfg.bot_token,
                default=DefaultBotProperties(parse_mode=ParseMode.HTML),
            )
        self.sender = Sender(self.bot, dry_run=cfg.dry_run)
        self.mogilev = MogilevInParser(cfg.lookahead_days)
        self.mdrama = MdramaParser(max(cfg.lookahead_days, 60))
        self.seats = SeatsParser()
        self.starlight = StarlightParser()
        self.tour = TourParser(cfg.tour_api_url, cfg.tour_artist_name, cfg.tour_api_token)
        self.seat_menus: dict[str, list[dict]] = {}
        self.scan_lock = asyncio.Lock()
        self.tour_lock = asyncio.Lock()
        self._seed_keywords()
        self._seed_tour()

    def _seed_keywords(self) -> None:
        for word in self.cfg.hot_keywords:
            self.storage.add_keyword(word, hot=True)
        for word in self.cfg.watch_keywords:
            self.storage.add_keyword(word, hot=False)
        if self.cfg.target_chat_id:
            self.storage.add_chat(self.cfg.target_chat_id, "TARGET_CHAT_ID")

    def _seed_tour(self) -> None:
        """Per-chat tour subscription is explicit; only the main chat starts enabled."""
        chat_id = self.cfg.target_chat_id
        if chat_id and not self.storage.tour_has_chat(chat_id):
            self.storage.tour_subscribe(chat_id, self.cfg.tour_default_mode)

    def chat_ids(self) -> list[int]:
        ids = self.storage.chats()
        if self.cfg.target_chat_id and self.cfg.target_chat_id not in ids:
            ids.append(self.cfg.target_chat_id)
        return ids or ([0] if self.cfg.dry_run else [])

    def words(self) -> tuple[list[str], list[str]]:
        kws = self.storage.keywords()
        return (
            [w for w, hot in kws if hot],
            [w for w, hot in kws if not hot],
        )

    async def collect_all(self, http: aiohttp.ClientSession) -> list[Event]:
        results = await asyncio.gather(
            self.mogilev.collect(http),
            self.mdrama.collect(http),
            self.seats.collect(http),
            self.starlight.collect(http),
            return_exceptions=True,
        )
        seat_map = results[2] if isinstance(results[2], dict) else {}
        star_map = results[3] if isinstance(results[3], dict) else {}
        events: list[Event] = []
        for res in results:
            if isinstance(res, Exception):
                log.warning("Источник упал: %s", res)
            elif isinstance(res, list):
                events.extend(res)

        # Склейка: сначала по источнику+id, затем похожие названия разных источников.
        by_key: dict[str, Event] = {}
        for e in events:
            base = by_key.get(e.key)
            if base is None:
                by_key[e.key] = e
                continue
            for s in e.sessions:
                self._merge_session(base.sessions, s)
            if not base.image_url and e.image_url:
                base.image_url = e.image_url
            if not base.ticket_url and e.ticket_url:
                base.ticket_url = e.ticket_url

        merged = list(by_key.values())
        city_events = [e for e in merged if e.source == "mogilev.in"]
        for ann in [e for e in merged if e.source == "mdrama.by"]:
            # The theatre announcement is merged only into a city event that
            # actually plays in the drama theatre.  Otherwise an ice show
            # named "Аладдин" swallows the theatre performance of the same name.
            twin = None
            best_score = 0
            ann_words = title_words(ann.title)
            if ann_words:
                for c in city_events:
                    common = ann_words & title_words(c.title)
                    if not (len(common) >= 2 or (common and max(map(len, common)) >= 5)):
                        continue
                    if not self._plays_in_theatre(c):
                        continue
                    score = len(common) * 10 + max(map(len, common))
                    if score > best_score:
                        best_score = score
                        twin = c
            if twin is not None:
                for s in ann.sessions:
                    self._merge_session(twin.sessions, s)
                if not twin.image_url and ann.image_url:
                    twin.image_url = ann.image_url
                if not twin.ticket_url and ann.ticket_url:
                    twin.ticket_url = ann.ticket_url
                if not twin.description and ann.description:
                    twin.description = ann.description
                merged.remove(ann)

        # Theatre: attach the real Megamag booking widget (seat selection ->
        # order.php), not the old seance.php wrapper or the theatre home page.
        matched_keys: set[str] = set()
        for event in merged:
            is_theatre = event.source == "mdrama.by" or (
                event.category.startswith("🎭") and self._plays_in_theatre(event)
            )
            entry = SeatsParser.match_entry(event.title, seat_map) if is_theatre else None
            matched = entry[1] if entry else None
            if not matched and event.category.startswith("🎬"):
                matched = StarlightParser.match(event.title, star_map)
            if matched:
                if entry:
                    matched_keys.add(entry[0])
                available = bookable_seances(matched)
                event.seances = available or matched
                if available:
                    event.seat_url = available[0]["url"]
                    if entry:
                        # The seat list is the authority on dates and start
                        # times: it also has January shows the calendar lacks.
                        event.sessions = self._sessions_from_seances(
                            available, event.sessions
                        )
                        current = (event.ticket_url or "").lower()
                        if not current or ("megamag.by" in current and "widget" not in current):
                            event.ticket_url = event.seat_url
            if not event.image_url:
                event.image_url = GENERIC_POSTER

        # Performances that are on sale but not yet in any city/theatre feed
        # (e.g. January dates) still deserve a card with a real ticket link.
        for name, links in seat_map.items():
            if name in matched_keys or not links:
                continue
            extra = self._event_from_seat_list(name, links)
            if extra is not None:
                merged.append(extra)

        return merged

    @staticmethod
    def _plays_in_theatre(event: Event) -> bool:
        venues = [(s.venue or "").lower() for s in event.sessions]
        if any("драмтеатр" in venue for venue in venues):
            return True
        # No venue information yet (some city listings) — allow a title match.
        return not any(venue for venue in venues)

    @staticmethod
    def _merge_session(target: list[Session], new: Session) -> None:
        """Merge sessions of the same date instead of duplicating them."""
        for current in target:
            if current.date and new.date and current.date == new.date:
                for value in new.times:
                    if value and value not in current.times:
                        current.times.append(value)
                current.times.sort()
                current_venue = (current.venue or "").lower()
                if new.venue and (
                    not current_venue
                    or ("·" in new.venue and "·" not in current_venue)
                    or (
                        "драмтеатр" in new.venue.lower()
                        and "драмтеатр" not in current_venue
                    )
                ):
                    current.venue = new.venue
                if not current.price and new.price:
                    current.price = new.price
                if not current.note and new.note:
                    current.note = new.note
                return
        target.append(new)

    @classmethod
    def _sessions_from_seances(
        cls, seances: list[dict], existing: list[Session]
    ) -> list[Session]:
        """Rebuild the schedule from the booking list, keeping room and price."""
        by_day: dict[date, Session] = {}
        for session in existing:
            if session.date is None:
                continue
            day = session.date
            by_day[day] = Session(
                date_label=f"{day.day} {MONTHS[day.month]}",
                date=day,
                venue=session.venue,
                price=session.price,
            )
        for link in seances:
            iso = link.get("iso")
            if not iso:
                continue
            try:
                day = date.fromisoformat(iso)
            except ValueError:
                continue
            session = by_day.get(day)
            if session is None:
                session = Session(
                    date_label=f"{day.day} {MONTHS[day.month]}",
                    date=day,
                    venue="Могилёвский драмтеатр",
                )
                by_day[day] = session
            value = (link.get("time") or "").strip()
            if value and value not in session.times:
                session.times.append(value)
        sessions = sorted(by_day.values(), key=lambda s: s.date or date.max)
        for session in sessions:
            session.times.sort()
        return sessions

    def _event_from_seat_list(self, name: str, links: list[dict]) -> Event | None:
        available = bookable_seances(links)
        if not available:
            return None
        title = re.sub(r"\s*\d{1,2}\+$", "", re.sub(r"\s+", " ", name)).strip()
        by_day: dict[date, Session] = {}
        for link in available:
            day = parse_seance_date(link.get("date", ""))
            if day is None:
                continue
            session = by_day.get(day)
            if session is None:
                session = Session(
                    date_label=f"{day.day} {MONTHS[day.month]}",
                    date=day,
                    venue="Могилёвский драмтеатр",
                )
                by_day[day] = session
            time_value = (link.get("time") or "").strip()
            if time_value and time_value not in session.times:
                session.times.append(time_value)
        if not by_day:
            return None
        sessions = sorted(by_day.values(), key=lambda s: s.date or date.max)
        for session in sessions:
            session.times.sort()
        ticket = available[0]["url"]
        return Event(
            source="megamag.by",
            event_id=re.sub(r"\W+", "-", title.lower()).strip("-")[:60],
            title=title,
            category="🎭 Спектакли",
            url=ticket,
            image_url=self.mdrama.poster_for(title) or GENERIC_POSTER,
            sessions=sessions,
            ticket_url=ticket,
            seat_url=ticket,
            seances=available,
        )

    async def enrich_for(self, http: aiohttp.ClientSession, events: list[Event]) -> None:
        hot, watch = self.words()
        targets = []
        for e in events:
            is_hot, hits = match_keywords(e, hot, watch)
            if e.source != "mogilev.in":
                continue
            if hits and e.category.startswith(("🎭", "🎪", "🎬")):
                targets.append(e)
        await asyncio.gather(*(self.mogilev.enrich(http, e) for e in targets), return_exceptions=True)

    async def scan(self, digest: bool = False) -> None:
        async with self.scan_lock:
            async with aiohttp.ClientSession() as http:
                events = await self.collect_all(http)
                await self.enrich_for(http, events)

            for event in events:
                if event.seat_url:
                    first = event.sessions[0].date_label if event.sessions else ""
                    self.storage.save_seat(event.key, event.title, event.seat_url,
                                           first, event.seances)

            hot, watch = self.words()
            pending = load_pending()
            chats = self.chat_ids()
            sent = 0

            for event in events:
                is_hot, hits = match_keywords(event, hot, watch)
                if not hits:
                    continue
                status = detect_status(event.description + " " + event.title)
                for card in build_cards(event, is_hot, hits, status):
                    state = self.storage.check(card.key, card.date_label,
                                               card.fingerprint(), card.status)
                    if state == "same" or self.storage.is_ignored(card.key):
                        continue
                    prefix = "🔥 новая дата" if state == "new" else "♻️ обновление"
                    log.info("%s: %s — %s", prefix, card.title, card.date_label)

                    if is_hot:
                        ok_any = False
                        for chat_id in chats:
                            ok = await self.send_card_with_seat(chat_id, card)
                            ok_any = ok_any or ok
                            sent += int(ok)
                        if not ok_any:
                            self.storage.reset(card.key, card.date_label)
                    elif not digest:
                        pending.append(card)

            save_pending(pending)
            log.info("Скан завершён: событий %s, отправлено карт %s, в дайджесте %s",
                     len(events), sent, len(pending))

    async def send_digest(self, days: int = 1) -> None:
        pending = load_pending()
        today = datetime.now(MSK).date()
        limit = today + timedelta(days=days - 1)

        # Всегда пересобираем афишу: /now после предыдущего /now не должен
        # показывать «ничего не нашлось», а карточки получают свежие постеры.
        async with aiohttp.ClientSession() as http:
            events = await self.collect_all(http)
            await self.enrich_for(http, events)
        hot, watch = self.words()
        for e in events:
            is_hot, hits = match_keywords(e, hot, watch)
            if not hits:
                continue
            status = detect_status(e.description + " " + e.title)
            for card in build_cards(e, is_hot, hits, status):
                if card.date and card.date <= limit and card not in pending:
                    pending.append(card)

        # Убираем прошедшие даты и дубликаты.
        fresh: list[Card] = []
        seen_cards: set[str] = set()
        for c in pending:
            if c.date and c.date < today:
                continue
            fp = (c.key, c.date_label)
            if fp in seen_cards:
                continue
            seen_cards.add(fp)
            fresh.append(c)

        label = "сегодня" if days == 1 else f"ближайшие {days} дней"

        # Одна подробная карточка на событие: постер, время, цена, краткое
        # описание и ссылка на билеты. Без компактного списка-простыни.
        by_event: dict[str, Card] = {}
        for c in fresh:
            if c.key not in by_event:
                by_event[c.key] = c
        cards = sorted(
            by_event.values(),
            key=lambda c: (not c.hot, not c.priority, c.date or date.max),
        )[:20]

        for chat_id in self.chat_ids():
            await self.sender.send_text(
                chat_id,
                f"📋 <b>Афиша на {html_mod.escape(label)}</b> — {len(fresh)} событий.\n"
                "Ниже все события подробно: постер, время, цена и ссылка на билеты.",
            )
            for card in cards:
                await self.send_card_with_seat(chat_id, card)
            if len(by_event) > len(cards):
                await self.sender.send_text(
                    chat_id,
                    f"Показаны первые {len(cards)} событий. Остальные {len(by_event) - len(cards)} "
                    "появятся в следующем дайджесте или по команде /week.",
                )

        save_pending([])

    async def ping_self(self) -> None:
        """Keep the free Render web service awake (it sleeps after 15m idle)."""
        if not self.cfg.self_ping_url:
            return
        try:
            async with aiohttp.ClientSession() as http:
                async with http.get(self.cfg.self_ping_url, timeout=aiohttp.ClientTimeout(total=10)):
                    pass
        except Exception as exc:
            log.debug("self-ping failed: %s", exc)

    async def send_card_with_seat(self, chat_id: int, card: Card,
                                  with_seat: bool = True) -> bool:
        """Poster card first, fresh seat-map screenshot right after it."""
        if with_seat and card.seat_url:
            seats = await grab_seat_screenshot(card.seat_url)
            if seats:
                poster = await self.sender._poster(card.image_url)
                if poster:
                    return await self.sender.send_album(
                        chat_id, poster, seats, render_card(card),
                        self.sender.keyboard(card),
                    )
        return await self.sender.send_card(chat_id, card)

    async def send_seat_screen(self, chat_id: int, key: str | None = None,
                               query: str = "") -> None:
        """Send a fresh screenshot of the interactive seat map on demand."""
        row = self.storage.seat(key) if key else None
        if row is None and query:
            words = {w for w in re.split(r"\W+", query.lower()) if len(w) >= 4}
            for candidate in self.storage.seats():
                if any(w in candidate["title"].lower() for w in words):
                    row = candidate
                    break
        if row is None:
            rows = self.storage.seats()
            row = rows[0] if rows else None
        if row is None:
            await self.sender.send_text(chat_id, "Пока нет событий со схемой зала.")
            return

        available = bookable_seances(row.get("seances") or [])
        if not available:
            await self.sender.send_text(
                chat_id,
                f"🪑 {html_mod.escape(row['title'])}\n"
                "На ближайшие даты онлайн-бронирование закрыто — показываю следующую дату.",
            )
            return
        row = {**row, "seances": available, "url": available[0]["url"],
               "date_label": available[0].get("date", row.get("date_label", ""))}

        data = await grab_seat_screenshot(row["url"])
        caption = (
            f"🪑 <b>Схема зала</b> · {html_mod.escape(row['title'])}\n"
            f"📅 {html_mod.escape(row['date_label'])}\n"
            "<i>Актуально на момент запроса</i>"
        )
        if data:
            await self.sender.send_photo_bytes(chat_id, data, caption)
        else:
            await self.sender.send_text(
                chat_id,
                f"{caption}\nСхема не загрузилась, откройте её напрямую: {row['url']}",
            )


    # ---------- The Neighbourhood tour ----------
    def tour_keyboard(self, event: TourEvent) -> InlineKeyboardMarkup:
        buttons: list[InlineKeyboardButton] = []
        if event.ticket_url:
            label = {
                "available": "🎟 Купить билет",
                "not_yet": "🔔 Уведомить о продаже",
                "waitlist": "⏳ Лист ожидания",
                "soldout": "🚫 Распродано",
            }.get(event.effective_status, "🎟 Билеты")
            buttons.append(InlineKeyboardButton(text=label, url=event.ticket_url))
        if event.vip_url and event.vip_button:
            buttons.append(InlineKeyboardButton(text=f"💎 {event.vip_button}", url=event.vip_url))
        buttons.append(InlineKeyboardButton(text="📄 Официальный тур", url=SITE_URL))
        rows = [buttons[:2], buttons[2:4]]
        rows.append([
            InlineKeyboardButton(text="🇰🇿 Только Казахстан", callback_data="tourmode:kz"),
            InlineKeyboardButton(text="🌍 Все даты", callback_data="tourmode:all"),
        ])
        rows.append([InlineKeyboardButton(text="🔕 Отписаться от тура", callback_data="tourmode:off")])
        return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])

    async def send_tour_event(self, chat_id: int, event: TourEvent, reason: str = "") -> bool:
        return await self.sender.send_text(
            chat_id, render_tour_event(event, reason), self.tour_keyboard(event)
        )

    async def send_tour_list(self, chat_id: int, kz_only: bool = False,
                             events: list[TourEvent] | None = None) -> None:
        stale = False
        if events is None:
            try:
                async with aiohttp.ClientSession() as http:
                    events = await self.tour.collect(http)
                await self.verify_tour_sales(events)
                self.storage.save_tour_cache([e.to_dict() for e in events])
            except Exception as exc:
                log.warning("Тур: API не ответил, берём кеш: %s", exc)
                events = [TourEvent.from_dict(x) for x in self.storage.load_tour_cache()]
                for event in events:
                    # Old cache may predate the real sale-page check; never
                    # claim "tickets available" for Kazakhstan without it.
                    if event.is_kz and event.ticket_status not in {
                        "available", "not_yet", "soldout"
                    }:
                        event.status = "unknown"
                stale = True
        if not events:
            raise RuntimeError("нет ни свежих, ни сохранённых дат тура")
        text = render_tour_list(events, kz_only=kz_only)
        if stale:
            text += "\n\n<i>⚠️ Сервис тура сейчас недоступен — показаны последние сохранённые даты.</i>"
        await self.sender.send_text(chat_id, text)

    async def verify_tour_sales(self, events: list[TourEvent]) -> None:
        """Seated can say 'Tickets' when sales are not actually open."""
        if not self.cfg.tour_verify_sales:
            return
        today = datetime.now(MSK).date()
        kz_or_soon = []
        others = []
        for event in events:
            if event.status != "available" or event.ticket_status in {
                "available", "not_yet", "soldout"
            }:
                continue
            if event.date and event.date < today:
                continue
            (kz_or_soon if event.is_kz else others).append(event)
        targets = kz_or_soon
        if self.cfg.tour_verify_others:
            targets = targets + others[: self.cfg.tour_verify_limit]
        for event in targets:
            info = await resolve_ticket_url(event.ticket_url)
            event.ticket_status = info.get("status", "unknown")
            event.sale_note = info.get("note", "")
            event.ticket_final_url = info.get("final_url", "")

    async def scan_tour(self, announce: bool = True) -> list[TourEvent]:
        """Independent poll: new dates, new shows in KZ and ticket status changes."""
        async with self.tour_lock:
            try:
                async with aiohttp.ClientSession() as http:
                    events = await self.tour.collect(http)
                await self.verify_tour_sales(events)
                self.storage.save_tour_cache([e.to_dict() for e in events])
            except Exception as exc:
                log.warning("Тур: опрос пропущен, API недоступен: %s", exc)
                return []

            first_run = self.storage.tour_count() == 0
            today = datetime.now(MSK).date()
            alerts: list[tuple[TourEvent, str]] = []
            for event in events:
                if event.date and event.date < today:
                    continue
                old = self.storage.tour_state(event.event_id)
                state = self.storage.tour_check(event.as_row())
                if not announce or state == "same" or first_run:
                    continue

                if state == "new":
                    reason = ("🆕 Новый концерт в Казахстане" if event.is_kz
                              else "🆕 Новая дата тура")
                elif old and old["status"] != event.effective_status:
                    if event.effective_status == "available":
                        reason = "🎟 Открылась продажа билетов!"
                    elif event.effective_status == "not_yet":
                        reason = "⏳ Продажа ещё не открыта"
                    elif event.effective_status == "waitlist":
                        reason = "⏳ Билеты закончились — открыт лист ожидания"
                    elif event.effective_status == "soldout":
                        reason = "🚫 Билеты распроданы"
                    else:
                        reason = f"🔔 Статус изменился: {event.status_label}"
                else:
                    reason = "♻️ Обновились детали концерта"
                alerts.append((event, reason))

            if first_run and announce:
                kz = sum(1 for e in events if e.is_kz and (not e.date or e.date >= today))
                summary = (
                    "🎸 <b>Включил отдельное слежение за туром The Neighbourhood</b>\n"
                    f"• Даты в Казахстане: {kz}\n• Всего дат: {len(events)}\n"
                    "Буду мгновенно писать о новых концертах и появлении билетов.\n"
                    "Настроить подписку: /tour sub, /tour subkz, /tour unsub"
                )
                for chat_id, _ in self.storage.tour_subscribers():
                    await self.sender.send_text(chat_id, summary, InlineKeyboardMarkup(
                        inline_keyboard=[[
                            InlineKeyboardButton(text="🇰🇿 Только Казахстан", callback_data="tourmode:kz"),
                            InlineKeyboardButton(text="🌍 Все даты", callback_data="tourmode:all"),
                        ], [InlineKeyboardButton(text="🔕 Отписаться", callback_data="tourmode:off")]]
                    ))

            for event, reason in alerts:
                for chat_id, mode in self.storage.tour_subscribers():
                    if mode == "kz" and not event.is_kz:
                        continue
                    await self.send_tour_event(chat_id, event, reason)
                log.info("Тур: %s — %s (%s)", event.date_label, event.place, reason)

            if announce and not first_run and not alerts:
                log.debug("Тур: изменений нет (%s дат)", len(events))
            return events


# ---------- Telegram handlers ----------
@dp.message(Command("start"))
async def cmd_start(message: Message) -> None:
    app: App = dp["app"]
    app.storage.add_chat(message.chat.id, message.chat.title or "")
    await message.answer(
        "👋 Привет! Буду присылать афишу Могилёва с постерами, ценой и ссылкой на билеты.\n\n"
        "Чтобы получать алерты в группе — добавь меня туда и напиши /connect.\n"
        "Посмотреть, как это выглядит: /now\n" + HELP.split("\n\n", 1)[1]
    )


@dp.message(Command("connect"))
async def cmd_connect(message: Message) -> None:
    app: App = dp["app"]
    app.storage.add_chat(message.chat.id, message.chat.title or "")
    await message.answer("✅ Подключил этот чат. Сюда придут алерты и дайджест.")


@dp.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP)


@dp.message(Command("tour"))
async def cmd_tour(message: Message, command: CommandObject) -> None:
    app: App = dp["app"]
    arg = (command.args or "").strip().lower()
    chat_id = message.chat.id

    if arg in {"sub", "on", "all"}:
        app.storage.add_chat(chat_id, message.chat.title or "")
        app.storage.tour_subscribe(chat_id, "all")
        await message.answer("🌍 Подписал на все даты тура The Neighbourhood — "
                             "пришлю новые концерты и открытие продажи билетов.")
        return
    if arg in {"subkz", "kzsub", "kazakhstan"}:
        app.storage.add_chat(chat_id, message.chat.title or "")
        app.storage.tour_subscribe(chat_id, "kz")
        await message.answer("🇰🇿 Подписал только на концерты в Казахстане. "
                             "Остальные даты можно посмотреть командой /tour.")
        return
    if arg in {"unsub", "off"}:
        app.storage.tour_subscribe(chat_id, "off")
        await message.answer("🔕 Отписал от алертов по туру. Вернуть: /tour sub")
        return

    kz_only = arg in {"kz", "kaz", "казахстан"}
    await message.answer("Собираю даты тура…")
    try:
        await app.send_tour_list(chat_id, kz_only=kz_only)
    except Exception as exc:
        log.warning("Не получили даты тура: %s", exc)
        await message.answer("Не удалось получить даты тура. Попробую ещё раз при следующем опросе.")


@dp.message(Command("kz"))
@dp.message(Command("kazakhstan"))
async def cmd_kz(message: Message, command: CommandObject) -> None:
    """Dedicated Kazakhstan shortcut: /kz, /kz sub, /kz unsub."""
    app: App = dp["app"]
    arg = (command.args or "").strip().lower()
    chat_id = message.chat.id

    if arg in {"sub", "on", "follow", "watch"}:
        app.storage.add_chat(chat_id, message.chat.title or "")
        app.storage.tour_subscribe(chat_id, "kz")
        await message.answer(
            "🇰🇿 Включил слежение только за Казахстаном.\n"
            "Пришлю новую дату, старт продаж и появление билетов. "
            "Отключить: /kz unsub"
        )
        return
    if arg in {"unsub", "off", "stop"}:
        app.storage.tour_subscribe(chat_id, "off")
        await message.answer("🔕 Отключил алерты по туру. Вернуть: /kz sub")
        return

    await message.answer("Собираю даты The Neighbourhood в Казахстане…")
    try:
        await app.send_tour_list(chat_id, kz_only=True)
    except Exception as exc:
        log.warning("Не получили даты тура по Казахстану: %s", exc)
        await message.answer(
            "Не удалось получить даты по Казахстану. "
            "Повторю при следующем опросе."
        )


@dp.callback_query(F.data.startswith("tourmode:"))
async def on_tour_mode(call: CallbackQuery) -> None:
    app: App = dp["app"]
    mode = (call.data or "").split(":", 1)[1]
    app.storage.tour_subscribe(call.message.chat.id, mode)
    labels = {
        "all": "🌍 Все даты тура",
        "kz": "🇰🇿 Только Казахстан",
        "off": "🔕 Алерты по туру выключены",
    }
    await call.answer(labels.get(mode, "Подписка обновлена"), show_alert=False)


@dp.message(Command("now"))
async def cmd_now(message: Message) -> None:
    app: App = dp["app"]
    await message.answer("Собираю афишу на сегодня…")
    await app.send_digest(days=1)


@dp.message(Command("week"))
async def cmd_week(message: Message) -> None:
    app: App = dp["app"]
    await message.answer("Собираю афишу на неделю…")
    await app.send_digest(days=7)


@dp.message(Command("watch"))
async def cmd_watch(message: Message) -> None:
    app: App = dp["app"]
    kws = app.storage.keywords()
    hot = [(w, h) for w, h in kws if h]
    other = [(w, h) for w, h in kws if not h]
    await message.answer(render_watchlist(hot, other))


@dp.message(Command("status"))
async def cmd_status(message: Message) -> None:
    app: App = dp["app"]
    stats = app.storage.stats()
    chats = app.chat_ids()
    await message.answer(
        f"🤖 Статус\n• Событий в базе: {stats['events']}\n"
        f"• Чатов: {stats['chats']}\n• Слов: {stats['keywords']}\n"
        f"• Опрос каждые {app.cfg.poll_minutes} мин\n"
        f"• Дайджест: {app.cfg.digest_hour:02d}:{app.cfg.digest_minute:02d}\n"
        f"• В очереди дайджеста: {len(load_pending())}\n"
        f"• Тур The Neighbourhood: {stats['tour_events']} дат, "
        f"{stats['tour_subs']} подписчиков (опрос каждые {app.cfg.tour_poll_minutes} мин)\n"
        f"• Подписка этого чата: {app.storage.tour_mode(message.chat.id)}"
    )


@dp.message(Command("seat"))
async def cmd_seat(message: Message, command: CommandObject) -> None:
    app: App = dp["app"]
    query = (command.args or "").strip()
    await message.answer("Делаю актуальный скрин схемы зала…")
    for chat_id in app.chat_ids():
        await app.send_seat_screen(chat_id, query=query)


@dp.message(Command("mute"))
async def cmd_mute(message: Message) -> None:
    app: App = dp["app"]
    app.storage.mute_chat(message.chat.id, False)
    await message.answer("🔕 Выключил рассылку в этом чате. Включить: /unmute")


@dp.message(Command("unmute"))
async def cmd_unmute(message: Message) -> None:
    app: App = dp["app"]
    app.storage.add_chat(message.chat.id, message.chat.title or "")
    await message.answer("🔔 Рассылка включена.")


@dp.message(F.text)
async def cmd_text(message: Message) -> None:
    app: App = dp["app"]
    raw = (message.text or "").strip()
    cmd, _, arg = raw.partition(" ")
    cmd = cmd.split("@")[0].lower()

    if cmd in ("/add", "/add!"):
        if not arg.strip():
            await message.answer("Напишите слово, например: <code>/add чайка</code>")
            return
        app.storage.add_keyword(arg.strip(), hot=(cmd == "/add!"))
        mode = "мгновенно" if cmd == "/add!" else "в дайджест"
        await message.answer(f"✅ Слежу за «{arg.strip()}» — {mode}. /watch")
    elif cmd == "/seat":
        await message.answer("Делаю актуальный скрин схемы зала…")
        for chat_id in app.chat_ids():
            await app.send_seat_screen(chat_id, query=arg.strip())
    elif cmd == "/del":
        if app.storage.remove_keyword(arg.strip()):
            await message.answer(f"🗑 Убрал «{arg.strip()}». /watch")
        else:
            await message.answer("Такого слова нет. /watch")


@dp.my_chat_member()
async def on_chat_member(event: ChatMemberUpdated) -> None:
    app: App = dp["app"]
    status = event.new_chat_member.status
    if status in {"member", "administrator", "creator"}:
        app.storage.add_chat(event.chat.id, event.chat.title or "")
        await app.bot.send_message(
            event.chat.id,
            "👋 Привет! Подключился к этой группе. Алерты и дайджест придут сюда.\n"
            "Настроить слова: /watch. Подписка на тур The Neighbourhood: /tour sub "
            "(или /tour subkz только для Казахстана)",
        )


@dp.callback_query(F.data.startswith("seat:"))
async def on_seat(call: CallbackQuery) -> None:
    app: App = dp["app"]
    key = (call.data or "").split(":", 1)[1]
    row = app.storage.seat(key)
    seances = bookable_seances((row or {}).get("seances") or [])
    if not seances:
        await call.answer("На ближайшие даты бронирование уже закрыто", show_alert=False)
        return
    app.seat_menus[key] = seances[:12]
    buttons = [
        InlineKeyboardButton(
            text=f"{s.get('date') or 'дата'} · {s.get('time') or 'сеанс'}",
            callback_data=f"seatdate:{key}:{i}",
        )
        for i, s in enumerate(app.seat_menus[key])
    ]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton(text="← Назад", callback_data=f"seatback:{key}")])
    await call.answer("Выберите дату", show_alert=False)
    try:
        await call.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        await call.message.answer(
            "🪑 <b>Выберите дату</b> — пришлю схему именно этого сеанса:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )


@dp.callback_query(F.data.startswith("seatback:"))
async def on_seat_back(call: CallbackQuery) -> None:
    app: App = dp["app"]
    key = (call.data or "").split(":", 1)[1]
    row = app.storage.seat(key) or {}
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🪑 Схема зала", url=row.get("url", "https://starcinema.by")),
        InlineKeyboardButton(text="📸 Скрин мест", callback_data=f"seat:{key}"),
    ]])
    await call.answer("Назад", show_alert=False)
    try:
        await call.message.edit_reply_markup(reply_markup=markup)
    except Exception:
        pass


@dp.callback_query(F.data.startswith("seatdate:"))
async def on_seat_date(call: CallbackQuery) -> None:
    app: App = dp["app"]
    _, key, index = (call.data or "").split(":", 2)
    row = app.storage.seat(key)
    seances = app.seat_menus.get(key) or bookable_seances((row or {}).get("seances") or [])
    try:
        seance = seances[int(index)]
    except (ValueError, IndexError):
        await call.answer("Меню обновилось — выберите дату заново", show_alert=False)
        fallback = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📸 Скрин мест", callback_data=f"seat:{key}"),
        ]])
        await call.message.edit_reply_markup(reply_markup=fallback)
        return
    await call.answer("Делаю скрин мест…", show_alert=False)
    caption = (
        f"🪑 <b>Схема зала</b> · {html_mod.escape((row or {}).get('title', ''))}\n"
        f"📅 {html_mod.escape(seance.get('date', ''))} · {html_mod.escape(seance.get('time', ''))}\n"
        "<i>Актуально на момент запроса</i>"
    )
    data = await grab_seat_screenshot(seance["url"])
    for chat_id in app.chat_ids():
        if data:
            await app.sender.send_photo_bytes(chat_id, data, caption)
        else:
            await app.sender.send_text(chat_id, f"{caption}\n{seance['url']}")


@dp.callback_query(F.data.startswith("ignore:"))
async def on_ignore(call: CallbackQuery) -> None:
    app: App = dp["app"]
    key = (call.data or "").split(":", 1)[1]
    app.storage.ignore(key)
    await call.answer("Скрыл это событие ✅", show_alert=False)
    try:
        await call.message.delete()
    except Exception:
        pass


async def run_once(app: App) -> None:
    await app.scan()
    await app.send_digest(days=1)
    tour_events = await app.scan_tour()
    if app.cfg.dry_run:
        await app.send_tour_list(0, events=tour_events or None)


async def run_bot(app: App) -> None:
    from aiohttp import web
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    # Minimal health endpoint so Koyeb/Render keep the service "healthy".
    health_app = web.Application()
    health_app.router.add_get("/", lambda request: web.Response(text="ok"))
    runner = web.AppRunner(health_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "8080"))).start()

    await app.bot.set_my_commands([
        BotCommand(command="start", description="Запуск"),
        BotCommand(command="now", description="Афиша на сегодня"),
        BotCommand(command="week", description="Афиша на неделю"),
        BotCommand(command="watch", description="Слова слежения"),
        BotCommand(command="add", description="Добавить слово"),
        BotCommand(command="del", description="Удалить слово"),
        BotCommand(command="status", description="Статус"),
        BotCommand(command="seat", description="Скрин свободных мест"),
        BotCommand(command="tour", description="Тур The Neighbourhood"),
        BotCommand(command="kz", description="Казахстан: даты и билеты"),
        BotCommand(command="help", description="Справка"),
    ])
    dp["app"] = app

    scheduler = AsyncIOScheduler()
    scheduler.add_job(app.scan, IntervalTrigger(minutes=app.cfg.poll_minutes),
                      id="scan", replace_existing=True, max_instances=1)
    scheduler.add_job(app.send_digest, CronTrigger(
        hour=app.cfg.digest_hour, minute=app.cfg.digest_minute),
        kwargs={"days": 1}, id="digest", replace_existing=True, max_instances=1)
    scheduler.add_job(app.scan_tour, IntervalTrigger(minutes=app.cfg.tour_poll_minutes),
                      id="tour", replace_existing=True, max_instances=1)
    if app.cfg.self_ping_url:
        scheduler.add_job(app.ping_self, IntervalTrigger(minutes=5),
                          id="self_ping", replace_existing=True, max_instances=1)
    scheduler.start()

    log.info("Бот запущен. Опрос каждые %s мин, дайджест в %02d:%02d",
             app.cfg.poll_minutes, app.cfg.digest_hour, app.cfg.digest_minute)
    try:
        await app.scan()
        await dp.start_polling(app.bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        scheduler.shutdown(wait=False)
        await app.sender.close()
        await app.bot.session.close()
        await runner.cleanup()


async def amain(cfg: Config) -> None:
    if not cfg.dry_run and not cfg.once and not acquire_single_instance():
        log.info("Бот уже запущен — второй экземпляр не создаём.")
        return
    app = App(cfg)
    if cfg.once or cfg.dry_run:
        try:
            await run_once(app)
        finally:
            await app.sender.close()
        return
    await run_bot(app)


def main() -> None:
    parser = argparse.ArgumentParser(description="Могилёв: афиша в Telegram")
    parser.add_argument("--once", action="store_true", help="один проход и выход")
    parser.add_argument("--dry-run", action="store_true", help="печатать в консоль, без токена")
    parser.add_argument("--env", default=".env", help="путь к .env")
    args = parser.parse_args()

    cfg = Config.from_env()
    if args.env != ".env":
        from config import load_dotenv
        load_dotenv(args.env)
        cfg = Config.from_env()
    cfg.once = cfg.once or args.once
    cfg.dry_run = cfg.dry_run or args.dry_run
    if cfg.dry_run:
        cfg.once = True

    # Windows-консоль часто работает в cp1251 и падает на эмодзи/стрелках.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    setup_logging(cfg.log_level)
    if not cfg.dry_run and not cfg.bot_token:
        log.error("Нет BOT_TOKEN. Запустите: python main.py --once --dry-run "
                  "или укажите токен в .env")
        sys.exit(1)

    try:
        asyncio.run(amain(cfg))
    except KeyboardInterrupt:
        log.info("Остановлено пользователем")


if __name__ == "__main__":
    main()
