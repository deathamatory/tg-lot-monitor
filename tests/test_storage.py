"""Миграции, настройки и чистка базы."""

import json
import sqlite3
import time

import pytest

from lotmon import settings as S
from lotmon.migrations import LATEST, MigrationError
from lotmon.pipeline import Post, process
from lotmon.storage import HISTORY_MAX_ROWS, Store

OLD_SCHEMA = """
CREATE TABLE searches (id INTEGER PRIMARY KEY, name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL);
CREATE TABLE patterns (id INTEGER PRIMARY KEY,
    search_id INTEGER NOT NULL REFERENCES searches(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('include', 'exclude')), text TEXT NOT NULL);
CREATE TABLE hidden_sellers (key TEXT PRIMARY KEY, label TEXT, created REAL NOT NULL);
CREATE TABLE finds (id INTEGER PRIMARY KEY, search_id INTEGER, search_name TEXT,
    chat_id INTEGER NOT NULL, msg_id INTEGER NOT NULL, grouped_id INTEGER, chat_title TEXT,
    seller_key TEXT, seller_label TEXT, link TEXT, price_amount REAL, price_currency TEXT,
    tokens TEXT, excerpt TEXT, kind TEXT NOT NULL DEFAULT 'new',
    status TEXT NOT NULL DEFAULT 'sent', created REAL NOT NULL, UNIQUE (chat_id, msg_id));
CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT);
"""


def make_old_db(path, with_backfilled=True):
    """База в том виде, в каком её оставила прошлая версия бота (user_version = 0)."""
    db = sqlite3.connect(path)
    db.executescript(OLD_SCHEMA)
    if with_backfilled:
        db.execute("ALTER TABLE searches ADD COLUMN backfilled INTEGER NOT NULL DEFAULT 0")
    now = time.time()
    db.execute("INSERT INTO searches(id, name, enabled, created) VALUES(1, 'RTX', 1, ?)", (now,))
    db.execute("INSERT INTO patterns(search_id, kind, text) VALUES(1, 'include', 'rtx')")
    db.execute("INSERT INTO patterns(search_id, kind, text) VALUES(1, 'exclude', 'куплю')")
    db.execute("INSERT INTO hidden_sellers VALUES('u:9', 'Спамер', ?)", (now,))
    toks = json.dumps(["rtx", "3080", "продам"])
    db.execute("INSERT INTO finds(id, search_id, search_name, chat_id, msg_id, seller_key, tokens, "
               "excerpt, kind, status, created, price_amount, price_currency) "
               "VALUES(5, 1, 'RTX', -1, 10, 'u:7', ?, 'Продам RTX 3080', 'new', 'sent', ?, 30000, 'RUB')",
               (toks, now))
    db.execute("INSERT INTO finds(id, search_id, search_name, chat_id, msg_id, seller_key, tokens, "
               "excerpt, kind, status, created) VALUES(6, 1, 'RTX', -1, 11, 'u:7', ?, 'повтор', "
               "'repeat', 'skipped', ?)", (toks, now))
    for k, v in (("paused", False), ("include_private", True), ("dedup_days", 90),
                 ("covered_until", now), ("await", None)):
        db.execute("INSERT INTO kv VALUES(?, ?)", (k, json.dumps(v)))
    db.commit()
    db.close()


@pytest.mark.parametrize("with_backfilled", [True, False])
def test_old_database_migrates_without_losing_data(tmp_path, with_backfilled):
    path = str(tmp_path / "old.sqlite")
    make_old_db(path, with_backfilled)
    store = Store(path)

    assert store.db.execute("PRAGMA user_version").fetchone()[0] == LATEST
    s = store.searches()[0]
    assert (s.name, s.include, s.exclude) == ("RTX", ["rtx"], ["куплю"])
    assert store.is_hidden("u:9")
    # настройки переехали из kv, служебное состояние осталось
    assert store.setting("include_private") is True
    assert store.setting("dedup_days") == 90
    assert store.get("covered_until") is not None
    assert store.db.execute("SELECT COUNT(*) FROM kv WHERE key = 'dedup_days'").fetchone()[0] == 0
    # история: только присланное, id сохранён (на него ссылаются кнопки уведомлений)
    assert [f.id for f in store.history()] == [5]
    assert store.find(5).seller_key == "u:7"
    # отпечатки: оба сообщения, включая пропущенный повтор
    assert store.already_seen(-1, 10, None) and store.already_seen(-1, 11, None)
    assert len(store.past_finds(0)) == 2
    store.close()

    # повторный запуск ничего не делает
    again = Store(path)
    assert [f.id for f in again.history()] == [5]
    again.close()


def test_new_database_gets_latest_schema(tmp_path):
    store = Store(str(tmp_path / "new.sqlite"))
    assert store.db.execute("PRAGMA user_version").fetchone()[0] == LATEST
    assert store.setting("dedup_days") == 30


def test_newer_database_is_refused(tmp_path):
    path = str(tmp_path / "future.sqlite")
    db = sqlite3.connect(path)
    db.execute(f"PRAGMA user_version = {LATEST + 1}")
    db.close()
    with pytest.raises(MigrationError):
        Store(path)


