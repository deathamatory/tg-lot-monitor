"""Решение по одному сообщению: подходит ли, новое ли, слать ли. Без Telegram, чтобы тестировать."""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from functools import lru_cache

from .dedup import (SAME_SELLER_SIMILARITY, PastFind, Verdict, judge, same_lot, says_sold, similarity,
                    tokens)
from .matcher import match_searches
from .post import Post
from .price import Price, changed, is_lower, parse_price
from .storage import Card, Store

EXCERPT_LEN = 300

_lot_tokens = lru_cache(maxsize=512)(tokens)   # тексты отслеживаемых лотов сравниваем с каждым сообщением


@dataclass
class Decision:
    find_id: int
    search_names: list[str]
    verdict: Verdict
    price: Price | None


def about_followed(store: Store, chat_id: int, msg_id: int, text: str, reply_to: int | None) -> bool:
    """Дешёвая проверка: может ли сообщение касаться лота, за которым следят. Поиски тут ни при чём:
    «Продано» под них не подходит, а сам поиск могли уже выключить."""
    follows = store.follows()
    if not follows:
        return False
    if store.followed_by_post(chat_id, msg_id) or store.followed_by_post(chat_id, reply_to):
        return True
    toks = tokens(text)
    return any(similarity(toks, _lot_tokens(c.post.text)) >= SAME_SELLER_SIMILARITY for c in follows)


def process(store: Store, post: Post, now: float | None = None,
            max_age_seconds: float | None = None,
            only_search_ids: set[int] | None = None) -> Decision | None:
    now = now or time.time()
    if store.setting("paused") or not post.text or store.is_chat_hidden(post.chat_id):
        return None
    if max_age_seconds is not None and post.date < now - max_age_seconds:
        return None  # старое объявление
    if store.is_hidden(post.seller_key):
        return None
    rules = [s.rule() for s in store.searches(only_enabled=True)
             if only_search_ids is None or s.id in only_search_ids]
    matched = match_searches(rules, post.text)
    if not matched and not about_followed(store, post.chat_id, post.msg_id, post.text, post.reply_to):
        return None
    seen = store.already_seen(post.chat_id, post.msg_id, None if post.is_edit else post.grouped_id)
    if seen and not post.is_edit:
        return None

    # всё одной транзакцией: либо объявление стоит в очереди на отправку, либо мы его ещё не видели
    try:
        decision = _decide(store, post, matched, seen, now)
        store.db.commit()
        return decision
    except Exception:
        store.db.rollback()
        raise


