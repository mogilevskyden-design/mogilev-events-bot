"""Small SQLite storage: dedup, chats, keywords, ignored events."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any


class Storage:
    def __init__(self, path: str = "events.db"):
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init()

    def _init(self) -> None:
        with self.lock, self.conn:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS seen (
                    key TEXT NOT NULL,
                    date_label TEXT NOT NULL,
                    title TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT '',
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    PRIMARY KEY (key, date_label)
                );
                CREATE TABLE IF NOT EXISTS chats (
                    chat_id INTEGER PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS keywords (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL DEFAULT 0,
                    word TEXT NOT NULL,
                    hot INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(chat_id, word)
                );
                CREATE TABLE IF NOT EXISTS ignored (
                    key TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS seat_cache (
                    key TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    date_label TEXT NOT NULL DEFAULT '',
                    seances TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE IF NOT EXISTS tour_events (
                    event_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT '',
                    date_label TEXT NOT NULL DEFAULT '',
                    fingerprint TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    place TEXT NOT NULL DEFAULT '',
                    is_kz INTEGER NOT NULL DEFAULT 0,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tour_chats (
                    chat_id INTEGER PRIMARY KEY,
                    mode TEXT NOT NULL DEFAULT 'off',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tour_cache (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
            """)
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(seat_cache)")}
            if "seances" not in cols:
                self.conn.execute("ALTER TABLE seat_cache ADD COLUMN seances TEXT NOT NULL DEFAULT '[]'")

    # ---------- dedup ----------
    def check(self, key: str, date_label: str, fingerprint: str, status: str) -> str:
        """Return 'new', 'changed' or 'same' and remember the current state."""
        now = datetime.now(timezone.utc).isoformat()
        with self.lock, self.conn:
            row = self.conn.execute(
                "SELECT fingerprint, status FROM seen WHERE key=? AND date_label=?",
                (key, date_label),
            ).fetchone()
            if row is None:
                result = "new"
                self.conn.execute(
                    "INSERT INTO seen(key,date_label,title,fingerprint,status,first_seen,last_seen) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (key, date_label, "", fingerprint, status, now, now),
                )
            else:
                changed = row["fingerprint"] != fingerprint
                status_changed = row["status"] != status
                result = "changed" if (changed or status_changed) else "same"
                self.conn.execute(
                    "UPDATE seen SET fingerprint=?, status=?, last_seen=? WHERE key=? AND date_label=?",
                    (fingerprint, status, now, key, date_label),
                )
            return result

    def reset(self, key: str, date_label: str) -> None:
        """Forget a card so the next poll will retry sending it."""
        with self.lock, self.conn:
            self.conn.execute(
                "DELETE FROM seen WHERE key=? AND date_label=?", (key, date_label)
            )

    # ---------- ignored ----------
    def is_ignored(self, key: str) -> bool:
        with self.lock:
            return self.conn.execute(
                "SELECT 1 FROM ignored WHERE key=?", (key,)
            ).fetchone() is not None

    def ignore(self, key: str) -> None:
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO ignored(key,created_at) VALUES(?,?)",
                (key, datetime.now(timezone.utc).isoformat()),
            )

    def unignore(self, key: str) -> None:
        with self.lock, self.conn:
            self.conn.execute("DELETE FROM ignored WHERE key=?", (key,))

    # ---------- chats ----------
    def add_chat(self, chat_id: int, title: str = "") -> None:
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT INTO chats(chat_id,title,enabled,created_at) VALUES(?,?,1,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, enabled=1",
                (chat_id, title, datetime.now(timezone.utc).isoformat()),
            )

    def chats(self, enabled_only: bool = True) -> list[int]:
        with self.lock:
            where = "WHERE enabled=1" if enabled_only else ""
            return [r[0] for r in self.conn.execute(f"SELECT chat_id FROM chats {where}")]

    def mute_chat(self, chat_id: int, enabled: bool) -> None:
        with self.lock, self.conn:
            self.conn.execute("UPDATE chats SET enabled=? WHERE chat_id=?", (int(enabled), chat_id))

    # ---------- keywords ----------
    def keywords(self, chat_id: int = 0) -> list[tuple[str, bool]]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT word, hot FROM keywords WHERE chat_id=? ORDER BY id", (chat_id,)
            ).fetchall()
            return [(r["word"], bool(r["hot"])) for r in rows]

    def add_keyword(self, word: str, hot: bool = False, chat_id: int = 0) -> bool:
        word = word.strip().lower()
        if not word:
            return False
        with self.lock, self.conn:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO keywords(chat_id,word,hot) VALUES(?,?,?)",
                (chat_id, word, int(hot)),
            )
            if cur.rowcount == 0:
                self.conn.execute(
                    "UPDATE keywords SET hot=? WHERE chat_id=? AND word=?",
                    (int(hot), chat_id, word),
                )
            return True

    def remove_keyword(self, word: str, chat_id: int = 0) -> bool:
        with self.lock, self.conn:
            cur = self.conn.execute(
                "DELETE FROM keywords WHERE chat_id=? AND word=?", (chat_id, word.strip().lower())
            )
            return cur.rowcount > 0

    # ---------- seat maps ----------
    def save_seat(self, key: str, title: str, url: str, date_label: str = "",
                  seances: list[dict] | None = None) -> None:
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT INTO seat_cache(key,title,url,date_label,seances) VALUES(?,?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET title=excluded.title, url=excluded.url, "
                "date_label=excluded.date_label, seances=excluded.seances",
                (key, title, url, date_label, json.dumps(seances or [])),
            )

    @staticmethod
    def _seat_row(row) -> dict:
        d = dict(row)
        try:
            d["seances"] = json.loads(d.get("seances") or "[]")
        except Exception:
            d["seances"] = []
        return d

    def seats(self) -> list[dict]:
        with self.lock:
            return [self._seat_row(r) for r in self.conn.execute(
                "SELECT key,title,url,date_label,seances FROM seat_cache")]

    def seat(self, key: str) -> dict | None:
        with self.lock:
            row = self.conn.execute(
                "SELECT key,title,url,date_label,seances FROM seat_cache WHERE key=?", (key,)
            ).fetchone()
            return self._seat_row(row) if row else None

    # ---------- The Neighbourhood tour ----------
    def tour_check(self, row: dict[str, Any]) -> str:
        """Return 'new', 'changed' or 'same' for a tour date and store its state."""
        now = datetime.now(timezone.utc).isoformat()
        event_id = str(row.get("event_id", ""))
        fingerprint = str(row.get("fingerprint", ""))
        status = str(row.get("status", ""))
        with self.lock, self.conn:
            old = self.conn.execute(
                "SELECT fingerprint, status FROM tour_events WHERE event_id=?", (event_id,)
            ).fetchone()
            if old is None:
                self.conn.execute(
                    "INSERT INTO tour_events(event_id,title,date_label,fingerprint,status,place,"
                    "is_kz,first_seen,last_seen) VALUES(?,?,?,?,?,?,?,?,?)",
                    (event_id, row.get("title", ""), row.get("date_label", ""), fingerprint,
                     status, row.get("place", ""), int(bool(row.get("is_kz"))), now, now),
                )
                return "new"
            result = "changed" if (old["fingerprint"] != fingerprint or
                                   old["status"] != status) else "same"
            self.conn.execute(
                "UPDATE tour_events SET title=?,date_label=?,fingerprint=?,status=?,place=?,"
                "is_kz=?,last_seen=? WHERE event_id=?",
                (row.get("title", ""), row.get("date_label", ""), fingerprint, status,
                 row.get("place", ""), int(bool(row.get("is_kz"))), now, event_id),
            )
            return result

    def tour_state(self, event_id: str) -> dict[str, Any] | None:
        with self.lock:
            row = self.conn.execute(
                "SELECT event_id,date_label,fingerprint,status,place,is_kz FROM tour_events "
                "WHERE event_id=?", (event_id,)
            ).fetchone()
            return dict(row) if row else None

    def tour_count(self) -> int:
        with self.lock:
            return self.conn.execute("SELECT COUNT(*) FROM tour_events").fetchone()[0]

    def tour_events(self) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(
                "SELECT event_id,title,date_label,status,place,is_kz FROM tour_events "
                "ORDER BY date_label")]
        
    def tour_subscribe(self, chat_id: int, mode: str = "all") -> None:
        if mode not in {"all", "kz", "off"}:
            mode = "all"
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT INTO tour_chats(chat_id,mode,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET mode=excluded.mode, "
                "updated_at=excluded.updated_at",
                (chat_id, mode, datetime.now(timezone.utc).isoformat()),
            )

    def save_tour_cache(self, rows: list[dict[str, Any]]) -> None:
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT INTO tour_cache(id,payload,updated_at) VALUES(1,?,?) "
                "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, "
                "updated_at=excluded.updated_at",
                (json.dumps(rows, ensure_ascii=False), datetime.now(timezone.utc).isoformat()),
            )

    def load_tour_cache(self) -> list[dict[str, Any]]:
        with self.lock:
            row = self.conn.execute(
                "SELECT payload FROM tour_cache WHERE id=1"
            ).fetchone()
        if not row:
            return []
        try:
            data = json.loads(row["payload"])
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def tour_has_chat(self, chat_id: int) -> bool:
        with self.lock:
            return self.conn.execute(
                "SELECT 1 FROM tour_chats WHERE chat_id=?", (chat_id,)
            ).fetchone() is not None

    def tour_mode(self, chat_id: int) -> str:
        with self.lock:
            row = self.conn.execute(
                "SELECT mode FROM tour_chats WHERE chat_id=?", (chat_id,)
            ).fetchone()
            return row["mode"] if row else "off"

    def tour_subscribers(self, mode: str | None = None) -> list[tuple[int, str]]:
        with self.lock:
            if mode:
                rows = self.conn.execute(
                    "SELECT chat_id,mode FROM tour_chats WHERE mode=?", (mode,)
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT chat_id,mode FROM tour_chats WHERE mode IN ('all','kz')"
                ).fetchall()
            return [(r["chat_id"], r["mode"]) for r in rows]

    def stats(self) -> dict[str, Any]:
        with self.lock:
            events = self.conn.execute("SELECT COUNT(*) FROM seen").fetchone()[0]
            return {
                "events": events,
                "chats": len(self.chats(enabled_only=False)),
                "keywords": len(self.keywords()),
                "tour_events": self.tour_count(),
                "tour_subs": len(self.tour_subscribers()),
            }
