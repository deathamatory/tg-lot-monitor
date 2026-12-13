"""Прогон диалогов бота без сети: подменяем сессию aiogram."""

import asyncio
import datetime as dt

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from lotmon.bot import build_router
from lotmon.storage import Store

OWNER = 42


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent = []

    async def make_request(self, bot, method, timeout=None):
        self.sent.append(method)
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message(message_id=len(self.sent), date=dt.datetime.now(),
                           chat=Chat(id=OWNER, type="private"), text=method.text)
        if isinstance(method, AnswerCallbackQuery):
            return True
        return True

    async def stream_content(self, *a, **k):
        yield b""

    async def close(self):
        pass


def _setup(tmp_path):
    store = Store(str(tmp_path / "db.sqlite"))
    session = FakeSession()
    bot = Bot("123:ABC", session=session)
    dp = Dispatcher()
    dp.include_router(build_router(store, OWNER))
    return store, session, bot, dp


_uid = [0]


def msg(text, user=OWNER):
    _uid[0] += 1
    return Update(update_id=_uid[0], message=Message(
        message_id=_uid[0], date=dt.datetime.now(), chat=Chat(id=user, type="private"),
        from_user=User(id=user, is_bot=False, first_name="A"), text=text))


def cb(data, user=OWNER):
    _uid[0] += 1
    m = Message(message_id=1, date=dt.datetime.now(), chat=Chat(id=user, type="private"),
                from_user=User(id=1, is_bot=True, first_name="bot"), text="menu")
    return Update(update_id=_uid[0], callback_query=CallbackQuery(
        id=str(_uid[0]), from_user=User(id=user, is_bot=False, first_name="A"),
        chat_instance="x", message=m, data=data))


def test_create_search_dialog(tmp_path):
    store, session, bot, dp = _setup(tmp_path)

    async def go():
        for u in [cb("na"), msg("Видеокарты"), msg("rtx 30*\nrtx 40*"), msg("куплю\nремонт*")]:
            await dp.feed_update(bot, u)

    asyncio.run(go())
    s = store.searches()[0]
    assert (s.name, s.include, s.exclude, s.enabled) == ("Видеокарты", ["rtx 30*", "rtx 40*"],
                                                         ["куплю", "ремонт*"], True)


def test_bad_pattern_rejected_and_toggle_and_delete(tmp_path):
    store, session, bot, dp = _setup(tmp_path)
    sid = store.add_search("A", ["pixel 10"])

    async def go():
        await dp.feed_update(bot, cb(f"pa:{sid}:i"))
        await dp.feed_update(bot, msg("/([/"))
        await dp.feed_update(bot, msg("pixel 11"))
        await dp.feed_update(bot, cb(f"st:{sid}"))
        await dp.feed_update(bot, cb(f"sdy:{sid}"))

    asyncio.run(go())
    texts = [getattr(m, "text", "") or "" for m in session.sent]
    assert any("Не понял" in t for t in texts)
    assert store.searches() == []


def test_stranger_ignored(tmp_path):
    store, session, bot, dp = _setup(tmp_path)
    asyncio.run(dp.feed_update(bot, msg("/start", user=999)))
    assert session.sent == []


def test_hide_seller_from_notification(tmp_path):
    store, session, bot, dp = _setup(tmp_path)
    fid = store.add_find(search_id=1, search_name="A", chat_id=-1, msg_id=1, grouped_id=None,
                         chat_title="Чат", seller_key="u:7", seller_label="Вася", link=None,
                         price=None, tokens=frozenset({"a"}), excerpt="x", kind="new")
    asyncio.run(dp.feed_update(bot, cb(f"hs:{fid}")))
    assert store.is_hidden("u:7")
    rowid = store.hidden_sellers()[0][0]
    asyncio.run(dp.feed_update(bot, cb(f"hu:{rowid}")))
    assert not store.is_hidden("u:7")
