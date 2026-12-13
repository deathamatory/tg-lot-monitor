"""Повторы: то же объявление от того же продавца или тот же текст в другом чате."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .price import Price, is_lower

_TOKEN = re.compile(r"[^\W_]{2,}")
_URL = re.compile(r"https?://\S+|t\.me/\S+|@\w+")


MAX_TOKENS = 150  # для сравнения хватает начала объявления; так отпечаток не растёт


def tokens(text: str) -> frozenset[str]:
    """Первые MAX_TOKENS разных слов объявления."""
    t = _URL.sub(" ", (text or "").lower().replace("ё", "е"))
    unique = dict.fromkeys(_TOKEN.findall(t))
    return frozenset(list(unique)[:MAX_TOKENS])


def similarity(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


SAME_SELLER_SIMILARITY = 0.6   # тот же продавец, текст похож -> повтор
ANY_SELLER_SIMILARITY = 0.9    # почти тот же текст где угодно (репост) -> повтор


@dataclass
class PastFind:
    seller_key: str | None
    tokens: frozenset[str]
    price: Price | None


@dataclass
class Verdict:
    kind: str                      # "new" | "repeat" | "price_drop"
    old_price: Price | None = None


def judge(seller_key: str | None, toks: frozenset[str], price: Price | None,
          past: list[PastFind]) -> Verdict:
    """Сравниваем с прошлыми находками (уже отфильтрованными по сроку)."""
    best: PastFind | None = None
    for p in past:
        sim = similarity(toks, p.tokens)
        same_seller = seller_key is not None and p.seller_key == seller_key
        if (same_seller and sim >= SAME_SELLER_SIMILARITY) or sim >= ANY_SELLER_SIMILARITY:
            # из повторов берём самую низкую прошлую цену
            if best is None or (p.price and (not best.price or p.price.amount < best.price.amount)):
                best = p
    if best is None:
        return Verdict("new")
    if is_lower(price, best.price):
        return Verdict("price_drop", best.price)
    return Verdict("repeat", best.price)
