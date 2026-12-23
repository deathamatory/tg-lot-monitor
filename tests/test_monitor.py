"""Monitor.handle на настоящих объектах Telethon, без сети."""

import asyncio
import datetime as dt
from types import SimpleNamespace

from telethon.tl.custom import Message
from telethon.tl.types import Channel, ChatPhotoEmpty, PeerChannel, PeerUser, User

from lotmon.app import Monitor
from lotmon.notifier import Sent
from lotmon.storage import Store


def channel(cid=555, username="baraholka", broadcast=False):
    return Channel(id=cid, title="Барахолка", photo=ChatPhotoEmpty(), date=dt.datetime.now(),
                   username=username, broadcast=broadcast, megagroup=not broadcast, access_hash=1)


def message(text, mid=10, sender=7, post=False, cid=555):
    m = Message(id=mid, peer_id=PeerChannel(cid), date=dt.datetime.now(dt.timezone.utc),
                message=text, from_id=None if post else PeerUser(sender), post=post)
    return m


class FakeReader:
    def __init__(self, users):
        self.users = users

    async def get_entity(self, peer):
        return self.users[peer.user_id]

    async def get_messages(self, *a, **k):
        return []


class FakeNotifier:
    def __init__(self):
        self.sent, self.edited, self.alerts = [], [], []
        self.errors = []      # что бросить при следующих отправках

    async def send(self, card, photos, photos_done, **state):
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append((card, card.post))
        return Sent(100 + len(self.sent), bool(photos), True)

    async def edit(self, card, **state):
        self.edited.append(card)
        return Sent(card.message_id, card.is_caption, card.with_contact)

    async def alert(self, text):
        if self.errors:
            raise self.errors.pop(0)
        self.alerts.append(text)


def make(tmp_path):
    store = Store(str(tmp_path / "db.sqlite"))
    store.add_search("RTX", ["rtx 30*"], ["куплю"])
    mon = Monitor.__new__(Monitor)
    mon.cfg = SimpleNamespace(verbose=False, max_catchup_hours=6)
    mon.store = store
    vasya = User(id=7, first_name="Вася", username="vasya_pc")
    mon.reader = FakeReader({7: vasya})
    mon.notifier = FakeNotifier()
    mon.skip_chat_ids = set()
    mon.lock = asyncio.Lock()
    mon.stats = {"checked": 0, "matched": 0, "sent": 0}
    mon._rules, mon._rules_version = [], -1
    mon.login_lost = asyncio.Event()
    mon.gap_since, mon.hold_sends, mon.hold_edits, mon.fresh = None, 0.0, 0.0, {}
    return mon, vasya


def test_group_message_sent_with_seller_and_link(tmp_path):
    mon, vasya = make(tmp_path)
    msg = message("Продам RTX 3070 за 300$")
    msg._sender, msg._sender_id = vasya, 7
    asyncio.run(mon.handle(msg, channel()))
    decision, post = mon.notifier.sent[0]
    assert post.link == "https://t.me/baraholka/10"
    assert post.seller_key == "u:7" and post.seller_username == "vasya_pc"
    assert str(decision.price) == "300 USD"


def test_channel_post_seller_from_text_and_repeat(tmp_path):
    mon, _ = make(tmp_path)
    ch = channel(cid=900, username=None, broadcast=True)
    text = "RTX 3060 12gb, 20000р, писать @Seller_One"
    asyncio.run(mon.handle(message(text, mid=1, post=True, cid=900), ch))
    asyncio.run(mon.handle(message(text + " актуально", mid=2, post=True, cid=900), ch))
    assert len(mon.notifier.sent) == 1
    _, post = mon.notifier.sent[0]
    assert post.seller_key == "@seller_one"
    assert post.link == "https://t.me/c/900/1"


def test_non_matching_and_outgoing_ignored(tmp_path):
    mon, vasya = make(tmp_path)
    asyncio.run(mon.handle(message("Продам велосипед"), channel()))
    out = message("RTX 3080")
    out.out = True
    asyncio.run(mon.handle(out, channel()))
    assert mon.notifier.sent == []


class Dialog:
    def __init__(self, entity, msgs):
        self.entity, self.msgs = entity, msgs
        self.date = max(m.date for m in msgs)


