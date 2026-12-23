"""Очередь отправки, обновление карточек при перепостах и «Слежу»."""

import asyncio
import sqlite3
import time

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import EditMessageCaption, EditMessageText, SendMediaGroup, SendMessage, SendPhoto

from lotmon.dedup import same_lot, says_sold
from lotmon.migrations import LATEST, MIGRATIONS
from lotmon.notifier import Notifier, compose, times
from lotmon.pipeline import Post, process
from lotmon.storage import EDIT_DELAY, EDIT_EVERY, Store
from test_bot_flow import OWNER, FakeSession, _buttons, cb, _setup
from test_monitor import channel, make, message

AD = "Продам видеокарту RTX 3070 Palit, майнинга не было, 700 лари, самовывоз"
DAY = 86400


@pytest.fixture
def store(tmp_path):
    s = Store(str(tmp_path / "db.sqlite"))
    s.add_search("RTX", ["rtx 30*"], ["куплю"])
    return s


def post(msg_id, text=AD, seller="u:1", chat=-100, **kw):
    return Post(chat_id=chat, msg_id=msg_id, date=kw.pop("date", time.time()), text=text, seller_key=seller,
                link=f"https://t.me/c/{-chat}/{msg_id}", **kw)


def sent(store, p, message_id=500):
    """Обработать и считать отправленным."""
    d = process(store, p)
    store.card_sent(d.find_id, message_id, False, True)
    return d.find_id


def price(n):
    return AD.replace("700", str(n))


# --- перепосты и цена в карточке ---------------------------------------------
def test_reposts_update_old_card_silently(store):
    first = post(1, date=1765627200)  # 13.12.2025 12:00 UTC
    fid = sent(store, first)
    for i in range(2, 28):
        assert process(store, post(i, chat=-100 - i % 3)) is None
    card = store.card(fid)
    assert card.posts == 27 and card.dirty
    text = compose(card, 4096)
    assert "Выложено 27 раз</a> с 13.12, цена та же" in text
    assert "/27\">" in text              # ссылка ведёт на последний перепост
    assert len(store.history()) == 1
    # пачка перепостов — одна правка, и не сразу
    assert store.pending_edits(time.time()) == []
    assert store.pending_edits(time.time() + EDIT_DELAY + 1) == [fid]
    now = time.time()
    store.card_edited(fid, now)
    process(store, post(50))
    assert store.pending_edits(now + EDIT_EVERY - 5) == []
    assert store.pending_edits(now + EDIT_EVERY + 1) == [fid]


def test_single_post_has_no_repost_line(store):
    text = compose(store.card(sent(store, post(1))), 4096)
    assert "Выложено" not in text and "💰 700 GEL" in text


def test_price_rise_marks_card_without_new_message(store):
    fid = sent(store, post(1))
    assert process(store, post(2, text=price(800))) is None
    text = compose(store.card(fid), 4096)
    assert "🔴 Цена выросла: было 700 GEL, стало <b>800 GEL</b>" in text
    assert "цена та же" not in text
    assert process(store, post(3)) is None          # вернулась
    assert "цена та же" in compose(store.card(fid), 4096)


def test_price_drop_is_new_card_that_continues_the_count(store):
    old = sent(store, post(1))
    process(store, post(2))
    new = process(store, post(3, text=price(600))).find_id
    card = store.card(new)
    assert (card.kind, card.posts, card.status) == ("price_drop", 3, "pending")
    assert "🟢 Цена снизилась: было 700 GEL, стало <b>600 GEL</b>" in compose(card, 4096)
    store.card_sent(new, 501, False, True)
    # дальше обновляется новая карточка, старая не трогается
    process(store, post(4, text=price(600)))
    assert store.card(new).posts == 4
    assert not store.card(old).dirty and store.current_find(old) == new
    process(store, post(5, text=price(700)))
    assert "🔴 Цена выросла: было 600 GEL, стало <b>700 GEL</b>" in compose(store.card(new), 4096)


def test_edit_changes_price_but_not_count(store):
    fid = sent(store, post(1))
    assert process(store, post(1, text=price(800), is_edit=True)) is None
    card = store.card(fid)
    assert card.posts == 1 and card.last_price.amount == 800 and card.dirty
    d = process(store, post(1, text=price(650), is_edit=True))   # снижение правкой: снова уведомление
    assert d.find_id == fid and store.card(fid).message_id is None
    assert store.card(fid).status == "pending"


