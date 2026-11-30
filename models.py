"""Data structures shared between parsers, filters and the bot."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from hashlib import sha1

MSK = timezone(offset=__import__("datetime").timedelta(hours=3), name="MSK")


@dataclass
class Session:
    date_label: str = ""
    date: date | None = None
    venue: str = ""
    price: str = ""
    times: list[str] = field(default_factory=list)
    note: str = ""


@dataclass
class Event:
    source: str
    event_id: str
    title: str
    category: str = "other"
    url: str = ""
    image_url: str | None = None
    sessions: list[Session] = field(default_factory=list)
    description: str = ""
    ticket_url: str | None = None
    seat_url: str | None = None
    seances: list[dict] = field(default_factory=list)
    fetched_at: datetime = field(default_factory=lambda: datetime.now(MSK))

    @property
    def key(self) -> str:
        return f"{self.source}:{self.event_id}"

    def fingerprint(self) -> str:
        payload = "|".join(
            f"{s.date_label}/{s.venue}/{s.price}/{','.join(s.times)}"
            for s in self.sessions
        )
        return sha1(f"{self.title}|{payload}".encode("utf-8")).hexdigest()

    def searchable_text(self) -> str:
        return " ".join([
            self.title,
            self.category,
            self.description,
            *(s.venue for s in self.sessions),
        ]).lower()
