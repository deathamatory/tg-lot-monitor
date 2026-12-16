"""Бот присылает копию объявления: фото, текст, откуда и от кого, кнопки."""

from __future__ import annotations

import asyncio
import logging
from html import escape

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto

from .pipeline import Decision, Post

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
                chat_hidden: bool = False) -> list[list[InlineKeyboardButton]]:
    """Кнопки действий под уведомлением. После скрытия кнопка меняется на «Вернуть»."""
    second = []
    if has_seller:
        second.append(InlineKeyboardButton(text="↩️ Вернуть продавца", callback_data=f"hx:{find_id}")
                      if seller_hidden else
                      InlineKeyboardButton(text="🙈 Скрыть продавца", callback_data=f"hs:{find_id}"))
    second.append(InlineKeyboardButton(text="↩️ Вернуть канал", callback_data=f"hcx:{find_id}")
                  if chat_hidden else
                  InlineKeyboardButton(text="🔇 Скрыть канал", callback_data=f"hc:{find_id}"))
    return [[InlineKeyboardButton(text="🗑 Убрать это объявление", callback_data=f"ni:{find_id}")],
            second]


def keyboard(find_id: int, post: Post, with_contact: bool = True) -> InlineKeyboardMarkup:
    rows = action_rows(find_id, has_seller=bool(post.seller_key))
    links = []
    url = contact_url(post)
    if with_contact and url:
        links.append(InlineKeyboardButton(text="✉️ Написать продавцу", url=url))
    if post.link:
        links.append(InlineKeyboardButton(text="🔗 Оригинал", url=post.link))
    if links:
        rows.append(links)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def header(decision: Decision, post: Post) -> str:
    lines = [f"🔎 <b>{escape(', '.join(decision.search_names))}</b>"]
    if decision.verdict.kind == "price_drop":
        lines.append(f"📉 Цена снизилась: {escape(str(decision.verdict.old_price))} → "
                     f"<b>{escape(str(decision.price))}</b>")
    elif decision.price:
        lines.append(f"💰 {escape(str(decision.price))}")
    if post.chat_title:
        chat = escape(post.chat_title)
        lines.append(f"💬 <a href=\"{escape(post.link)}\">{chat}</a>" if post.link else f"💬 {chat}")
    if post.seller_label:
        lines.append(f"👤 {escape(post.seller_label)}")
    return "\n".join(lines)


def compose(decision: Decision, post: Post, limit: int) -> str:
    head = header(decision, post)
    text = post.text or ""
    room = limit - len(head) - 2
    while True:
        body = text if len(text) <= room else text[: max(0, room - 1)] + "…"
        out = f"{head}\n\n{escape(body)}" if body.strip() else head
        if len(out) <= limit or room <= 0:
            return out
        room -= len(out) - limit + 10


async def _call(coro_factory):
    for _ in range(5):
        try:
            return await coro_factory()
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
    return await coro_factory()


class Notifier:
    def __init__(self, bot: Bot, owner_id: int):
        self.bot = bot
        self.owner_id = owner_id

    async def send(self, decision: Decision, post: Post, photos: list[bytes]) -> None:
        try:
            await self._send(decision, post, photos, with_contact=True)
        except TelegramBadRequest as e:
            # tg://user?id= не открывается, если у человека скрыт профиль: шлём без кнопки
            log.warning("retry without contact button: %s", type(e).__name__)
            await self._send(decision, post, photos, with_contact=False)

    async def _send(self, decision, post, photos, with_contact):
        kb = keyboard(decision.find_id, post, with_contact)
        chat = self.owner_id
        caption = compose(decision, post, CAPTION_LIMIT)
        if len(photos) == 1 and len(caption) <= CAPTION_LIMIT:
            await _call(lambda: self.bot.send_photo(
                chat, BufferedInputFile(photos[0], "photo.jpg"), caption=caption,
                parse_mode="HTML", reply_markup=kb))
            return
        if len(photos) == 1:
            await _call(lambda: self.bot.send_photo(chat, BufferedInputFile(photos[0], "photo.jpg")))
        elif photos:
            media = [InputMediaPhoto(media=BufferedInputFile(p, f"{i}.jpg")) for i, p in enumerate(photos)]
            await _call(lambda: self.bot.send_media_group(chat, media))
        await _call(lambda: self.bot.send_message(
            chat, compose(decision, post, TEXT_LIMIT), parse_mode="HTML",
            reply_markup=kb, disable_web_page_preview=True))
