"""Configuration for the Mogilev events bot."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def load_dotenv(path: str = ".env") -> None:
    """Minimal .env reader (no extra dependency needed)."""
    p = Path(path)
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"\''))


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).lower() in {"1", "true", "yes", "on"}


@dataclass
class Config:
    bot_token: str = ""
    target_chat_id: int | None = None
    poll_minutes: int = 10
    digest_hour: int = 9
    digest_minute: int = 0
    lookahead_days: int = 14
    db_path: str = "events.db"
    dry_run: bool = False
    once: bool = False
    log_level: str = "INFO"
    self_ping_url: str = ""
    # Отдельный трекинг тура The Neighbourhood (Казахстан + весь мир).
    tour_poll_minutes: int = 10
    tour_api_url: str = (
        "https://cdn.seated.com/api/public/v1/artists/"
        "d2e9696e-82f9-4cc2-9007-b1456b5f15d7/tour-events"
    )
    tour_api_token: str = "60c57301-98d9-4e48-b434-ccbe18371cbe"
    tour_verify_sales: bool = True
    tour_verify_others: bool = False
    tour_verify_limit: int = 3
    tour_artist_name: str = "The Neighbourhood — Wourld Tour II"
    tour_default_mode: str = "all"

    # Слова, при совпадении с которыми событие уходит МГНОВЕННО.
    hot_keywords: list[str] = field(default_factory=lambda: [
        "чайка",
        "гастрол",
        "гастро",
        "фестиваль",
        "премьер",
        "аншлаг",
        "мало билетов",
        "открыта продажа",
    ])

    # Обычное наблюдение — уходит в утренний дайджест.
    watch_keywords: list[str] = field(default_factory=lambda: [
        "спектакль", "театр", "балет", "опера",
        "концерт", "выставка", "кино", "фест",
    ])

    @classmethod
    def from_env(cls) -> "Config":
        load_dotenv()
        chat = os.getenv("TARGET_CHAT_ID", "").strip()
        return cls(
            bot_token=os.getenv("BOT_TOKEN", "").strip(),
            target_chat_id=int(chat) if chat.lstrip("-").isdigit() else None,
            poll_minutes=_int("POLL_MINUTES", 10),
            digest_hour=_int("DIGEST_HOUR", 9),
            digest_minute=_int("DIGEST_MINUTE", 0),
            lookahead_days=_int("LOOKAHEAD_DAYS", 14),
            db_path=os.getenv("DB_PATH", "events.db"),
            dry_run=_bool("DRY_RUN", False),
            once=_bool("ONCE", False),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            self_ping_url=os.getenv("SELF_PING_URL", "").strip(),
            tour_poll_minutes=_int("TOUR_POLL_MINUTES", 10),
            tour_api_url=os.getenv("TOUR_API_URL", "").strip() or (
                "https://cdn.seated.com/api/public/v1/artists/"
                "d2e9696e-82f9-4cc2-9007-b1456b5f15d7/tour-events"
            ),
            tour_api_token=os.getenv("TOUR_API_TOKEN", "").strip() or
                "60c57301-98d9-4e48-b434-ccbe18371cbe",
            tour_verify_sales=_bool("TOUR_VERIFY_SALES", True),
            tour_verify_others=_bool("TOUR_VERIFY_OTHERS", False),
            tour_verify_limit=_int("TOUR_VERIFY_LIMIT", 3),
            tour_artist_name=os.getenv("TOUR_ARTIST_NAME", "").strip() or
                "The Neighbourhood — Wourld Tour II",
            tour_default_mode=os.getenv("TOUR_DEFAULT_MODE", "all").strip().lower(),
        )

    @property
    def all_keywords(self) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for w in [*self.hot_keywords, *self.watch_keywords]:
            if w not in seen:
                seen.add(w)
                out.append(w)
        return out