def _decide(store: Store, post: Post, matched, seen: bool, now: float) -> Decision | None:
    """seen — правка сообщения, которое мы уже учли."""
    asked = store.followed_by_post(post.chat_id, post.reply_to)
    if asked and not seen and asked.post.seller_key == post.seller_key and says_sold(post.text, reply=True):
        # продавец ответил «продано» на своё же объявление
        return None if asked.sold else _notify(store, post, matched, "sold", None, None, asked, seen, now)

    toks = tokens(post.text)
    price = parse_price(post.text)
    past = store.past_finds(now - store.setting("dedup_days") * 86400)
    # лоты, за которыми следят, узнаём и после срока повторов
    past += [PastFind(c.post.seller_key, _lot_tokens(c.post.text), c.last_price, c.find_id, c.first_seen)
             for c in store.follows()]
    verdict = judge(post.seller_key, toks, price, past)
    lot = _lot(store, verdict, post) if verdict.kind != "new" else None
    followed = store.followed_by_post(post.chat_id, post.msg_id) if seen else None
    if not followed and lot:
        card = store.card(lot)
        followed = card if card and card.followed else None

    if followed:
        lot = followed.find_id
        if (says_sold(post.text) and not followed.sold
                and (followed.kind == "sold" or not says_sold(followed.post.text))):
            return _notify(store, post, matched, "sold", price, None, followed, seen, now, verdict)
        if seen and price == store.post_price(post.chat_id, post.msg_id):
            return None  # реакция или правка текста: сама цена в этом посте не менялась
        if changed(price, followed.last_price):
            kind = "price_drop" if is_lower(price, followed.last_price) else "price_rise"
            return _notify(store, post, matched, kind, price, followed.last_price, followed, seen, now,
                           verdict)
        if followed.sold and not seen and not says_sold(post.text):
            store.set_sold(lot, False, commit=False)  # выложил заново: снова продаётся
    else:
        if not matched:
            return None
        if seen and (verdict.kind == "new" or price == store.post_price(post.chat_id, post.msg_id)):
            return None  # правка, в которой цена не изменилась
        other_item = lot is None and any(store.card(i) for i in verdict.find_ids)
        if verdict.kind == "new" or (verdict.kind == "price_drop" and other_item):
            # второе: текст по тому же шаблону, но товар другой, снижением цены это не назвать
            return _notify(store, post, matched, "new", price, None, None, seen, now)
        if verdict.kind == "price_drop":
            return _notify(store, post, matched, "price_drop", price, verdict.old_price,
                           store.card(lot) if lot else None, seen, now, verdict, lot)

    # повтор: новое уведомление не шлём, обновляем старую карточку
    if not seen or price:
        store.add_fingerprint(chat_id=post.chat_id, msg_id=post.msg_id, grouped_id=post.grouped_id,
                              seller_key=post.seller_key, price=price, tokens=toks, find_id=lot,
                              commit=False)
    if lot:
        store.note_repost(lot, post, price, counted=not seen, now=now, commit=False)
    return None


def _lot(store: Store, verdict: Verdict, post: Post) -> int | None:
    """Самая свежая находка с тем же товаром (или присланная старой версией, без карточки)."""
    for find_id in verdict.find_ids:
        card = store.card(find_id)
        if card and same_lot(card.post.text, post.text) or not card and store.find(find_id):
            return find_id
    return None


def _notify(store: Store, post: Post, matched, kind: str, price: Price | None, old_price: Price | None,
            card: Card | None, seen: bool, now: float, verdict: Verdict | None = None,
            lot: int | None = None) -> Decision:
    """Поставить уведомление в очередь. «Отправлено» оно станет только после ответа Telegram.
    card, lot — прошлая карточка этого же лота, её счётчик и «Слежу» переходят к новой."""
    lot = card.find_id if card else lot
    toks = tokens(post.text)
    names = [r.name for r in matched] or ([card.search_name] if card else [])
    if kind == "sold":
        price = price or card.last_price
        if similarity(toks, tokens(card.post.text)) < SAME_SELLER_SIMILARITY:
            # написал просто «Продано»: показываем само объявление, иначе непонятно, о чём речь
            post = replace(post, text=card.post.text)
            toks = tokens(post.text)
    dates = [post.date] + [t for t in (verdict and verdict.since, card and card.first_seen) if t]
    posts = max(verdict.seen if verdict and not card else 0, card.posts if card else 0)
    counted = not seen and not (kind == "sold" and post.reply_to)
    find_id = store.add_history(
        search_id=matched[0].id if matched else None, search_name=", ".join(names), chat_id=post.chat_id,
        msg_id=post.msg_id, grouped_id=post.grouped_id, chat_title=post.chat_title,
        seller_key=post.seller_key, seller_label=post.seller_label, link=post.link,
        price=price, excerpt=post.text[:EXCERPT_LEN], kind=kind, status="pending", commit=False)
    store.add_fingerprint(chat_id=post.chat_id, msg_id=post.msg_id, grouped_id=post.grouped_id,
                          seller_key=post.seller_key, price=price, tokens=toks, find_id=find_id,
                          commit=False)
    store.add_card(find_id, post, old_price=old_price, posts=max(1, posts + int(counted)),
                   first_seen=min(dates), commit=False)
    if lot:
        store.move_lot(lot, find_id, commit=False)
    if kind == "sold":
        store.set_sold(find_id, True, commit=False)
    return Decision(find_id, names, Verdict(kind, old_price), price)
