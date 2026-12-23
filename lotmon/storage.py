"""SQLite-хранилище. Вся работа с БД идёт через этот класс, чтобы её легко было
перенести на сервер или заменить."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from dataclasses import asdict, dataclass
from typing import Any

from . import settings as S
from .dedup import PastFind
from .matcher import SearchRule
from .migrations import migrate
from .post import Post
from .price import Price

log = logging.getLogger("lotmon")

FINGERPRINT_MIN_DAYS = 7      # уже виденные сообщения помним минимум неделю (догон, проверка за 3 дня)
HISTORY_MAX_ROWS = 5000       # страховка от разрастания истории
VACUUM_EVERY = 86400          # сжимать файл базы не чаще раза в сутки
EDIT_DELAY = 10               # перепосты идут пачкой: ждём и правим карточку один раз
EDIT_EVERY = 60               # одну карточку правим не чаще раза в минуту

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


@dataclass
class Card:
    """Уведомление бота: всё, чтобы собрать его текст, дослать после сбоя и потом править."""
    find_id: int
    status: str                    # "pending" | "sent" | "hidden"
    search_name: str
    kind: str                      # "new" | "price_drop" | "price_rise" | "sold"
    price: Price | None            # цена, с которой карточка была прислана
    old_price: Price | None
    post: Post
    posts: int = 1
    first_seen: float = 0
    last_price: Price | None = None
    last_link: str | None = None
    message_id: int | None = None
    is_caption: bool = False
    with_contact: bool = True
    photos_sent: bool = False
    dirty: bool = False
    deleted: bool = False
    moved_to: int | None = None
    followed: bool = False
    sold: bool = False             # для «Слежу»: продавец уже написал, что продано
    attempts: int = 0
    next_try: float = 0


def _price(amount, currency) -> Price | None:
    return Price(amount, currency) if amount else None


def _price_cols(price: Price | None) -> tuple:
    return (price.amount, price.currency) if price else (None, None)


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
        self._follows: list[Card] | None = None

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

    def post_price(self, chat_id: int, msg_id: int) -> Price | None:
        """Цена, которую мы в последний раз видели в этом сообщении."""
        r = self.db.execute("SELECT price_amount, price_currency FROM fingerprints "
                            "WHERE chat_id = ? AND msg_id = ?", (chat_id, msg_id)).fetchone()
        return _price(r[0], r[1]) if r else None

    def past_finds(self, since: float) -> list[PastFind]:
        rows = self.db.execute("SELECT seller_key, tokens, price_amount, price_currency, find_id, created "
                               "FROM fingerprints WHERE created >= ?", (since,)).fetchall()
        return [PastFind(r["seller_key"], frozenset(json.loads(r["tokens"])),
                         _price(r["price_amount"], r["price_currency"]), r["find_id"], r["created"])
                for r in rows]

    def add_fingerprint(self, *, chat_id, msg_id, grouped_id, seller_key, price: Price | None,
                        tokens, find_id: int | None = None, commit: bool = True) -> None:
        self.db.execute(
            "INSERT INTO fingerprints(chat_id, msg_id, grouped_id, seller_key, tokens, price_amount, "
            "price_currency, created, find_id) VALUES(?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(chat_id, msg_id) DO UPDATE SET tokens = excluded.tokens, "
            "price_amount = excluded.price_amount, price_currency = excluded.price_currency, "
            "created = excluded.created, "
            "find_id = COALESCE(excluded.find_id, find_id)",
            (chat_id, msg_id, grouped_id, seller_key, json.dumps(sorted(tokens), ensure_ascii=False),
             *_price_cols(price), time.time(), find_id))
        if commit:
            self.db.commit()

    # --- история присланного ------------------------------------------------
    def add_history(self, *, search_id, search_name, chat_id, msg_id, grouped_id, chat_title,
                    seller_key, seller_label, link, price: Price | None, excerpt,
                    kind: str, status: str = "sent", commit: bool = True) -> int:
        cur = self.db.execute(
            "INSERT INTO history(search_id, search_name, chat_id, msg_id, grouped_id, "
            "chat_title, seller_key, seller_label, link, price_amount, price_currency, "
            "excerpt, kind, status, created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(chat_id, msg_id) DO UPDATE SET price_amount = excluded.price_amount, "
            "price_currency = excluded.price_currency, excerpt = excluded.excerpt, "
            "kind = excluded.kind, status = excluded.status, created = excluded.created RETURNING id",
            (search_id, search_name, chat_id, msg_id, grouped_id, chat_title, seller_key,
             seller_label, link, *_price_cols(price), excerpt, kind, status, time.time()))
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
        """Только то, что действительно пришло (в том числе убранное кнопкой)."""
        rows = self.db.execute("SELECT * FROM history WHERE status IN ('sent', 'hidden') "
                               "ORDER BY created DESC LIMIT ? OFFSET ?",
                               (limit, offset)).fetchall()
        return [self._find(r) for r in rows]

    @staticmethod
    def _find(r) -> Find:
        price = _price(r["price_amount"], r["price_currency"])
        return Find(r["id"], r["chat_id"], r["search_name"], r["chat_title"], r["seller_key"],
                    r["seller_label"],
                    r["link"], price, r["excerpt"], r["kind"], r["status"], r["created"])

    # --- карточки: отправка с повторами и правка присланного ---------------------
    def add_card(self, find_id: int, post: Post, *, old_price: Price | None = None, posts: int = 1,
                 first_seen: float | None = None, commit: bool = True) -> None:
        """Поставить уведомление в очередь. Если по этому сообщению карточка уже была
        (продавец снизил цену правкой), она начинается заново: придёт новое уведомление."""
        price = self.find(find_id).price
        self.db.execute(
            "INSERT OR REPLACE INTO cards(find_id, post, old_price_amount, old_price_currency, posts, "
            "first_seen, last_price_amount, last_price_currency, last_link) VALUES(?,?,?,?,?,?,?,?,?)",
            (find_id, json.dumps(asdict(post), ensure_ascii=False), *_price_cols(old_price), posts,
             first_seen or post.date, *_price_cols(price), post.link))
        if commit:
            self.db.commit()

    def card(self, find_id: int) -> Card | None:
        r = self.db.execute("SELECT c.*, h.status, h.search_name, h.kind, h.price_amount, h.price_currency, "
                            "f.find_id AS followed, f.sold FROM cards c JOIN history h ON h.id = c.find_id "
                            "LEFT JOIN follows f ON f.find_id = c.find_id WHERE c.find_id = ?",
                            (find_id,)).fetchone()
        if not r:
            return None
        return Card(
            find_id=r["find_id"], status=r["status"], search_name=r["search_name"] or "", kind=r["kind"],
            price=_price(r["price_amount"], r["price_currency"]),
            old_price=_price(r["old_price_amount"], r["old_price_currency"]),
            post=Post(**json.loads(r["post"])), posts=r["posts"], first_seen=r["first_seen"],
            last_price=_price(r["last_price_amount"], r["last_price_currency"]), last_link=r["last_link"],
            message_id=r["message_id"], is_caption=bool(r["is_caption"]),
            with_contact=bool(r["with_contact"]), photos_sent=bool(r["photos_sent"]),
            dirty=bool(r["dirty"]), deleted=bool(r["deleted"]), moved_to=r["moved_to"],
            followed=r["followed"] is not None, sold=bool(r["sold"]), attempts=r["attempts"], next_try=r["next_try"])

    def move_lot(self, old: int, new: int, commit: bool = True) -> None:
        """По лоту вышла новая карточка: дальше обновляем её, а старую больше не трогаем."""
        if old != new:
            self.db.execute("UPDATE fingerprints SET find_id = ? WHERE find_id = ?", (new, old))
            self.db.execute("UPDATE cards SET moved_to = ?, dirty = 0 WHERE find_id = ?", (new, old))
            self.db.execute("UPDATE OR REPLACE follows SET find_id = ? WHERE find_id = ?", (new, old))
        if commit:
            self.db.commit()
        self._follows = None

    def current_find(self, find_id: int) -> int:
        """Свежая карточка того же лота (кнопки под старыми карточками продолжают работать)."""
        for _ in range(100):
            r = self.db.execute("SELECT moved_to FROM cards WHERE find_id = ?", (find_id,)).fetchone()
            if not r or r[0] is None:
                break
            find_id = r[0]
        return find_id

    def note_repost(self, find_id: int, post: Post, price: Price | None, counted: bool,
                    now: float, commit: bool = True) -> None:
        """Объявление выложили снова (counted) или поправили в нём цену: обновить карточку.
        Убранную карточку считаем дальше, но не трогаем: править станет нечего."""
        card = self.card(find_id)
        if not card:
            return  # прислано старой версией бота: править нельзя
        price = price or card.last_price
        if counted or price != card.last_price:
            next_try = card.next_try
            if card.status == "sent" and not card.dirty:
                next_try = max(next_try, now + EDIT_DELAY)
            self.db.execute(
                "UPDATE cards SET posts = posts + ?, last_price_amount = ?, last_price_currency = ?, "
                "last_link = ?, dirty = 1, next_try = ?, deleted = CASE WHEN ? THEN 0 ELSE deleted END "
                "WHERE find_id = ?",
                (int(counted), *_price_cols(price), post.link or card.last_link, next_try, int(counted),
                 find_id))
            self._follows = None
        if commit:
            self.db.commit()

    def pending_sends(self, now: float) -> list[int]:
        rows = self.db.execute("SELECT c.find_id FROM cards c JOIN history h ON h.id = c.find_id "
                               "WHERE h.status = 'pending' AND c.next_try <= ? ORDER BY h.created", (now,))
        return [r[0] for r in rows.fetchall()]

    def pending_edits(self, now: float) -> list[int]:
        rows = self.db.execute("SELECT c.find_id FROM cards c JOIN history h ON h.id = c.find_id "
                               "WHERE h.status = 'sent' AND c.dirty = 1 AND c.message_id IS NOT NULL "
                               "AND c.next_try <= ? ORDER BY c.next_try", (now,))
        return [r[0] for r in rows.fetchall()]

    def forget(self, find_id: int) -> None:
        """Не отправлено и уже не нужно. Стираем следы, чтобы объявление пришло, если скрытие отменят."""
        self.db.execute("DELETE FROM fingerprints WHERE find_id = ?", (find_id,))
        self.db.execute("DELETE FROM history WHERE id = ?", (find_id,))
        self.db.commit()
        self._follows = None

    def card_photos_sent(self, find_id: int) -> None:
        self.db.execute("UPDATE cards SET photos_sent = 1 WHERE find_id = ?", (find_id,))
        self.db.commit()

    def card_sent(self, find_id: int, message_id: int, is_caption: bool, with_contact: bool) -> None:
        self.db.execute("UPDATE cards SET message_id = ?, is_caption = ?, with_contact = ?, dirty = 0, "
                        "attempts = 0, next_try = 0 WHERE find_id = ?",
                        (message_id, int(is_caption), int(with_contact), find_id))
        self.db.execute("UPDATE history SET status = 'sent' WHERE id = ? AND status = 'pending'", (find_id,))
        self.db.commit()

    def card_edited(self, find_id: int, now: float, with_contact: bool = True, gone: bool = False) -> None:
        """gone — сообщения больше нет (удалено вручную): больше его не правим и заново не шлём."""
        self.db.execute("UPDATE cards SET dirty = 0, attempts = 0, next_try = ?, with_contact = ?, "
                        "message_id = CASE WHEN ? THEN NULL ELSE message_id END WHERE find_id = ?",
                        (now + EDIT_EVERY, int(with_contact), int(gone), find_id))
        self.db.commit()

    def card_retry(self, find_id: int, next_try: float, failed: bool = True) -> None:
        self.db.execute("UPDATE cards SET next_try = ?, attempts = attempts + ? WHERE find_id = ?",
                        (next_try, int(failed), find_id))
        self.db.commit()

    # --- «Слежу» ----------------------------------------------------------
    def follow(self, find_id: int) -> bool:
        """Следить за лотом. False — карточки нет (прислано старой версией бота)."""
        if not self.card(find_id):
            return False
        self.db.execute("INSERT OR IGNORE INTO follows(find_id, created) VALUES(?, ?)",
                        (find_id, time.time()))
        self.db.commit()
        self._follows = None
        return True

    def unfollow(self, find_id: int) -> None:
        self.db.execute("DELETE FROM follows WHERE find_id = ?", (find_id,))
        self.db.commit()
        self._follows = None

    def set_sold(self, find_id: int, sold: bool, commit: bool = True) -> None:
        self.db.execute("UPDATE follows SET sold = ? WHERE find_id = ?", (int(sold), find_id))
        if commit:
            self.db.commit()
        self._follows = None

    def follows(self) -> list[Card]:
        """Отслеживаемые лоты, сначала новые. Кэш: список смотрим на каждое сообщение."""
        if self._follows is None:
            rows = self.db.execute("SELECT find_id FROM follows ORDER BY created DESC, find_id DESC").fetchall()
            self._follows = [c for c in (self.card(r[0]) for r in rows) if c]
        return self._follows

    def followed_by_post(self, chat_id: int, msg_id: int | None) -> Card | None:
        """Отслеживаемый лот, к которому относится это сообщение чата."""
        if msg_id is None or not self.follows():
            return None
        r = self.db.execute("SELECT find_id FROM fingerprints WHERE chat_id = ? AND msg_id = ?",
                            (chat_id, msg_id)).fetchone()
        return next((c for c in self.follows() if r and c.find_id == r[0]), None)

    def lot_posts(self, find_id: int, limit: int = 20) -> list[tuple[int, int]]:
        """Последние известные сообщения лота: (chat_id, msg_id)."""
        rows = self.db.execute("SELECT chat_id, msg_id FROM fingerprints WHERE find_id = ? "
                               "ORDER BY created DESC, id DESC LIMIT ?", (find_id, limit)).fetchall()
        return [(r[0], r[1]) for r in rows]

    def set_lot_deleted(self, find_id: int, deleted: bool) -> None:
        """Посты лота удалены (или снова нашлись): тихая пометка в карточке."""
        self.db.execute("UPDATE cards SET deleted = ?, dirty = 1 WHERE find_id = ? AND deleted != ?",
                        (int(deleted), find_id, int(deleted)))
        self.db.commit()
        self._follows = None

    # --- обслуживание: чтобы база не разрасталась -----------------------------
    def cleanup(self, now: float | None = None) -> dict[str, int]:
        """Удалить устаревшее. Отпечатки живут столько, сколько окно повторов,
        история — сколько выбрано в настройках (и не больше HISTORY_MAX_ROWS строк).
        Лоты, за которыми следят, не удаляем."""
        keep = "NOT IN (SELECT find_id FROM follows)"
        now = now or time.time()
        fp_days = max(self.setting("dedup_days"), FINGERPRINT_MIN_DAYS)
        removed = {
            "fingerprints": self.db.execute("DELETE FROM fingerprints WHERE created < ? "
                                            f"AND (find_id IS NULL OR find_id {keep})",
                                            (now - fp_days * 86400,)).rowcount,
            "history": self.db.execute(f"DELETE FROM history WHERE created < ? AND id {keep}",
                                       (now - self.setting("history_days") * 86400,)).rowcount,
        }
        removed["history"] += self.db.execute(
            "DELETE FROM history WHERE id NOT IN "
            f"(SELECT id FROM history ORDER BY created DESC LIMIT ?) AND id {keep}",
            (HISTORY_MAX_ROWS,)).rowcount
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
        for t in ("searches", "fingerprints", "history", "hidden_sellers", "hidden_chats", "follows"):
            out[t] = self.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        out["pending"] = self.db.execute("SELECT COUNT(*) FROM history WHERE status = 'pending'").fetchone()[0]
        return out