def test_reaction_on_old_copy_does_not_touch_price(store):
    sent(store, post(1))
    process(store, post(2, chat=-200))
    new = sent(store, post(3, text=price(600)), 501)
    # на старой копии с ценой 700 поставили реакцию: Telegram шлёт это как правку
    assert process(store, post(2, chat=-200, is_edit=True)) is None
    card = store.card(new)
    assert card.last_price.amount == 600 and not card.dirty


def test_removed_card_stays_removed(store):
    fid = sent(store, post(1))
    store.set_find_status(fid, "hidden")
    assert process(store, post(2)) is None
    assert store.pending_edits(time.time() + DAY) == []
    assert store.pending_sends(time.time() + DAY) == []


def test_other_model_of_same_seller_is_not_a_price_change(store):
    fid = sent(store, post(1))
    other = AD.replace("3070", "3060").replace("700 лари", "900 лари")
    assert process(store, post(2, text=other)) is None      # как и раньше: похоже, не присылаем
    assert store.card(fid).posts == 1 and not store.card(fid).dirty
    d = process(store, post(3, text=other.replace("900", "500")))
    assert d.verdict.kind == "new"                           # но не «снизилась с 700 до 500»


@pytest.mark.parametrize("a, b, same", [
    ("RTX 3060 цена 700", "RTX 3060 цена 600", True),
    ("RTX 3060 700₾", "RTX 3070 600₾", False),
    ("RTX3060ti 12gb", "RTX3060ti 12gb коробка 2023", True),
    ("Pixel 10 актуально 13.12", "Pixel 10 актуально 14.12", True),
])
def test_same_lot(a, b, same):
    assert same_lot(a, b) is same


def test_russian_plural():
    assert [times(n) for n in (1, 2, 5, 12, 21, 22, 27)] == [
        "1 раз", "2 раза", "5 раз", "12 раз", "21 раз", "22 раза", "27 раз"]


def test_repost_of_card_sent_by_old_version_is_silent(store):
    now = time.time()
    fid = store.add_history(search_id=1, search_name="RTX", chat_id=-100, msg_id=1, grouped_id=None,
                            chat_title="Чат", seller_key="u:1", seller_label=None, link=None, price=None,
                            excerpt=AD, kind="new")
    from lotmon.dedup import tokens
    from lotmon.price import Price
    store.add_fingerprint(chat_id=-100, msg_id=1, grouped_id=None, seller_key="u:1",
                          price=Price(700, "GEL"), tokens=tokens(AD), find_id=fid)
    assert process(store, post(2)) is None
    assert store.pending_edits(now + DAY) == []
    d = process(store, post(3, text=price(600)))
    assert d.verdict.kind == "price_drop" and store.card(d.find_id).posts == 3


