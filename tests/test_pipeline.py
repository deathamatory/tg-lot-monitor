import time

import pytest

from lotmon.pipeline import Post, process
from lotmon.storage import Store

AD = "Продам видеокарту RTX 3070 Palit, майнинга не было, 30 000 ₽, Москва, самовывоз"


@pytest.fixture
def store(tmp_path):
    s = Store(str(tmp_path / "db.sqlite"))
    s.add_search("RTX", ["rtx 30*"], ["куплю"])
    return s


def post(msg_id, text=AD, seller="u:1", chat=-100, **kw):
    return Post(chat_id=chat, msg_id=msg_id, date=time.time(), text=text, seller_key=seller, **kw)


def test_new_then_same_message_ignored(store):
    assert process(store, post(1)).verdict.kind == "new"
    assert process(store, post(1)) is None


def test_repeat_from_same_seller_skipped(store):
    process(store, post(1))
    assert process(store, post(2, text=AD + " Актуально!")) is None


def test_repeat_with_lower_price_sent(store):
    process(store, post(1))
    d = process(store, post(2, text=AD.replace("30 000", "27 000")))
    assert d.verdict.kind == "price_drop"
    assert d.verdict.old_price.amount == 30000


def test_same_text_in_other_chat_is_repeat(store):
    process(store, post(1, seller="chat:-100"))
    assert process(store, post(5, seller="chat:-200", chat=-200)) is None


def test_other_seller_other_text_is_new(store):
    process(store, post(1))
    other = "RTX 3060 Gigabyte 12GB, гарантия ДНС до лета, 22к"
    assert process(store, post(2, text=other, seller="u:2")).verdict.kind == "new"


def test_hidden_seller_and_pause_and_exclusion(store):
    store.hide_seller("u:1", "Вася")
    assert process(store, post(1)) is None
    assert process(store, post(2, text="Куплю rtx 3060", seller="u:3")) is None
    store.set_setting("paused", True)
    assert process(store, post(3, seller="u:4")) is None


def test_album_counted_once(store):
    assert process(store, post(1, grouped_id=77))
    assert process(store, post(2, grouped_id=77, seller="u:9", text="rtx 3090 другое описание 1")) is None


def test_old_post_ignored(store):
    old = post(1)
    old.date = time.time() - 7200
    assert process(store, old, max_age_seconds=3600) is None


def test_edit_with_price_drop(store):
    process(store, post(1))
    edited = post(1, text=AD.replace("30 000", "25 000"), is_edit=True)
    assert process(store, edited).verdict.kind == "price_drop"
    assert process(store, post(1, is_edit=True, text=AD.replace("30 000", "25 000"))) is None


def test_disabled_search(store):
    store.set_enabled(store.searches()[0].id, False)
    assert process(store, post(1)) is None


def test_only_search_ids_limits_matching(store):
    other = store.add_search("Pixel", ["pixel 1?"])
    assert process(store, post(1), only_search_ids={other}) is None
    assert process(store, post(2, text="Pixel 10 pro", seller="u:5"), only_search_ids={other})


def test_backfill_flags_and_migration(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.sqlite")
    db = sqlite3.connect(path)  # БД из прошлой версии, без колонки backfilled
    db.executescript("CREATE TABLE searches (id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
                     "enabled INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL);"
                     "INSERT INTO searches VALUES (1, 'old', 1, 0);")
    db.commit()
    db.close()
    s = Store(path)
    assert s.pending_backfill() == [1]
    s.mark_backfilled([1])
    new = s.add_search("new", ["x"])
    assert s.pending_backfill() == [new]


def test_hidden_chat_skipped_other_chats_still_sent(store):
    store.hide_chat(-100, "Новости")
    assert process(store, post(1, chat=-100)) is None
    assert process(store, post(2, chat=-200, seller="u:2")).verdict.kind == "new"
    store.unhide_chat(-100)
    assert process(store, post(3, chat=-100, seller="u:3",
                               text=AD.replace("3070", "3080"))).verdict.kind == "new"