def test_settings_validated_and_defaults(tmp_path):
    store = Store(str(tmp_path / "s.sqlite"))
    sid = store.add_search("A", ["a"])
    assert store.search_setting(sid, "backfill_hours") == 24
    store.set_search_setting(sid, "backfill_hours", 72)
    assert store.search_setting(sid, "backfill_hours") == 72
    with pytest.raises(ValueError):
        store.set_search_setting(sid, "backfill_hours", 5)
    with pytest.raises(ValueError):
        store.set_setting("dedup_days", 1)
    with pytest.raises(KeyError):
        store.setting("nope")
    # значение, которого больше нет среди вариантов, читается как значение по умолчанию
    store.db.execute("INSERT INTO settings VALUES('history_days', '999')")
    assert store.setting("history_days") == S.get("history_days").default
    # настройки поиска удаляются вместе с поиском
    store.delete_search(sid)
    assert store.db.execute("SELECT COUNT(*) FROM search_settings").fetchone()[0] == 0


def test_every_setting_default_is_valid():
    for spec in S.REGISTRY:
        assert spec.validate(spec.default) == spec.default


def test_repeat_goes_to_fingerprints_not_history(tmp_path):
    store = Store(str(tmp_path / "r.sqlite"))
    store.add_search("RTX", ["rtx 30*"])
    now = time.time()
    first = Post(chat_id=-1, msg_id=1, date=now, text="Продам RTX 3080 отличная", seller_key="u:1")
    again = Post(chat_id=-2, msg_id=5, date=now, text="Продам RTX 3080 отличная", seller_key="u:1")
    assert process(store, first, now=now)
    assert store.history() == []                      # ещё не ушло
    store.card_sent(store.pending_sends(now + 1)[0], 100, False, True)
    assert process(store, again, now=now) is None
    assert len(store.history()) == 1
    assert store.already_seen(-2, 5, None)


def test_cleanup_respects_settings_and_row_cap(tmp_path):
    store = Store(str(tmp_path / "c.sqlite"))
    now = time.time()
    day = 86400
    store.set_setting("dedup_days", 7)
    store.set_setting("history_days", 30)
    for i, age in enumerate((1, 10, 40)):
        store.add_fingerprint(chat_id=-1, msg_id=i, grouped_id=None, seller_key=None, price=None,
                              tokens={"x"})
        store.add_history(search_id=1, search_name="A", chat_id=-1, msg_id=i, grouped_id=None,
                          chat_title=None, seller_key=None, seller_label=None, link=None,
                          price=None, excerpt="x", kind="new")
        store.db.execute("UPDATE fingerprints SET created = ? WHERE msg_id = ?", (now - age * day, i))
        store.db.execute("UPDATE history SET created = ? WHERE msg_id = ?", (now - age * day, i))
    store.db.commit()
    removed = store.cleanup(now)
    assert removed == {"fingerprints": 2, "history": 1}
    assert store.stats()["fingerprints"] == 1 and store.stats()["history"] == 2


def test_history_row_cap(tmp_path):
    store = Store(str(tmp_path / "cap.sqlite"))
    now = time.time()
    store.db.executemany(
        "INSERT INTO history(chat_id, msg_id, kind, status, created) VALUES(-1, ?, 'new', 'sent', ?)",
        [(i, now - i) for i in range(HISTORY_MAX_ROWS + 3)])
    store.db.commit()
    assert store.cleanup(now)["history"] == 3
    assert store.stats()["history"] == HISTORY_MAX_ROWS


def test_vacuum_once_a_day(tmp_path):
    store = Store(str(tmp_path / "v.sqlite"))
    now = time.time()
    assert store.vacuum_if_due(now) is True
    assert store.vacuum_if_due(now + 3600) is False
    assert store.vacuum_if_due(now + 86400 + 1) is True
    assert store.stats()["size_kb"] > 0


def test_v2_database_gets_hidden_chats_and_keeps_data(tmp_path):
    """База на версии 2 (как на сервере сейчас) переходит на 3 без потерь."""
    from lotmon.migrations import MIGRATIONS
    path = str(tmp_path / "v2.sqlite")
    db = sqlite3.connect(path)
    for version, step in enumerate(MIGRATIONS[:2], start=1):
        step(db)
        db.execute(f"PRAGMA user_version = {version}")
    db.execute("INSERT INTO searches(id, name, enabled, created) VALUES(1, 'Монитор', 1, 0)")
    db.execute("INSERT INTO patterns(search_id, kind, text) VALUES(1, 'include', 'монитор')")
    db.execute("INSERT INTO hidden_sellers VALUES('u:9', 'Спамер', 0)")
    db.execute("INSERT INTO history(id, search_id, search_name, chat_id, msg_id, chat_title, "
               "created) VALUES(3, 1, 'Монитор', -1005, 7, 'Новости', ?)", (time.time(),))
    db.commit()
    db.close()

    store = Store(path)
    assert store.db.execute("PRAGMA user_version").fetchone()[0] == LATEST
    assert store.searches()[0].include == ["монитор"]
    assert store.is_hidden("u:9")
    f = store.find(3)
    assert f.chat_id == -1005 and f.chat_title == "Новости"
    assert store.hidden_chats() == []
    store.hide_chat(f.chat_id, f.chat_title)
    assert store.is_chat_hidden(-1005) and store.hidden_chats() == [(-1005, "Новости")]
    store.unhide_chat(-1005)
    assert not store.is_chat_hidden(-1005)
