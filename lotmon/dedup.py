"""Повторы: то же объявление от того же продавца или тот же текст в другом чате."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .price import Price, is_lower, without_prices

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


def _models(text: str) -> set[str]:
    """Числа, по которым различают товары: 3060, 12gb, s23. Короткие (даты, количество) не в счёт."""
    return {t for t in _TOKEN.findall(_URL.sub(" ", without_prices(text).lower()))
            if any(c.isdigit() for c in t) and (len(t) >= 3 or not t.isdigit())}


def same_lot(a: str, b: str) -> bool:
    """У продавца бывает много объявлений по одному шаблону. Если в каждом есть номер, которого
    нет в другом (RTX 3060 и RTX 3070), это разные товары, и цены их сравнивать нельзя."""
    x, y = _models(a), _models(b)
    return not (x - y and y - x)


_SOLD = re.compile(r"(?<!не )(?<!not )\b(?:продан[оаы]?|sold|გაყიდულია|გაიყიდა)\b", re.IGNORECASE)
_SOLD_REPLY = re.compile(r"(?<!не )\bпродал[аи]?\b", re.IGNORECASE)


def says_sold(text: str, reply: bool = False) -> bool:
    """Продавец написал «продано». В ответе на своё объявление считается и «продал»."""
    return bool(_SOLD.search(text or "") or (reply and _SOLD_REPLY.search(text or "")))


SAME_SELLER_SIMILARITY = 0.6   # тот же продавец, текст похож -> повтор
ANY_SELLER_SIMILARITY = 0.9    # почти тот же текст где угодно (репост) -> повтор


@dataclass
class PastFind:
    seller_key: str | None
    tokens: frozenset[str]
    price: Price | None
    find_id: int | None = None     # находка (карточка), к которой относится
    created: float | None = None


@dataclass
class Verdict:
    kind: str                      # "new" | "repeat" | "price_drop"
    old_price: Price | None = None
    find_ids: tuple[int, ...] = () # находки того же объявления, сначала свежие
    seen: int = 0                  # сколько прошлых сообщений совпало
    since: float | None = None     # когда было первое из них


def judge(seller_key: str | None, toks: frozenset[str], price: Price | None,
          past: list[PastFind]) -> Verdict:
    """Сравниваем с прошлыми находками (уже отфильтрованными по сроку)."""
    best: PastFind | None = None
    same: list[PastFind] = []
    for p in past:
        sim = similarity(toks, p.tokens)
        same_seller = seller_key is not None and p.seller_key == seller_key
        if (same_seller and sim >= SAME_SELLER_SIMILARITY) or sim >= ANY_SELLER_SIMILARITY:
            same.append(p)
            # из повторов берём самую низкую прошлую цену
            if best is None or (p.price and (not best.price or p.price.amount < best.price.amount)):
                best = p
    if best is None:
        return Verdict("new")
    return Verdict(
        "price_drop" if is_lower(price, best.price) else "repeat", best.price,
        find_ids=tuple(sorted({p.find_id for p in same if p.find_id}, reverse=True)),
        seen=len(same),
        since=min((p.created for p in same if p.created), default=None))
