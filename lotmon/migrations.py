"""Миграции схемы по версиям (PRAGMA user_version).

Каждая миграция — функция, которая переводит базу с версии N-1 на N. Они идут
по порядку, каждая в своей транзакции: если шаг упал, база остаётся как была.
Старые миграции не меняем, новые только добавляем в конец MIGRATIONS."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Callable


def _cols(db: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in db.execute(f"PRAGMA table_info({table})")}


def v1_baseline(db: sqlite3.Connection) -> None:
    """Схема первой версии бота. На уже существующей базе ничего не ломает."""
    for stmt in (
        """CREATE TABLE IF NOT EXISTS searches (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            created REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS patterns (
            id INTEGER PRIMARY KEY,
            search_id INTEGER NOT NULL REFERENCES searches(id) ON DELETE CASCADE,
            kind TEXT NOT NULL CHECK (kind IN ('include', 'exclude')),
            text TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS hidden_sellers (
            key TEXT PRIMARY KEY,
            label TEXT,
            created REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS finds (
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
            UNIQUE (chat_id, msg_id))""",
        "CREATE INDEX IF NOT EXISTS finds_created ON finds(created)",
        "CREATE INDEX IF NOT EXISTS finds_group ON finds(chat_id, grouped_id)",
        "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT)",
    ):
        db.execute(stmt)
    if "backfilled" not in _cols(db, "searches"):
        db.execute("ALTER TABLE searches ADD COLUMN backfilled INTEGER NOT NULL DEFAULT 0")


def v2_settings_and_fingerprints(db: sqlite3.Connection) -> None:
    """Настройки в своих таблицах; отпечатки для повторов отдельно от истории."""
    db.execute("""CREATE TABLE settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL)""")
    db.execute("""CREATE TABLE search_settings (
        search_id INTEGER NOT NULL REFERENCES searches(id) ON DELETE CASCADE,
        key TEXT NOT NULL,
        value TEXT NOT NULL,
        PRIMARY KEY (search_id, key))""")
    # глобальные настройки переезжают из kv (там остаётся только служебное состояние)
    for key in ("paused", "include_private", "dedup_days"):
        row = db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        if row and row[0] is not None and json.loads(row[0]) is not None:
            db.execute("INSERT INTO settings(key, value) VALUES(?, ?)", (key, row[0]))
        db.execute("DELETE FROM kv WHERE key = ?", (key,))

    # отпечатки: всё, что нужно, чтобы узнавать повторы и уже виденные сообщения
    db.execute("""CREATE TABLE fingerprints (
        id INTEGER PRIMARY KEY,
        chat_id INTEGER NOT NULL,
        msg_id INTEGER NOT NULL,
        grouped_id INTEGER,
        seller_key TEXT,
        tokens TEXT NOT NULL,
        price_amount REAL,
        price_currency TEXT,
        created REAL NOT NULL,
        UNIQUE (chat_id, msg_id))""")
    db.execute("CREATE INDEX fingerprints_created ON fingerprints(created)")
    db.execute("CREATE INDEX fingerprints_group ON fingerprints(chat_id, grouped_id)")
    db.execute("""INSERT INTO fingerprints(chat_id, msg_id, grouped_id, seller_key, tokens,
                      price_amount, price_currency, created)
                  SELECT chat_id, msg_id, grouped_id, seller_key, COALESCE(tokens, '[]'),
                      price_amount, price_currency, created FROM finds""")

    # история: только присланное, без отпечатков (пересобираем таблицу без колонки tokens)
    db.execute("""CREATE TABLE history (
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
        excerpt TEXT,
        kind TEXT NOT NULL DEFAULT 'new',
        status TEXT NOT NULL DEFAULT 'sent',
        created REAL NOT NULL,
        UNIQUE (chat_id, msg_id))""")
    # id сохраняем: на них ссылаются кнопки под уже присланными уведомлениями
    db.execute("""INSERT INTO history(id, search_id, search_name, chat_id, msg_id, grouped_id,
                      chat_title, seller_key, seller_label, link, price_amount, price_currency,
                      excerpt, kind, status, created)
                  SELECT id, search_id, search_name, chat_id, msg_id, grouped_id, chat_title,
                      seller_key, seller_label, link, price_amount, price_currency, excerpt,
                      kind, status, created FROM finds WHERE status != 'skipped'""")
    db.execute("DROP TABLE finds")
    db.execute("CREATE INDEX history_created ON history(created)")


def v3_hidden_chats(db: sqlite3.Connection) -> None:
    """Скрытые каналы и группы: их бот вообще не читает. chat_id — как у Telethon
    (у каналов и супергрупп с -100 в начале), тот же, что в history.chat_id."""
    db.execute("""CREATE TABLE hidden_chats (
        chat_id INTEGER PRIMARY KEY,
        title TEXT,
        created REAL NOT NULL)""")


def _glued_price(amount: float | None, words: set[str]) -> float | None:
    """До версии 4 «RTX 3060 700 лари» читалось как 60 700: к цене прилипал хвост номера модели.
    Возвращает настоящую цену или None, если ошибки нет."""
    if not amount or amount != int(amount) or not 1000 < amount < 1_000_000:
        return None
    head, tail = divmod(int(amount), 1000)
    glued = any(re.search(r"\d{4}$", w) and int(w[-3:]) == head for w in words)
    return float(tail) if glued and tail and f"{tail:03d}" in words else None


def _fix_glued_prices(db: sqlite3.Connection) -> None:
    """Иначе после обновления такие объявления выглядели бы резко подешевевшими."""
    for id_, chat_id, msg_id, amount, toks in db.execute(
            "SELECT id, chat_id, msg_id, price_amount, tokens FROM fingerprints").fetchall():
        fixed = _glued_price(amount, set(json.loads(toks)))
        if fixed:
            db.execute("UPDATE fingerprints SET price_amount = ? WHERE id = ?", (fixed, id_))
            db.execute("UPDATE history SET price_amount = ? WHERE chat_id = ? AND msg_id = ? "
                       "AND price_amount = ?", (fixed, chat_id, msg_id, amount))


def v4_cards(db: sqlite3.Connection) -> None:
    """Карточки (присланное ботом сообщение, которое можно дослать после сбоя и потом править)
    и лоты, за которыми следят кнопкой «Слежу».

    history.status теперь бывает и 'pending': решили прислать, но ещё не ушло. У уведомлений, присланных до этой версии,
    карточки нет: их id в Telegram никто не записывал, поэтому править их нельзя."""
    _fix_glued_prices(db)
    db.execute("ALTER TABLE fingerprints ADD COLUMN find_id INTEGER")   # к какой находке относится
    db.execute("""UPDATE fingerprints SET find_id = (
        SELECT h.id FROM history h
        WHERE h.chat_id = fingerprints.chat_id AND h.msg_id = fingerprints.msg_id)""")
    db.execute("""CREATE TABLE cards (
        find_id INTEGER PRIMARY KEY REFERENCES history(id) ON DELETE CASCADE,
        post TEXT NOT NULL,                       -- объявление целиком (JSON), чтобы собрать текст заново
        old_price_amount REAL,                    -- для снижения цены: сколько было
        old_price_currency TEXT,
        posts INTEGER NOT NULL DEFAULT 1,         -- сколько раз выложено
        first_seen REAL NOT NULL,
        last_price_amount REAL,                   -- цена в последнем перепосте
        last_price_currency TEXT,
        last_link TEXT,
        message_id INTEGER,                       -- сообщение бота; NULL = не ушло или уже удалено
        is_caption INTEGER NOT NULL DEFAULT 0,    -- текст в подписи к фото, а не отдельным сообщением
        with_contact INTEGER NOT NULL DEFAULT 1,  -- есть ли кнопка «Написать продавцу»
        photos_sent INTEGER NOT NULL DEFAULT 0,   -- альбом уже ушёл, осталось сообщение с текстом
        dirty INTEGER NOT NULL DEFAULT 0,         -- карточку пора обновить
        deleted INTEGER NOT NULL DEFAULT 0,       -- все известные посты этого лота удалены из чатов
        moved_to INTEGER,                         -- по этому лоту уже пришла карточка новее
        attempts INTEGER NOT NULL DEFAULT 0,
        next_try REAL NOT NULL DEFAULT 0)""")
    db.execute("CREATE INDEX history_status ON history(status)")
    db.execute("CREATE INDEX fingerprints_find ON fingerprints(find_id)")
    # «Слежу»: лот отслеживается, пока пользователь сам не отменит. find_id — свежая карточка лота
    db.execute("""CREATE TABLE follows (
        find_id INTEGER PRIMARY KEY REFERENCES history(id) ON DELETE CASCADE,
        sold INTEGER NOT NULL DEFAULT 0,          -- продавец уже написал, что продано
        created REAL NOT NULL)""")


MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [
    v1_baseline,
    v2_settings_and_fingerprints,
    v3_hidden_chats,
    v4_cards,
]
LATEST = len(MIGRATIONS)


class MigrationError(RuntimeError):
    pass


def migrate(db: sqlite3.Connection) -> list[int]:
    """Довести базу до последней версии. Возвращает номера применённых миграций."""
    current = db.execute("PRAGMA user_version").fetchone()[0]
    if current > LATEST:
        raise MigrationError(f"База версии {current} новее программы (знаю до {LATEST}). "
                             "Обнови код, прежде чем запускать.")
    applied = []
    for version in range(current + 1, LATEST + 1):
        db.commit()
        db.execute("BEGIN")
        try:
            MIGRATIONS[version - 1](db)
            db.execute(f"PRAGMA user_version = {version}")
            db.commit()
        except Exception as e:
            db.rollback()
            raise MigrationError(f"Миграция {version} не удалась: {e}") from e
        applied.append(version)
    return applied
