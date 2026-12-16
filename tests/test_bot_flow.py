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
    fid = store.add_history(search_id=1, search_name="A", chat_id=-1, msg_id=1, grouped_id=None,
                         chat_title="Чат", seller_key="u:7", seller_label="Вася", link=None,
                         price=None, excerpt="x", kind="new")
    asyncio.run(dp.feed_update(bot, cb(f"hs:{fid}")))
    assert store.is_hidden("u:7")
    rowid = store.hidden_sellers()[0][0]
    asyncio.run(dp.feed_update(bot, cb(f"hu:{rowid}")))
    assert not store.is_hidden("u:7")


def test_settings_menus_built_from_registry(tmp_path):
    store, session, bot, dp = _setup(tmp_path)
    sid = store.add_search("A", ["a"])
    store.mark_backfilled([sid])

    async def go():
        await dp.feed_update(bot, cb("set"))
        await dp.feed_update(bot, cb("g:include_private:t"))
        await dp.feed_update(bot, cb("g:dedup_days:0"))       # 7 дней
        await dp.feed_update(bot, cb("g:history_days:2"))     # 180 дней
        await dp.feed_update(bot, cb(f"sg:{sid}"))
        await dp.feed_update(bot, cb(f"ss:{sid}:backfill_hours:2"))   # 3 дня
        await dp.feed_update(bot, cb(f"sb:{sid}"))
        await dp.feed_update(bot, cb("ps"))

    asyncio.run(go())
    assert store.setting("include_private") is True
    assert store.setting("dedup_days") == 7
    assert store.setting("history_days") == 180
    assert store.search_setting(sid, "backfill_hours") == 72
    assert store.pending_backfill() == [sid]
    assert store.setting("paused") is True
    texts = [getattr(m, "text", "") or "" for m in session.sent]
    assert any("Хранить историю находок" in t for t in texts)
    assert any("3 дня" in t for t in texts)


def _find(store, chat_id=-1005, seller_key="@spam", title="Новости мониторинга"):
    return store.add_history(search_id=1, search_name="Монитор", chat_id=chat_id, msg_id=1,
                             grouped_id=None, chat_title=title, seller_key=seller_key,
                             seller_label="@spam", link=None, price=None, excerpt="x", kind="new")


def _buttons(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]


def test_notification_buttons_are_clear():
    from lotmon.notifier import keyboard
    from lotmon.pipeline import Post
    p = Post(chat_id=-1005, msg_id=1, date=0, text="x", seller_key="u:7",
             link="https://t.me/news/1")
    texts = [b.text for row in keyboard(9, p).inline_keyboard for b in row]
    assert texts[:3] == ["🗑 Убрать это объявление", "🙈 Скрыть продавца", "🔇 Скрыть канал"]
    p.seller_key = None
    assert "hs:9" not in _buttons(keyboard(9, p)) and "hc:9" in _buttons(keyboard(9, p))


def test_hide_channel_from_notification_and_return(tmp_path):
    from aiogram.methods import EditMessageReplyMarkup
    store, session, bot, dp = _setup(tmp_path)
    fid = _find(store)
    asyncio.run(dp.feed_update(bot, cb(f"hc:{fid}")))
    assert store.is_chat_hidden(-1005)
    assert store.hidden_chats() == [(-1005, "Новости мониторинга")]
    edits = [m for m in session.sent if isinstance(m, EditMessageReplyMarkup)]
    assert f"hcx:{fid}" in _buttons(edits[-1].reply_markup)
    alert = [m for m in session.sent if isinstance(m, AnswerCallbackQuery)][-1]
    assert "больше не читает" in alert.text and "Скрытые" in alert.text

    asyncio.run(dp.feed_update(bot, cb(f"hcx:{fid}")))
    assert not store.is_chat_hidden(-1005)

    # и через меню «Скрытые» → «Каналы»
    store.hide_chat(-1005, "Новости мониторинга")
    store.hide_seller("u:7", "Вася")

    async def go():
        await dp.feed_update(bot, cb("hl"))
        await dp.feed_update(bot, cb("hl:c"))
        await dp.feed_update(bot, cb("hcu:-1005"))
        await dp.feed_update(bot, cb("hl:s"))

    asyncio.run(go())
    assert not store.is_chat_hidden(-1005)
    assert store.is_hidden("u:7")
    texts = [getattr(m, "text", "") or "" for m in session.sent]
    assert any("Каналы и группы: 1" in t and "Продавцы: 1" in t for t in texts)
    assert any("Скрытые продавцы" in t for t in texts)


def test_not_interesting_remembers_nothing(tmp_path):
    store, session, bot, dp = _setup(tmp_path)
    fid = _find(store)
    asyncio.run(dp.feed_update(bot, cb(f"ni:{fid}")))
    assert store.find(fid).status == "hidden"
    assert not store.is_chat_hidden(-1005) and not store.is_hidden("@spam")
