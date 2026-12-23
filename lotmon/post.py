"""Объявление из чата в том виде, в каком его видит бот."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Post:
    chat_id: int
    msg_id: int
    date: float
    text: str
    chat_title: str | None = None
    grouped_id: int | None = None
    link: str | None = None
    seller_key: str | None = None       # кого считаем продавцом: "u:<id>", "@name", "chat:<id>"
    seller_label: str | None = None
    seller_username: str | None = None
    seller_user_id: int | None = None
    is_edit: bool = False
    reply_to: int | None = None         # на какое сообщение этого же чата отвечает
