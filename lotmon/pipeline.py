"""Решение по одному сообщению: подходит ли, новое ли, слать ли. Без Telegram, чтобы тестировать."""

from __future__ import annotations

import time
from dataclasses import dataclass

from .dedup import Verdict, judge, tokens
from .matcher import match_searches
from .price import Price, parse_price
from .storage import Store

EXCERPT_LEN = 300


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


@dataclass
class Decision:
    find_id: int
    search_names: list[str]
    verdict: Verdict
    price: Price | None


def process(store: Store, post: Post, now: float | None = None,
            max_age_seconds: float | None = None,
            only_search_ids: set[int] | None = None) -> Decision | None:
    now = now or time.time()
    if store.setting("paused") or not post.text or store.is_chat_hidden(post.chat_id):
        return None
    if max_age_seconds is not None and post.date < now - max_age_seconds:
        return None  # старое объявление
    rules = [s.rule() for s in store.searches(only_enabled=True)
             if only_search_ids is None or s.id in only_search_ids]
    matched = match_searches(rules, post.text)
    if not matched:
        return None
    if not post.is_edit and store.already_seen(post.chat_id, post.msg_id, post.grouped_id):
        return None
    if store.is_hidden(post.seller_key):
        return None

    toks = tokens(post.text)
    price = parse_price(post.text)
    days = store.setting("dedup_days")
    verdict = judge(post.seller_key, toks, price, store.past_finds(now - days * 86400))
    if post.is_edit and verdict.kind == "new" and store.already_seen(post.chat_id, post.msg_id, None):
        return None  # правка уже присланного объявления без снижения цены

    if post.is_edit and verdict.kind == "repeat":
        return None

    names = [r.name for r in matched]
    # отпечаток запоминаем всегда (и для повтора — чтобы узнать его в следующий раз),
    # в историю попадает только присланное
    store.add_fingerprint(chat_id=post.chat_id, msg_id=post.msg_id, grouped_id=post.grouped_id,
                          seller_key=post.seller_key, price=price, tokens=toks,
                          commit=verdict.kind == "repeat")
    if verdict.kind == "repeat":
        return None
    find_id = store.add_history(
        search_id=matched[0].id, search_name=", ".join(names), chat_id=post.chat_id,
        msg_id=post.msg_id, grouped_id=post.grouped_id, chat_title=post.chat_title,
        seller_key=post.seller_key, seller_label=post.seller_label, link=post.link,
        price=price, excerpt=post.text[:EXCERPT_LEN], kind=verdict.kind)
    return Decision(find_id, names, verdict, price)
