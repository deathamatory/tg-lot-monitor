"""SQLite-хранилище. Вся работа с БД идёт через этот класс, чтобы её легко было
перенести на сервер или заменить."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

from . import settings as S
from .dedup import PastFind
from .matcher import SearchRule
from .migrations import migrate
from .price import Price

log = logging.getLogger("lotmon")

FINGERPRINT_MIN_DAYS = 7      # уже виденные сообщения помним минимум неделю (догон, проверка за 3 дня)
HISTORY_MAX_ROWS = 5000       # страховка от разрастания истории
VACUUM_EVERY = 86400          # сжимать файл базы не чаще раза в сутки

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
    chat_id: int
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
        self.path = path
        self.db.execute("PRAGMA foreign_keys = ON")
        applied = migrate(self.db)
        if applied:
            log.info("database migrated to version %d", applied[-1])
        self.rules_version = 0  # растёт при любом изменении поисков, чтобы сбрасывать кэш правил
        self._hidden_chats: set[int] | None = None  # кэш: проверяется на каждое сообщение

    def close(self) -> None:
        self.db.commit()
        self.db.close()

    # --- служебное состояние (не настройки) --------------------------------
    def get(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value) -> None:
        self.db.execute("INSERT INTO kv(key, value) VALUES(?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, json.dumps(value, ensure_ascii=False)))
        self.db.commit()

    # --- настройки (описаны в settings.py) ----------------------------------
    def setting(self, key: str) -> Any:
        spec = S.get(key)
        assert spec.scope == S.GLOBAL, key
        row = self.db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return self._valid_or_default(spec, row)

    def set_setting(self, key: str, value: Any) -> None:
        spec = S.get(key)
        assert spec.scope == S.GLOBAL, key
        self.db.execute("INSERT INTO settings(key, value) VALUES(?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, json.dumps(spec.validate(value))))
        self.db.commit()

    def search_setting(self, search_id: int, key: str) -> Any:
        spec = S.get(key)
        assert spec.scope == S.SEARCH, key
        row = self.db.execute("SELECT value FROM search_settings WHERE search_id = ? AND key = ?",
                              (search_id, key)).fetchone()
        return self._valid_or_default(spec, row)

    def set_search_setting(self, search_id: int, key: str, value: Any) -> None:
        spec = S.get(key)
        assert spec.scope == S.SEARCH, key
        self.db.execute("INSERT INTO search_settings(search_id, key, value) VALUES(?, ?, ?) "
                        "ON CONFLICT(search_id, key) DO UPDATE SET value = excluded.value",
                        (search_id, key, json.dumps(spec.validate(value))))
        self.db.commit()

    @staticmethod
    def _valid_or_default(spec: S.Setting, row) -> Any:
        if not row:
            return spec.default
        try:
            return spec.validate(json.loads(row[0]))
        except ValueError:
            return spec.default  # значение из старой версии, которого больше нет в списке

    # --- поиски ----------------------------------------------------------
    def add_search(self, name: str, include: list[str], exclude: list[str] | None = None) -> int:
        self.rules_version += 1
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
        self.rules_version += 1
        text = text.strip()
        if text:
            self.db.execute("INSERT INTO patterns(search_id, kind, text) VALUES(?, ?, ?)",
                            (search_id, kind, text))
        if commit:
            self.db.commit()

    def remove_pattern(self, pattern_id: int) -> None:
        self.rules_version += 1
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

    def mark_backfilled(self, search_ids: list[int], done: bool = True) -> None:
        self.db.executemany("UPDATE searches SET backfilled = ? WHERE id = ?",
                            [(int(done), i) for i in search_ids])
        self.db.commit()

    def rename_search(self, search_id: int, name: str) -> None:
        self.rules_version += 1
        self.db.execute("UPDATE searches SET name = ? WHERE id = ?", (name.strip(), search_id))
        self.db.commit()

    def set_enabled(self, search_id: int, enabled: bool) -> None:
        self.rules_version += 1
        self.db.execute("UPDATE searches SET enabled = ? WHERE id = ?", (int(enabled), search_id))
        self.db.commit()

    def delete_search(self, search_id: int) -> None:
        self.rules_version += 1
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

    # --- скрытые каналы и группы: их вообще не читаем -----------------------
    def hide_chat(self, chat_id: int, title: str | None) -> None:
        self.db.execute("INSERT OR IGNORE INTO hidden_chats(chat_id, title, created) VALUES(?, ?, ?)",
                        (chat_id, title, time.time()))
        self.db.commit()
        self._hidden_chats = None

    def unhide_chat(self, chat_id: int) -> None:
        self.db.execute("DELETE FROM hidden_chats WHERE chat_id = ?", (chat_id,))
        self.db.commit()
        self._hidden_chats = None

    def is_chat_hidden(self, chat_id: int | None) -> bool:
        if chat_id is None:
            return False
        if self._hidden_chats is None:
            self._hidden_chats = {r[0] for r in self.db.execute("SELECT chat_id FROM hidden_chats")}
        return chat_id in self._hidden_chats

    def hidden_chats(self) -> list[tuple[int, str]]:
        rows = self.db.execute("SELECT chat_id, title FROM hidden_chats ORDER BY created DESC").fetchall()
        return [(r["chat_id"], r["title"] or str(r["chat_id"])) for r in rows]

    # --- отпечатки: уже виденное и поиск повторов ----------------------------
    def already_seen(self, chat_id: int, msg_id: int, grouped_id: int | None) -> bool:
        if self.db.execute("SELECT 1 FROM fingerprints WHERE chat_id = ? AND msg_id = ?",
                           (chat_id, msg_id)).fetchone():
            return True
        if grouped_id and self.db.execute("SELECT 1 FROM fingerprints WHERE chat_id = ? AND grouped_id = ?",
                                          (chat_id, grouped_id)).fetchone():
            return True
        return False

    def past_finds(self, since: float) -> list[PastFind]:
        rows = self.db.execute("SELECT seller_key, tokens, price_amount, price_currency FROM fingerprints "
                               "WHERE created >= ?", (since,)).fetchall()
        out = []
        for r in rows:
            price = Price(r["price_amount"], r["price_currency"]) if r["price_amount"] else None
            out.append(PastFind(r["seller_key"], frozenset(json.loads(r["tokens"])), price))
        return out

    def add_fingerprint(self, *, chat_id, msg_id, grouped_id, seller_key, price: Price | None,
                        tokens, commit: bool = True) -> None:
        self.db.execute(
            "INSERT INTO fingerprints(chat_id, msg_id, grouped_id, seller_key, tokens, price_amount, "
            "price_currency, created) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(chat_id, msg_id) DO UPDATE SET tokens = excluded.tokens, "
            "price_amount = excluded.price_amount, price_currency = excluded.price_currency, "
            "created = excluded.created",
            (chat_id, msg_id, grouped_id, seller_key, json.dumps(sorted(tokens), ensure_ascii=False),
             price.amount if price else None, price.currency if price else None, time.time()))
        if commit:
            self.db.commit()

    # --- история присланного ------------------------------------------------
    def add_history(self, *, search_id, search_name, chat_id, msg_id, grouped_id, chat_title,
                    seller_key, seller_label, link, price: Price | None, excerpt,
                    kind: str, commit: bool = True) -> int:
        cur = self.db.execute(
            "INSERT INTO history(search_id, search_name, chat_id, msg_id, grouped_id, "
            "chat_title, seller_key, seller_label, link, price_amount, price_currency, "
            "excerpt, kind, status, created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'sent',?) "
            "ON CONFLICT(chat_id, msg_id) DO UPDATE SET price_amount = excluded.price_amount, "
            "price_currency = excluded.price_currency, excerpt = excluded.excerpt, "
            "kind = excluded.kind, status = 'sent', created = excluded.created RETURNING id",
            (search_id, search_name, chat_id, msg_id, grouped_id, chat_title, seller_key,
             seller_label, link, price.amount if price else None, price.currency if price else None,
             excerpt, kind, time.time()))
        row = cur.fetchone()
        if commit:
            self.db.commit()
        return row[0]

    def set_find_status(self, find_id: int, status: str) -> None:
        self.db.execute("UPDATE history SET status = ? WHERE id = ?", (status, find_id))
        self.db.commit()

    def find(self, find_id: int) -> Find | None:
        r = self.db.execute("SELECT * FROM history WHERE id = ?", (find_id,)).fetchone()
        return self._find(r) if r else None

    def history(self, limit: int = 15, offset: int = 0) -> list[Find]:
        rows = self.db.execute("SELECT * FROM history ORDER BY created DESC LIMIT ? OFFSET ?",
                               (limit, offset)).fetchall()
        return [self._find(r) for r in rows]

    @staticmethod
    def _find(r) -> Find:
        price = Price(r["price_amount"], r["price_currency"]) if r["price_amount"] else None
        return Find(r["id"], r["chat_id"], r["search_name"], r["chat_title"], r["seller_key"],
                    r["seller_label"],
                    r["link"], price, r["excerpt"], r["kind"], r["status"], r["created"])

    # --- обслуживание: чтобы база не разрасталась -----------------------------
    def cleanup(self, now: float | None = None) -> dict[str, int]:
        """Удалить устаревшее. Отпечатки живут столько, сколько окно повторов,
        история — сколько выбрано в настройках (и не больше HISTORY_MAX_ROWS строк)."""
        now = now or time.time()
        fp_days = max(self.setting("dedup_days"), FINGERPRINT_MIN_DAYS)
        removed = {
            "fingerprints": self.db.execute("DELETE FROM fingerprints WHERE created < ?",
                                            (now - fp_days * 86400,)).rowcount,
            "history": self.db.execute("DELETE FROM history WHERE created < ?",
                                       (now - self.setting("history_days") * 86400,)).rowcount,
        }
        removed["history"] += self.db.execute(
            "DELETE FROM history WHERE id NOT IN "
            "(SELECT id FROM history ORDER BY created DESC LIMIT ?)", (HISTORY_MAX_ROWS,)).rowcount
        self.db.commit()
        return removed

    def vacuum_if_due(self, now: float | None = None) -> bool:
        """Вернуть освободившееся место файлу (раз в сутки)."""
        now = now or time.time()
        if now - (self.get("last_vacuum") or 0) < VACUUM_EVERY:
            return False
        self.set("last_vacuum", now)
        self.db.commit()
        self.db.execute("VACUUM")
        return True

    def stats(self) -> dict[str, int]:
        page = self.db.execute("PRAGMA page_size").fetchone()[0]
        pages = self.db.execute("PRAGMA page_count").fetchone()[0]
        out = {"size_kb": page * pages // 1024}
        if self.path != ":memory:" and os.path.exists(self.path):
            out["file_kb"] = os.path.getsize(self.path) // 1024
        for t in ("searches", "fingerprints", "history", "hidden_sellers", "hidden_chats"):
            out[t] = self.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        return out
