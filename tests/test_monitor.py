"""Monitor.handle на настоящих объектах Telethon, без сети."""

import asyncio
import datetime as dt
from types import SimpleNamespace

from telethon.tl.custom import Message
from telethon.tl.types import Channel, ChatPhotoEmpty, PeerChannel, PeerUser, User

from lotmon.app import Monitor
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
        self.sent = []

    async def send(self, decision, post, photos):
        self.sent.append((decision, post))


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
    mon.stats = {"checked": 0, "sent": 0}
    mon._rules, mon._rules_version = [], -1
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
