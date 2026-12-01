"""Delivery layer: Telegram messages, posters and console dry-run."""
from __future__ import annotations

import asyncio
import logging
import re
import time

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import (
    BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto,
)

from formatter import Card, render_card

log = logging.getLogger(__name__)


class Sender:
    def __init__(self, bot: Bot | None, dry_run: bool = False):
        self.bot = bot
        self.dry_run = dry_run
        self.http: aiohttp.ClientSession | None = None
        self._last_send = 0.0
        self._min_interval = 3.0  # ~20 сообщений в минуту — лимит группы

    async def _throttle(self) -> None:
        wait = self._min_interval - (time.monotonic() - self._last_send)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_send = time.monotonic()

    async def _call(self, method, *args, **kwargs):
        for attempt in range(4):
            await self._throttle()
            try:
                return await method(*args, **kwargs)
            except TelegramRetryAfter as exc:
                if attempt == 3:
                    raise
                await asyncio.sleep(int(exc.retry_after) + 1)
            except TelegramBadRequest as exc:
                m = re.search(r"Retry in (\d+)", str(exc))
                if not m or attempt == 3:
                    raise
                await asyncio.sleep(int(m.group(1)) + 1)

    async def _session(self) -> aiohttp.ClientSession:
        if self.http is None or self.http.closed:
            self.http = aiohttp.ClientSession(
                headers={"User-Agent": "Mozilla/5.0 (compatible; MogilevEventsBot/1.0)"},
                timeout=aiohttp.ClientTimeout(total=20),
            )
        return self.http

    async def close(self) -> None:
        if self.http and not self.http.closed:
            await self.http.close()

    @staticmethod
    def keyboard(card: Card) -> InlineKeyboardMarkup:
        links: list[InlineKeyboardButton] = []
        if card.ticket_url:
            links.append(InlineKeyboardButton(text="🎟 Купить билет", url=card.ticket_url))
        if card.seat_url:
            links.append(InlineKeyboardButton(text="🪑 Схема зала", url=card.seat_url))
        if card.url:
            links.append(InlineKeyboardButton(text="📄 На афише", url=card.url))

        if card.seat_url:
            links.append(InlineKeyboardButton(
                text="📸 Скрин мест", callback_data=f"seat:{card.key}"))

        rows = [links[:2]]
        if len(links) > 2:
            rows.append(links[2:4])
        if len(links) > 4:
            rows.append(links[4:])
        rows.append([InlineKeyboardButton(
            text="🚫 Не показывать", callback_data=f"ignore:{card.key}")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def download_bytes(self, url: str | None) -> bytes | None:
        if not url:
            return None
        if url.startswith("//"):
            url = "https:" + url
        try:
            session = await self._session()
            async with session.get(url) as r:
                r.raise_for_status()
                data = await r.read()
            return data if 0 < len(data) <= 8_000_000 else None
        except Exception as exc:
            log.warning("Не скачали изображение %s: %s", url, exc)
            return None

    async def _poster(self, url: str | None) -> BufferedInputFile | str | None:
        if not url:
            return None
        if url.startswith("//"):
            url = "https:" + url
        try:
            session = await self._session()
            async with session.get(url) as r:
                r.raise_for_status()
                data = await r.read()
            if len(data) > 8_000_000:
                return url
            filename = url.rsplit("/", 1)[-1].split("?")[0] or "poster.jpg"
            return BufferedInputFile(data, filename=filename)
        except Exception as exc:
            log.warning("Не скачали постер, отдаём URL напрямую %s: %s", url, exc)
            return url

    async def send_card(self, chat_id: int, card: Card) -> bool:
        caption = render_card(card)
        if self.dry_run or self.bot is None:
            print("\n" + "=" * 60)
            print(f"→ чат {chat_id} | {'🔥' if card.hot else '📢'} {card.date_label}")
            print(caption.replace("<b>", "").replace("</b>", "").replace("<i>", "").replace("</i>", ""))
            print("=" * 60)
            return True

        try:
            poster = await self._poster(card.image_url)
            markup = self.keyboard(card)
            if poster:
                await self._call(self.bot.send_photo, chat_id=chat_id, photo=poster,
                                 caption=caption, reply_markup=markup)
            else:
                await self._call(self.bot.send_message, chat_id=chat_id, text=caption,
                                 reply_markup=markup, disable_web_page_preview=False)
            return True
        except Exception as exc:
            log.warning("Не отправили карточку в чат %s: %s", chat_id, exc)
            return False

    async def send_album(self, chat_id: int, poster: BufferedInputFile | str,
                         seats: bytes, caption: str, reply_markup=None) -> bool:
        """Two separate photos in ONE Telegram message (an album/media group)."""
        if self.dry_run or self.bot is None:
            print("\n" + "=" * 60)
            print(f"→ чат {chat_id} [АЛЬБОМ: постер + схема] {caption[:150]}")
            print("=" * 60)
            return True
        try:
            media = [
                InputMediaPhoto(media=poster, caption=caption[:1000], parse_mode="HTML"),
                InputMediaPhoto(media=BufferedInputFile(seats, filename="seats.png")),
            ]
            sent = await self._call(self.bot.send_media_group, chat_id=chat_id, media=media)
            if reply_markup and sent:
                try:
                    await self._call(
                        self.bot.edit_message_reply_markup,
                        chat_id=chat_id,
                        message_id=sent[0].message_id,
                        reply_markup=reply_markup,
                    )
                except Exception as exc:
                    log.debug("Не прикрепили кнопки к альбому: %s", exc)
                    await self._call(
                        self.bot.send_message, chat_id=chat_id,
                        text="⬇️ Действия с событием:", reply_markup=reply_markup,
                    )
            return True
        except Exception as exc:
            log.warning("Не отправили альбом в чат %s: %s", chat_id, exc)
            return False

    async def send_combined(self, chat_id: int, data: bytes, caption: str,
                            reply_markup=None) -> bool:
        if self.dry_run or self.bot is None:
            print("\n" + "=" * 60)
            print(f"→ чат {chat_id} [постер+схема] {caption.replace('<b>','').replace('</b>','')}")
            print("=" * 60)
            return True
        try:
            await self._call(
                self.bot.send_photo,
                chat_id=chat_id,
                photo=BufferedInputFile(data, filename="event_seats.jpg"),
                caption=caption[:1000],
                reply_markup=reply_markup,
            )
            return True
        except Exception as exc:
            log.warning("Не отправили объединённую карточку в чат %s: %s", chat_id, exc)
            return False

    async def send_photo_bytes(self, chat_id: int, data: bytes, caption: str) -> bool:
        if self.dry_run or self.bot is None:
            print("\n" + "=" * 60)
            print(f"→ чат {chat_id} [скрин мест] {caption}")
            print("=" * 60)
            return True
        try:
            await self._call(
                self.bot.send_photo,
                chat_id=chat_id,
                photo=BufferedInputFile(data, filename="seats.png"),
                caption=caption[:1000],
            )
            return True
        except Exception as exc:
            log.warning("Не отправили скрин мест в чат %s: %s", chat_id, exc)
            return False

    async def send_text(self, chat_id: int, text: str, reply_markup=None) -> bool:
        if self.dry_run or self.bot is None:
            print("\n" + "=" * 60)
            print(f"→ чат {chat_id}")
            print(text.replace("<b>", "").replace("</b>", ""))
            print("=" * 60)
            return True
        try:
            parts = self._chunks(text, 3500)
            for index, part in enumerate(parts):
                markup = reply_markup if index == len(parts) - 1 else None
                await self._call(self.bot.send_message, chat_id=chat_id, text=part,
                                 disable_web_page_preview=True, reply_markup=markup)
            return True
        except Exception as exc:
            log.warning("Не отправили сообщение в чат %s: %s", chat_id, exc)
            return False

    @staticmethod
    def _chunks(text: str, size: int) -> list[str]:
        if len(text) <= size:
            return [text]
        out: list[str] = []
        current: list[str] = []
        length = 0
        for line in text.split("\n"):
            if length + len(line) + 1 > size and current:
                out.append("\n".join(current))
                current, length = [], 0
            current.append(line)
            length += len(line) + 1
        if current:
            out.append("\n".join(current))
        return out
