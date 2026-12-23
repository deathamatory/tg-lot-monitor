"""Бот присылает копию объявления: фото, текст, откуда и от кого, кнопки."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from html import escape
from typing import Callable

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto

from .post import Post
from .price import changed, is_lower
from .storage import Card

log = logging.getLogger(__name__)

CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096


def contact_url(post: Post) -> str | None:
    if post.seller_username:
        return f"https://t.me/{post.seller_username}"
    if post.seller_user_id:
        return f"tg://user?id={post.seller_user_id}"
    return None


def action_rows(find_id: int, has_seller: bool, seller_hidden: bool = False,
                chat_hidden: bool = False, followed: bool | None = None) -> list[list[InlineKeyboardButton]]:
    """Кнопки действий под уведомлением. После скрытия кнопка меняется на «Вернуть».
    followed=None — следить за этим объявлением нельзя, кнопки нет."""
    second = []
    if has_seller:
        second.append(InlineKeyboardButton(text="↩️ Вернуть продавца", callback_data=f"hx:{find_id}")
                      if seller_hidden else
                      InlineKeyboardButton(text="🙈 Скрыть продавца", callback_data=f"hs:{find_id}"))
    second.append(InlineKeyboardButton(text="↩️ Вернуть канал", callback_data=f"hcx:{find_id}")
                  if chat_hidden else
                  InlineKeyboardButton(text="🔇 Скрыть канал", callback_data=f"hc:{find_id}"))
    first = []
    if followed is not None:
        first.append([InlineKeyboardButton(text="✅ Слежу (отменить)", callback_data=f"fx:{find_id}")
                      if followed else
                      InlineKeyboardButton(text="⭐ Следить", callback_data=f"fo:{find_id}")])
    return [*first, [InlineKeyboardButton(text="🗑 Убрать это объявление", callback_data=f"ni:{find_id}")],
            second]


def keyboard(find_id: int, post: Post, with_contact: bool = True, **state) -> InlineKeyboardMarkup:
    """state — seller_hidden, chat_hidden, followed: как в action_rows."""
    rows = action_rows(find_id, has_seller=bool(post.seller_key), **state)
    links = []
    url = contact_url(post)
    if with_contact and url:
        links.append(InlineKeyboardButton(text="✉️ Написать продавцу", url=url))
    if post.link:
        links.append(InlineKeyboardButton(text="🔗 Оригинал", url=post.link))
    if links:
        rows.append(links)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def times(n: int) -> str:
    few = n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14)
    return f"{n} {'раза' if few else 'раз'}"


def day(ts: float) -> str:
    """Дата по часовому поясу программы (переменная TZ, по умолчанию UTC)."""
    return time.strftime("%d.%m", time.localtime(ts))


def price_line(card: Card) -> str | None:
    """Цена, а если она менялась — было и стало. Сравниваем с ценой, с которой карточка пришла,
    пока в перепостах не появится другая."""
    old, now = card.old_price, card.last_price or card.price
    if changed(now, card.price):
        old = card.price
    if not changed(now, old):
        return f"💰 {escape(str(now))}" if now else None
    mark = "🟢 Цена снизилась" if is_lower(now, old) else "🔴 Цена выросла"
    return f"{mark}: было {escape(str(old))}, стало <b>{escape(str(now))}</b>"


def repost_line(card: Card) -> str | None:
    if card.posts < 2:
        return None
    text = f"Выложено {times(card.posts)}"
    if card.last_link:
        text = f"<a href=\"{escape(card.last_link)}\">{text}</a>"
    same = card.kind == "new" and card.price and card.last_price == card.price
    return f"🔁 {text} с {day(card.first_seen)}" + (", цена та же" if same else "")


def header(card: Card) -> str:
    post = card.post
    lines = [f"🔎 <b>{escape(card.search_name)}</b>"]
    if card.kind == "sold":
        lines.append("↩️ Было «продано», но выложено снова" if card.followed and not card.sold else
                     "✅ <b>Продавец пишет, что продано</b>")
    lines += [x for x in (price_line(card), repost_line(card)) if x]
    if card.deleted:
        lines.append("🗑 Пост удалён. Это ещё не значит, что продано")
    if post.chat_title:
        chat = escape(post.chat_title)
        lines.append(f"💬 <a href=\"{escape(post.link)}\">{chat}</a>" if post.link else f"💬 {chat}")
    if post.seller_label:
        lines.append(f"👤 {escape(post.seller_label)}")
    return "\n".join(lines)


def compose(card: Card, limit: int) -> str:
    head = header(card)
    text = card.post.text or ""
    room = limit - len(head) - 2
    while True:
        body = text if len(text) <= room else text[: max(0, room - 1)] + "…"
        out = f"{head}\n\n{escape(body)}" if body.strip() else head
        if len(out) <= limit or room <= 0:
            return out
        room -= len(out) - limit + 10


@dataclass
class Sent:
    message_id: int
    is_caption: bool
    with_contact: bool


class Notifier:
    """Одна попытка отправить или поправить. Повторы после ошибок — забота Monitor: очередь лежит в базе."""

    def __init__(self, bot: Bot, owner_id: int):
        self.bot = bot
        self.owner_id = owner_id

    async def alert(self, text: str) -> None:
        await self.bot.send_message(self.owner_id, text, parse_mode="HTML", disable_web_page_preview=True)

    async def send(self, card: Card, photos: list[bytes], photos_done: Callable[[], None],
                   **state) -> Sent:
        """photos_done вызывается, когда альбом ушёл отдельно: при повторе его слать уже не надо."""
        # tg://user?id= не открывается, если у человека скрыт профиль: шлём без кнопки.
        # Если Telegram не принял картинки, объявление важнее: шлём без них
        attempts = [(True, photos), (False, photos)] + ([(False, [])] if photos else [])
        for contact, pics in attempts[:-1]:
            try:
                return await self._send(card, pics, contact, photos_done, state)
            except TelegramBadRequest as e:
                log.warning("message rejected, simplifying: %s", type(e).__name__)
        contact, pics = attempts[-1]
        return await self._send(card, pics, contact, photos_done, state)

    async def _send(self, card, photos, with_contact, photos_done, state) -> Sent:
        kb = keyboard(card.find_id, card.post, with_contact, followed=card.followed, **state)
        chat = self.owner_id
        if card.photos_sent:
            photos = []
        caption = compose(card, CAPTION_LIMIT)
        if len(photos) == 1 and len(caption) <= CAPTION_LIMIT:
            m = await self.bot.send_photo(chat, BufferedInputFile(photos[0], "photo.jpg"), caption=caption,
                                          parse_mode="HTML", reply_markup=kb)
            return Sent(m.message_id, True, with_contact)
        if photos:
            if len(photos) == 1:
                await self.bot.send_photo(chat, BufferedInputFile(photos[0], "photo.jpg"))
            else:
                media = [InputMediaPhoto(media=BufferedInputFile(p, f"{i}.jpg"))
                         for i, p in enumerate(photos)]
                await self.bot.send_media_group(chat, media)
            card.photos_sent = True
            photos_done()
        m = await self.bot.send_message(chat, compose(card, TEXT_LIMIT), parse_mode="HTML",
                                        reply_markup=kb, disable_web_page_preview=True)
        return Sent(m.message_id, False, with_contact)

    async def edit(self, card: Card, **state) -> Sent | None:
        """Обновить текст карточки без звука, кнопки остаются. None — сообщения больше нет."""
        for contact in ((True, False) if card.with_contact else (False,)):
            kb = keyboard(card.find_id, card.post, contact, followed=card.followed, **state)
            where = dict(chat_id=self.owner_id, message_id=card.message_id)
            try:
                if card.is_caption:
                    await self.bot.edit_message_caption(**where, caption=compose(card, CAPTION_LIMIT),
                                                        parse_mode="HTML", reply_markup=kb)
                else:
                    await self.bot.edit_message_text(compose(card, TEXT_LIMIT), **where, parse_mode="HTML",
                                                     reply_markup=kb, disable_web_page_preview=True)
                return Sent(card.message_id, card.is_caption, contact)
            except TelegramBadRequest as e:
                reason = e.message.lower()
                if "not modified" in reason:
                    return Sent(card.message_id, card.is_caption, contact)
                if "not found" in reason or "can't be edited" in reason or "message_id_invalid" in reason:
                    return None
                log.warning("edit rejected: %s", type(e).__name__)
        return Sent(card.message_id, card.is_caption, card.with_contact)  # править не дают, но оно на месте
