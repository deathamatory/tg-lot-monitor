"""Читатель: твой аккаунт Telegram через Telethon. Превращает сообщение в Post и достаёт фото."""

from __future__ import annotations

import re

from telethon import TelegramClient, utils
from telethon.tl.types import Channel, Chat, MessageMediaPhoto, PeerChannel, PeerUser, User

from .post import Post

_CONTACT = re.compile(r"(?:t\.me/|@)([A-Za-z][A-Za-z0-9_]{3,31})\b")
_SKIP_USERNAMES = {"joinchat", "addlist", "share", "proxy", "c"}
MAX_PHOTOS = 10


def chat_kind(chat) -> str:
    if isinstance(chat, User):
        return "bot" if chat.bot else "private"
    if isinstance(chat, Channel):
        return "channel" if chat.broadcast else "group"
    if isinstance(chat, Chat):
        return "group"
    return "other"


def message_link(chat, msg_id: int) -> str | None:
    username = getattr(chat, "username", None)
    if username:
        return f"https://t.me/{username}/{msg_id}"
    if isinstance(chat, Channel):
        return f"https://t.me/c/{chat.id}/{msg_id}"
    return None  # обычные группы и личка ссылок на сообщения не имеют


def _user_label(u: User) -> str:
    name = " ".join(x for x in (u.first_name, u.last_name) if x) or "без имени"
    return f"{name} (@{u.username})" if u.username else name


async def describe_seller(client: TelegramClient, msg, chat) -> dict:
    """Кто продавец. Пересланное — автор оригинала; в группе — отправитель;
    в канале — первый @контакт из текста, иначе сам канал."""
    fwd = msg.fwd_from
    if fwd and fwd.from_id:
        if isinstance(fwd.from_id, PeerUser):
            try:
                u = await client.get_entity(fwd.from_id)
                return dict(seller_key=f"u:{u.id}", seller_label=_user_label(u),
                            seller_username=u.username, seller_user_id=u.id)
            except Exception:
                return dict(seller_key=f"u:{fwd.from_id.user_id}", seller_label=fwd.from_name,
                            seller_user_id=fwd.from_id.user_id)
        if isinstance(fwd.from_id, PeerChannel):
            return dict(seller_key=f"chat:{fwd.from_id.channel_id}", seller_label=None)
    if fwd and fwd.from_name:
        return dict(seller_key=f"name:{fwd.from_name.lower()}", seller_label=fwd.from_name)

    if chat_kind(chat) == "channel" or msg.post:
        for name in _CONTACT.findall(msg.message or ""):
            if name.lower() not in _SKIP_USERNAMES and name.lower() != (chat.username or "").lower():
                return dict(seller_key=f"@{name.lower()}", seller_label=f"@{name}",
                            seller_username=name)
        return dict(seller_key=f"chat:{chat.id}", seller_label=utils.get_display_name(chat))

    sender = await msg.get_sender()
    if isinstance(sender, User):
        return dict(seller_key=f"u:{sender.id}", seller_label=_user_label(sender),
                    seller_username=sender.username, seller_user_id=sender.id)
    if sender is not None:  # пишут от имени канала
        return dict(seller_key=f"chat:{sender.id}", seller_label=utils.get_display_name(sender),
                    seller_username=getattr(sender, "username", None))
    return dict(seller_key=None, seller_label=None)


async def build_post(client: TelegramClient, msg, chat, is_edit: bool = False) -> Post:
    seller = await describe_seller(client, msg, chat)
    return Post(
        chat_id=msg.chat_id,
        msg_id=msg.id,
        date=msg.date.timestamp(),
        text=msg.message or "",
        chat_title=utils.get_display_name(chat),
        grouped_id=msg.grouped_id,
        link=message_link(chat, msg.id),
        is_edit=is_edit,
        reply_to=msg.reply_to_msg_id,
        **seller,
    )


async def album_messages(client: TelegramClient, msg) -> list:
    if not msg.grouped_id:
        return [msg]
    ids = list(range(max(1, msg.id - 10), msg.id + 11))
    around = await client.get_messages(msg.chat_id, ids=ids)
    group = [m for m in around if m and m.grouped_id == msg.grouped_id]
    return sorted(group, key=lambda m: m.id) or [msg]


async def download_photos(client: TelegramClient, msg) -> list[bytes]:
    photos = []
    for m in await album_messages(client, msg):
        if isinstance(m.media, MessageMediaPhoto) and len(photos) < MAX_PHOTOS:
            try:
                data = await client.download_media(m, file=bytes)
                if data:
                    photos.append(data)
            except Exception:
                continue
    return photos

