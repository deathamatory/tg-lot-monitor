"""SQLite-хранилище. Вся работа с БД идёт через этот класс, чтобы её легко было
перенести на сервер или заменить."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass

from .dedup import PastFind
from .matcher import SearchRule
from .price import Price

SCHEMA = """
CREATE TABLE IF NOT EXISTS searches (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS patterns (
    id INTEGER PRIMARY KEY,
    search_id INTEGER NOT NULL REFERENCES searches(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('include', 'exclude')),
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hidden_sellers (
    key TEXT PRIMARY KEY,
    label TEXT,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS finds (
    id INTEGER PRIMARY KEY,
    search_id INTEGER,
    search_name TEXT,
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    grouped_id INTEGER,
    chat_title TEXT,
    seller_key TEXT,
    seller_label TEXT,
    link TEXT,
    price_amount REAL,
    price_currency TEXT,
    tokens TEXT,
    excerpt TEXT,
    kind TEXT NOT NULL DEFAULT 'new',
    status TEXT NOT NULL DEFAULT 'sent',
    created REAL NOT NULL,
    UNIQUE (chat_id, msg_id)
);
CREATE INDEX IF NOT EXISTS finds_created ON finds(created);
CREATE INDEX IF NOT EXISTS finds_group ON finds(chat_id, grouped_id);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""


@dataclass
class Search:
    id: int
    name: str
    enabled: bool
    include: list[str]
    exclude: list[str]

    def rule(self) -> SearchRule:
        return SearchRule.build(self.id, self.name, self.include, self.exclude)


@dataclass
class Find:
    id: int
    search_name: str | None
    chat_title: str | None
    seller_key: str | None
    seller_label: str | None
    link: str | None
    price: Price | None
    excerpt: str | None
    kind: str
    status: str
    created: float


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        self._migrate()
        self.db.commit()
        self.version = 0  # растёт при любом изменении поисков, чтобы сбрасывать кэш правил

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(searches)")}
        if "backfilled" not in cols:  # 0 = ещё не проверяли объявления за прошлые сутки
            self.db.execute("ALTER TABLE searches ADD COLUMN backfilled INTEGER NOT NULL DEFAULT 0")

    def close(self) -> None:
        self.db.commit()
        self.db.close()

    # --- настройки -------------------------------------------------------
    def get(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value) -> None:
        self.db.execute("INSERT INTO kv(key, value) VALUES(?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, json.dumps(value, ensure_ascii=False)))
        self.db.commit()

    # --- поиски ----------------------------------------------------------
    def add_search(self, name: str, include: list[str], exclude: list[str] | None = None) -> int:
        self.version += 1
        cur = self.db.execute("INSERT INTO searches(name, enabled, created) VALUES(?, 1, ?)",
                              (name.strip(), time.time()))
        sid = cur.lastrowid
        for p in include:
            self.add_pattern(sid, "include", p, commit=False)
        for p in exclude or []:
            self.add_pattern(sid, "exclude", p, commit=False)
        self.db.commit()
        return sid

    def add_pattern(self, search_id: int, kind: str, text: str, commit: bool = True) -> None:
        self.version += 1
        text = text.strip()
        if text:
            self.db.execute("INSERT INTO patterns(search_id, kind, text) VALUES(?, ?, ?)",
                            (search_id, kind, text))
        if commit:
            self.db.commit()

    def remove_pattern(self, pattern_id: int) -> None:
        self.version += 1
        self.db.execute("DELETE FROM patterns WHERE id = ?", (pattern_id,))
        self.db.commit()

    def patterns(self, search_id: int, kind: str) -> list[tuple[int, str]]:
        rows = self.db.execute("SELECT id, text FROM patterns WHERE search_id = ? AND kind = ? "
                               "ORDER BY id", (search_id, kind)).fetchall()
        return [(r["id"], r["text"]) for r in rows]

    def search(self, search_id: int) -> Search | None:
        row = self.db.execute("SELECT * FROM searches WHERE id = ?", (search_id,)).fetchone()
        if not row:
            return None
        return Search(row["id"], row["name"], bool(row["enabled"]),
                      [t for _, t in self.patterns(row["id"], "include")],
                      [t for _, t in self.patterns(row["id"], "exclude")])

    def searches(self, only_enabled: bool = False) -> list[Search]:
        q = "SELECT id FROM searches" + (" WHERE enabled = 1" if only_enabled else "") + " ORDER BY id"
        return [s for s in (self.search(r["id"]) for r in self.db.execute(q).fetchall()) if s]

    def pending_backfill(self) -> list[int]:
        rows = self.db.execute("SELECT id FROM searches WHERE enabled = 1 AND backfilled = 0").fetchall()
        return [r["id"] for r in rows]

    def mark_backfilled(self, search_ids: list[int]) -> None:
        self.db.executemany("UPDATE searches SET backfilled = 1 WHERE id = ?", [(i,) for i in search_ids])
        self.db.commit()

    def rename_search(self, search_id: int, name: str) -> None:
        self.version += 1
        self.db.execute("UPDATE searches SET name = ? WHERE id = ?", (name.strip(), search_id))
        self.db.commit()

    def set_enabled(self, search_id: int, enabled: bool) -> None:
        self.version += 1
        self.db.execute("UPDATE searches SET enabled = ? WHERE id = ?", (int(enabled), search_id))
        self.db.commit()

    def delete_search(self, search_id: int) -> None:
        self.version += 1
        self.db.execute("DELETE FROM searches WHERE id = ?", (search_id,))
        self.db.commit()

    # --- скрытые продавцы ------------------------------------------------
    def hide_seller(self, key: str, label: str | None) -> None:
        self.db.execute("INSERT OR IGNORE INTO hidden_sellers(key, label, created) VALUES(?, ?, ?)",
                        (key, label, time.time()))
        self.db.commit()

    def unhide_seller(self, key: str) -> None:
        self.db.execute("DELETE FROM hidden_sellers WHERE key = ?", (key,))
        self.db.commit()

    def is_hidden(self, key: str | None) -> bool:
        if not key:
            return False
        return self.db.execute("SELECT 1 FROM hidden_sellers WHERE key = ?", (key,)).fetchone() is not None

    def unhide_seller_by_rowid(self, rowid: int) -> None:
        self.db.execute("DELETE FROM hidden_sellers WHERE rowid = ?", (rowid,))
        self.db.commit()

    def hidden_sellers(self) -> list[tuple[int, str]]:
        rows = self.db.execute("SELECT rowid, key, label FROM hidden_sellers "
                               "ORDER BY created DESC").fetchall()
        return [(r["rowid"], r["label"] or r["key"]) for r in rows]

    # --- находки ---------------------------------------------------------
    def already_seen(self, chat_id: int, msg_id: int, grouped_id: int | None) -> bool:
        if self.db.execute("SELECT 1 FROM finds WHERE chat_id = ? AND msg_id = ?",
                           (chat_id, msg_id)).fetchone():
            return True
        if grouped_id and self.db.execute("SELECT 1 FROM finds WHERE chat_id = ? AND grouped_id = ?",
                                          (chat_id, grouped_id)).fetchone():
            return True
        return False

    def past_finds(self, since: float) -> list[PastFind]:
        rows = self.db.execute("SELECT seller_key, tokens, price_amount, price_currency FROM finds "
                               "WHERE created >= ?", (since,)).fetchall()
        out = []
        for r in rows:
            price = Price(r["price_amount"], r["price_currency"]) if r["price_amount"] else None
            out.append(PastFind(r["seller_key"], frozenset(json.loads(r["tokens"] or "[]")), price))
        return out

    def add_find(self, *, search_id, search_name, chat_id, msg_id, grouped_id, chat_title,
                 seller_key, seller_label, link, price: Price | None, tokens, excerpt,
                 kind: str, status: str = "sent") -> int:
        cur = self.db.execute(
            "INSERT INTO finds(search_id, search_name, chat_id, msg_id, grouped_id, "
            "chat_title, seller_key, seller_label, link, price_amount, price_currency, tokens, "
            "excerpt, kind, status, created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(chat_id, msg_id) DO UPDATE SET price_amount = excluded.price_amount, "
            "price_currency = excluded.price_currency, tokens = excluded.tokens, "
            "excerpt = excluded.excerpt, kind = excluded.kind, status = excluded.status, "
            "created = excluded.created RETURNING id",
            (search_id, search_name, chat_id, msg_id, grouped_id, chat_title, seller_key,
             seller_label, link, price.amount if price else None, price.currency if price else None,
             json.dumps(sorted(tokens), ensure_ascii=False), excerpt, kind, status, time.time()))
        row = cur.fetchone()
        self.db.commit()
        return row[0]

    def set_find_status(self, find_id: int, status: str) -> None:
        self.db.execute("UPDATE finds SET status = ? WHERE id = ?", (status, find_id))
        self.db.commit()

    def find(self, find_id: int) -> Find | None:
        r = self.db.execute("SELECT * FROM finds WHERE id = ?", (find_id,)).fetchone()
        return self._find(r) if r else None

    def history(self, limit: int = 15, offset: int = 0) -> list[Find]:
        rows = self.db.execute("SELECT * FROM finds WHERE status != 'skipped' "
                               "ORDER BY created DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()
        return [self._find(r) for r in rows]

    def prune(self, older_than: float) -> None:
        self.db.execute("DELETE FROM finds WHERE created < ?", (older_than,))
        self.db.commit()

    @staticmethod
    def _find(r) -> Find:
        price = Price(r["price_amount"], r["price_currency"]) if r["price_amount"] else None
        return Find(r["id"], r["search_name"], r["chat_title"], r["seller_key"], r["seller_label"],
                    r["link"], price, r["excerpt"], r["kind"], r["status"], r["created"])