def test_failure_while_recording_leaves_nothing_behind(store, monkeypatch):
    monkeypatch.setattr(store, "add_card", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        process(store, post(1))
    monkeypatch.undo()
    assert not store.already_seen(-100, 1, None)
    assert process(store, post(1)).verdict.kind == "new"


# --- очередь отправки --------------------------------------------------------
def ad_message(mon_user, mid=10, text=AD):
    m = message(text, mid=mid)
    m._sender, m._sender_id = mon_user, 7
    return m


def net_error():
    return TelegramNetworkError(method=None, message="timeout")


def test_failed_send_is_retried_and_survives_restart(tmp_path):
    mon, vasya = make(tmp_path)
    mon.notifier.errors = [net_error()]
    asyncio.run(mon.handle(ad_message(vasya), channel()))
    assert mon.notifier.sent == [] and mon.store.history() == []
    assert mon.store.stats()["pending"] == 1
    asyncio.run(mon.outbox())
    assert mon.notifier.sent == []                    # пауза перед повтором
    mon.store.close()

    mon, _ = make(tmp_path)                           # «перезапуск»: та же база, память пустая
    mon.store.db.execute("UPDATE cards SET next_try = 0")
    asyncio.run(mon.outbox())
    assert [c.post.text for c, _ in mon.notifier.sent] == [AD]
    asyncio.run(mon.outbox())
    asyncio.run(mon.handle(ad_message(vasya), channel()))
    assert len(mon.notifier.sent) == 1                # второй раз не приходит
    assert len(mon.store.history()) == 1 and mon.store.stats()["pending"] == 0


def test_flood_wait_holds_queue(tmp_path):
    mon, vasya = make(tmp_path)
    mon.notifier.errors = [TelegramRetryAfter(method=None, message="flood", retry_after=30)]
    asyncio.run(mon.handle(ad_message(vasya), channel()))
    asyncio.run(mon.handle(ad_message(vasya, 11, "RTX 3090 совсем другая карта, 2000 лари"), channel()))
    assert mon.notifier.sent == [] and mon.store.stats()["pending"] == 2
    mon.hold_sends = 0
    mon.store.db.execute("UPDATE cards SET next_try = 0")
    asyncio.run(mon.outbox())
    assert len(mon.notifier.sent) == 2


def test_unavailable_photos_do_not_block_ad(tmp_path):
    mon, vasya = make(tmp_path)

    async def broken(*a, **k):
        raise ConnectionError

    mon.notifier.errors = [net_error()]
    asyncio.run(mon.handle(ad_message(vasya), channel()))
    mon.fresh.clear()
    mon.reader.get_messages = broken
    for _ in range(2):
        mon.store.db.execute("UPDATE cards SET next_try = 0")
        asyncio.run(mon.outbox())
    assert len(mon.notifier.sent) == 1


def test_seller_hidden_before_sending(tmp_path):
    mon, vasya = make(tmp_path)
    mon.notifier.errors = [net_error()]
    asyncio.run(mon.handle(ad_message(vasya), channel()))
    mon.store.hide_seller("u:7", "Вася")
    mon.store.db.execute("UPDATE cards SET next_try = 0")
    asyncio.run(mon.outbox())
    assert mon.notifier.sent == [] and mon.store.stats()["pending"] == 0
    mon.store.unhide_seller("u:7")
    asyncio.run(mon.handle(ad_message(vasya, 12), channel()))
    assert len(mon.notifier.sent) == 1


def test_repost_edits_card_through_outbox(tmp_path, monkeypatch):
    import lotmon.app as app
    monkeypatch.setattr(app, "EDIT_GAP", 0)
    mon, vasya = make(tmp_path)
    for mid in (10, 11, 12):
        asyncio.run(mon.handle(ad_message(vasya, mid), channel()))
    asyncio.run(mon.outbox())
    assert mon.notifier.edited == []
    mon.store.db.execute("UPDATE cards SET next_try = 0")
    asyncio.run(mon.outbox())
    asyncio.run(mon.outbox())
    assert [c.posts for c in mon.notifier.edited] == [3]
    assert len(mon.notifier.sent) == 1


# --- отправка и правка через настоящий aiogram ----------------------------------
class Session(FakeSession):
    """Ошибки по типу метода: {SendMessage: [ошибка, ...]}."""
    def __init__(self, errors=None):
        super().__init__()
        self.errors = errors or {}

    async def make_request(self, bot, method, timeout=None):
        queue = self.errors.get(type(method))
        if queue:
            self.sent.append(method)
            text = queue.pop(0)
            raise TelegramBadRequest(method=method, message=text)
        result = await super().make_request(bot, method, timeout)
        if isinstance(method, SendPhoto):
            from types import SimpleNamespace
            return SimpleNamespace(message_id=len(self.sent))
        return result


def run_notifier(session, coro):
    async def go():
        return await coro(Notifier(Bot("123:ABC", session=session), OWNER))
    return asyncio.run(go())


def card_for(store, **kw):
    d = process(store, post(1, seller_user_id=1, seller_username=None, **kw))
    return store.card(d.find_id)


def test_photo_card_is_edited_as_caption_and_keeps_buttons(store):
    card, session = card_for(store), Session()
    res = run_notifier(session, lambda n: n.send(card, [b"jpg"], lambda: None))
    assert res.is_caption and isinstance(session.sent[0], SendPhoto)
    store.card_sent(card.find_id, res.message_id, res.is_caption, res.with_contact)
    process(store, post(2))
    card = store.card(card.find_id)
    session = Session()
    run_notifier(session, lambda n: n.edit(card, seller_hidden=True))
    edit = session.sent[0]
    assert isinstance(edit, EditMessageCaption) and edit.message_id == res.message_id
    assert "Выложено 2 раза" in edit.caption
    data = _buttons(edit.reply_markup)
    assert data == [f"fo:{card.find_id}", f"ni:{card.find_id}", f"hx:{card.find_id}", f"hc:{card.find_id}"]
    urls = [b.url for row in edit.reply_markup.inline_keyboard for b in row if b.url]
    assert "tg://user?id=1" in urls and card.post.link in urls


def test_text_card_edit_and_deleted_message(store):
    card, session = card_for(store), Session()
    res = run_notifier(session, lambda n: n.send(card, [], lambda: None))
    assert not res.is_caption
    store.card_sent(card.find_id, res.message_id, False, False)
    card = store.card(card.find_id)
    session = Session({EditMessageText: ["Bad Request: message to edit not found"]})
    assert run_notifier(session, lambda n: n.edit(card)) is None
    session = Session({EditMessageText: ["Bad Request: message is not modified"]})
    assert run_notifier(session, lambda n: n.edit(card)).message_id == res.message_id
    store.card_edited(card.find_id, time.time(), gone=True)
    process(store, post(3))
    assert store.pending_edits(time.time() + DAY) == []      # удалил сам — не возвращаем


def test_contact_button_rejected(store):
    card = card_for(store)
    session = Session({SendMessage: ["Bad Request: BUTTON_USER_PRIVACY_RESTRICTED"]})
    res = run_notifier(session, lambda n: n.send(card, [], lambda: None))
    assert not res.with_contact and len(session.sent) == 2


def test_album_is_not_sent_twice(store):
    card, done = card_for(store), []
    session = Session({SendMessage: ["Bad Request: BUTTON_USER_INVALID"]})
    run_notifier(session, lambda n: n.send(card, [b"1", b"2"], lambda: done.append(1)))
    assert [type(m) for m in session.sent] == [SendMediaGroup, SendMessage, SendMessage]
    assert done == [1]


def test_bad_photo_falls_back_to_text(store):
    card = card_for(store)
    session = Session({SendPhoto: ["Bad Request: IMAGE_PROCESS_FAILED"] * 2})
    res = run_notifier(session, lambda n: n.send(card, [b"jpg"], lambda: None))
    assert not res.is_caption and isinstance(session.sent[-1], SendMessage)


# --- «Слежу» -------------------------------------------------------------------
def followed(store, **kw):
    fid = sent(store, post(1, **kw))
    assert store.follow(fid)
    return fid


def test_followed_price_rise_and_drop_notify(store):
    fid = followed(store)
    up = process(store, post(2, text=price(800), chat=-200))
    assert up.verdict.kind == "price_rise"
    assert "🔴 Цена выросла: было 700 GEL, стало <b>800 GEL</b>" in compose(store.card(up.find_id), 4096)
    assert process(store, post(3, text=price(800))) is None     # та же новая цена: тихо
    # снижение считаем от последней цены, а не от самой низкой
    down = process(store, post(4, text=price(750)))
    assert down.verdict.kind == "price_drop" and down.verdict.old_price.amount == 800
    assert [c.find_id for c in store.follows()] == [down.find_id]
    assert store.current_find(fid) == down.find_id
    store.unfollow(down.find_id)
    assert process(store, post(5, text=price(900))) is None     # больше не следим: только пометка


def test_followed_lot_is_known_after_dedup_window(store):
    store.set_setting("dedup_days", 7)
    store.set_setting("history_days", 30)
    fid = followed(store)
    other = sent(store, post(9, seller="u:2", text="RTX 3090 Asus, на гарантии, 2000 лари"), 502)
    store.db.execute("UPDATE fingerprints SET created = created - ?", (100 * DAY,))
    store.db.execute("UPDATE history SET created = created - ?", (100 * DAY,))
    store.cleanup()
    assert store.card(fid) and not store.card(other)
    assert process(store, post(2)) is None
    assert store.card(fid).posts == 2
    assert process(store, post(3, text=price(650))).verdict.kind == "price_drop"


def test_followed_works_without_search(store):
    followed(store)
    store.set_enabled(1, False)
    assert process(store, post(2, text=price(650))).verdict.kind == "price_drop"
    assert process(store, post(3, text="RTX 3080 другая, 900 лари", seller="u:5")) is None


def test_sold_by_edit_repost_and_reply(store):
    fid = followed(store)
    d = process(store, post(1, text="ПРОДАНО", is_edit=True))
    assert d.verdict.kind == "sold"
    text = compose(store.card(d.find_id), 4096)
    assert "✅ <b>Продавец пишет, что продано</b>" in text and "RTX 3070 Palit" in text
    assert "💰 700 GEL" in text
    store.card_sent(d.find_id, 501, False, True)
    # остальные копии он тоже помечает: второй раз не пишем
    assert process(store, post(2, text="Продано! " + AD)) is None
    # выложил снова: тихо снимаем отметку, следующее «продано» снова придёт
    assert process(store, post(3)) is None
    assert not store.follows()[0].sold
    assert "выложено снова" in compose(store.follows()[0], 4096)
    d = process(store, post(4, text="Продал, спасибо", reply_to=3))
    assert d.verdict.kind == "sold" and "RTX 3070 Palit" in store.card(d.find_id).post.text
    assert store.current_find(fid) == d.find_id


def test_sold_ignores_strangers_and_negation(store):
    followed(store)
    assert process(store, post(2, text="продано?", seller="u:99", reply_to=1)) is None
    assert process(store, post(3, text="ещё не продано", reply_to=1)) is None
    assert process(store, post(4, text=AD + ". Не продано!")) is None
    assert says_sold("Продано") and says_sold("გაყიდულია") and not says_sold("Продаю, продал старую")
    assert not says_sold("продана".replace("продана", "распродажа"))


def test_sold_word_means_nothing_without_follow(store):
    sent(store, post(1))
    assert process(store, post(1, text="Продано. " + AD, is_edit=True)) is None


def test_similar_ad_of_other_model_does_not_disturb_follow(store):
    followed(store)
    other = AD.replace("3070", "3060").replace("700", "900")
    assert process(store, post(2, text=other)) is None
    assert store.follows()[0].last_price.amount == 700


class FollowReader:
    def __init__(self, alive, error=False):
        self.alive, self.error = alive, error

    async def get_entity(self, chat_id):
        return channel(cid=555)

    async def get_messages(self, chat, ids=None):
        if self.error:
            raise ValueError("no access")
        return [self.alive.get(i) for i in ids]


def test_follow_check_notices_deleted_and_edited(tmp_path, monkeypatch):
    mon, vasya = make(tmp_path)
    asyncio.run(mon.handle(ad_message(vasya), channel()))
    fid = mon.notifier.sent[0][0].find_id
    mon.store.follow(fid)
    mon.reader = FollowReader({}, error=True)
    asyncio.run(mon.check_follows())
    assert not mon.store.card(fid).deleted                # нет доступа — не значит удалено
    mon.reader = FollowReader({})
    asyncio.run(mon.check_follows())
    card = mon.store.card(fid)
    assert card.deleted and card.dirty and len(mon.notifier.sent) == 1   # только тихая пометка
    assert "Это ещё не значит, что продано" in compose(card, 4096)
    asyncio.run(mon.handle(ad_message(vasya, 20), channel()))            # выложил снова
    assert not mon.store.card(fid).deleted
    mon.reader = FollowReader({20: ad_message(vasya, 20, price(650))})   # пропущенная правка
    asyncio.run(mon.check_follows())
    assert mon.notifier.sent[-1][0].kind == "price_drop"


def test_follow_buttons_and_menu(tmp_path):
    store, session, bot, dp = _setup(tmp_path)
    store.add_search("RTX", ["rtx 30*"])
    old = sent(store, post(1), 1)
    new = sent(store, post(2, text=price(600)), 2)

    def press(data):
        asyncio.run(dp.feed_update(bot, cb(data)))

    press(f"fo:{old}")                                  # кнопка под старой карточкой того же лота
    assert [c.find_id for c in store.follows()] == [new]
    press("m")
    assert any("Слежу (1)" in b.text for row in session.sent[-2].reply_markup.inline_keyboard for b in row)
    press("fl")
    assert "600 GEL · выложено 2 раза" in session.sent[-2].text
    press(f"fu:{new}")
    assert store.follows() == [] and "ни за чем не следишь" in session.sent[-2].text
    press(f"fo:{new}")
    press(f"fx:{new}")
    assert store.follows() == []
    store.follow(new)
    press(f"ni:{new}")                                  # тестовое нажатие приходит с сообщения 1, а карточка — 2
    assert store.find(new).status == "sent" and store.follows()
    store.db.execute("UPDATE cards SET message_id = 1 WHERE find_id = ?", (new,))
    press(f"ni:{new}")
    assert store.find(new).status == "hidden" and store.follows() == []


# --- потеря входа ----------------------------------------------------------------
def test_login_loss_told_once(tmp_path):
    from telethon.errors import AuthKeyUnregisteredError
    mon, _ = make(tmp_path)

    class Dead:
        async def connect(self):
            pass

        async def __call__(self, request):
            raise AuthKeyUnregisteredError(request=None)

    mon.reader = Dead()
    assert asyncio.run(mon.login_ok()) is False
    asyncio.run(mon.tell_login_lost())
    asyncio.run(mon.tell_login_lost())                   # после «перезапуска» молчим
    assert len(mon.notifier.alerts) == 1 and "Вход в Telegram слетел" in mon.notifier.alerts[0]


def test_other_errors_are_not_login_loss(tmp_path):
    from telethon.errors import FloodWaitError
    mon, _ = make(tmp_path)

    class Busy:
        async def connect(self):
            pass

        async def __call__(self, request):
            raise FloodWaitError(request=None, capture=5)

    mon.reader = Busy()
    with pytest.raises(FloodWaitError):
        asyncio.run(mon.login_ok())


def test_sweep_detects_login_loss_and_keeps_gap(tmp_path, monkeypatch):
    import lotmon.app as app
    from telethon.errors import SessionRevokedError
    monkeypatch.setattr(app, "SWEEP_SECONDS", 0.01)
    mon, _ = make(tmp_path)

    async def dead(*a, **k):
        raise SessionRevokedError(request=None)

    mon.catch_up = dead
    before = time.time()
    asyncio.run(asyncio.wait_for(mon.sweep_loop(), 2))
    assert mon.login_lost.is_set()
    mon.save_covered()
    assert mon.store.get("covered_until") <= before - 59   # после нового входа догоним отсюда


# --- миграция базы, которая сейчас на сервере ---------------------------------------
def test_v3_database_migrates(tmp_path):
    path = str(tmp_path / "v3.sqlite")
    db = sqlite3.connect(path)
    for version, step in enumerate(MIGRATIONS[:3], start=1):
        step(db)
        db.execute(f"PRAGMA user_version = {version}")
    import json
    from lotmon.dedup import tokens
    now, toks = time.time(), json.dumps(sorted(tokens(AD)), ensure_ascii=False)
    db.execute("INSERT INTO searches(id, name, enabled, created, backfilled) VALUES(1, 'RTX', 1, 0, 1)")
    db.execute("INSERT INTO patterns(search_id, kind, text) VALUES(1, 'include', 'rtx 30*')")
    db.execute("INSERT INTO hidden_sellers VALUES('u:9', 'x', 0)")
    db.execute("INSERT INTO hidden_chats VALUES(-5, 'x', 0)")
    for i, status in ((7, "sent"), (8, "hidden")):
        db.execute("INSERT INTO history(id, search_id, search_name, chat_id, msg_id, status, created) "
                   "VALUES(?, 1, 'RTX', -100, ?, ?, ?)", (i, i, status, now))
    for mid in (7, 30):                                  # присланное и повтор
        db.execute("INSERT INTO fingerprints(chat_id, msg_id, seller_key, tokens, price_amount, "
                   "price_currency, created) VALUES(-100, ?, 'u:1', ?, 700, 'GEL', ?)", (mid, toks, now))
    db.execute("INSERT INTO fingerprints(chat_id, msg_id, seller_key, tokens, price_amount, price_currency, "
               "created) VALUES(-100, 40, 'u:3', ?, 60700, 'GEL', ?)",
               (json.dumps(["rtx", "3060", "700", "лари", "торг"], ensure_ascii=False), now))
    db.commit()
    db.close()

    store = Store(path)
    assert store.db.execute("PRAGMA user_version").fetchone()[0] == LATEST
    assert [f.id for f in store.history()] == [7, 8] or [f.id for f in store.history()] == [8, 7]
    assert store.is_hidden("u:9") and store.is_chat_hidden(-5) and store.pending_backfill() == []
    assert {p.find_id for p in store.past_finds(0)} == {7, None}
    # цена, к которой прилип номер модели, исправлена: после обновления нет ложного «подешевело»
    glued = [p.price.amount for p in store.past_finds(0) if p.seller_key == "u:3"]
    assert glued == [700]
    assert process(store, post(41, text="RTX 3060 700 лари, торг", seller="u:3")) is None
    # ничего из старого не отправляется заново
    assert store.pending_sends(now + DAY) == [] and store.pending_edits(now + DAY) == []
    assert process(store, post(31)) is None
    assert process(store, post(32, text=price(600))).verdict.kind == "price_drop"
    assert store.db.execute("PRAGMA foreign_key_check").fetchall() == []