class HistoryReader(FakeReader):
    def __init__(self, users, dialogs):
        super().__init__(users)
        self.dialogs = dialogs

    async def iter_dialogs(self):
        for d in self.dialogs:
            yield d

    async def iter_messages(self, entity, limit=None):
        for d in self.dialogs:
            if d.entity is entity:
                for m in sorted(d.msgs, key=lambda m: m.date, reverse=True):
                    yield m


def test_backfill_sends_last_day_only_for_new_search(tmp_path):
    mon, vasya = make(tmp_path)
    now = dt.datetime.now(dt.timezone.utc)
    fresh = message("Продам RTX 3080", mid=1)
    fresh.date = now - dt.timedelta(hours=3)
    old = message("Продам RTX 3090 другой текст совсем", mid=2)
    old.date = now - dt.timedelta(hours=30)
    pixel = message("Pixel 10 pro отдам", mid=3)
    pixel.date = now - dt.timedelta(hours=2)
    for m in (fresh, old, pixel):
        m._sender, m._sender_id = vasya, 7
    mon.reader = HistoryReader({7: vasya}, [Dialog(channel(), [fresh, old, pixel])])
    rtx_id = mon.store.searches()[0].id
    mon.store.mark_backfilled([rtx_id])
    mon.store.add_search("Pixel", ["pixel 1?"])

    async def go():
        task = asyncio.create_task(mon.backfill_loop())
        await asyncio.sleep(1)
        task.cancel()

    asyncio.run(go())
    sent = [post.text for _, post in mon.notifier.sent]
    assert sent == ["Pixel 10 pro отдам"]  # RTX уже проверен раньше, старое не берём
    assert mon.store.pending_backfill() == []


def test_sweep_picks_messages_missed_by_live_stream(tmp_path, monkeypatch):
    import lotmon.app as app
    monkeypatch.setattr(app, "SWEEP_SECONDS", 0.05)
    mon, vasya = make(tmp_path)
    m = message("Продам RTX 3060", mid=1)
    m._sender, m._sender_id = vasya, 7
    mon.reader = HistoryReader({7: vasya}, [Dialog(channel(), [m])])

    async def go():
        task = asyncio.create_task(mon.sweep_loop())
        await asyncio.sleep(1.2)
        task.cancel()

    asyncio.run(go())
    assert len(mon.notifier.sent) == 1  # второй проход не прислал повтор


def test_backfill_period_is_per_search(tmp_path):
    mon, vasya = make(tmp_path)
    now = dt.datetime.now(dt.timezone.utc)
    old = message("Продам RTX 3090 давно", mid=2)
    old.date = now - dt.timedelta(hours=30)
    old._sender, old._sender_id = vasya, 7
    mon.reader = HistoryReader({7: vasya}, [Dialog(channel(), [old])])
    rtx_id = mon.store.searches()[0].id
    mon.store.set_search_setting(rtx_id, "backfill_hours", 72)   # 3 дня: старое попадёт
    off_id = mon.store.add_search("Без проверки", ["3090"])
    mon.store.set_search_setting(off_id, "backfill_hours", 0)     # не проверять прошлое

    asyncio.run(mon.backfill())
    assert [post.text for _, post in mon.notifier.sent] == ["Продам RTX 3090 давно"]
    assert mon.notifier.sent[0][0].search_name == "RTX"
    assert mon.store.pending_backfill() == []


def test_hidden_channel_not_read(tmp_path):
    mon, vasya = make(tmp_path)
    ch = channel(cid=556)
    mon.store.hide_chat(-1000000000556, "Барахолка")   # id так, как его даёт Telethon
    assert not mon.chat_allowed(ch)
    msg = message("Продам RTX 3070 за 300$", cid=556)
    msg._sender, msg._sender_id = vasya, 7
    asyncio.run(mon.handle(msg, ch))
    assert mon.notifier.sent == []

    class Event:
        chat_id = -1000000000556

        async def get_chat(self):
            raise AssertionError("скрытый канал не должен запрашиваться")

    asyncio.run(mon.on_new(Event()))
    asyncio.run(mon.on_edit(Event()))
    mon.store.unhide_chat(-1000000000556)
    assert mon.chat_allowed(ch)
