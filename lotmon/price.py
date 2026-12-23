"""Достаём цену из текста объявления: для правила «повтор, но цена снизилась» и пометок в карточке."""

from __future__ import annotations

import re
from dataclasses import dataclass

_CURRENCIES = [
    ("RUB", r"₽|руб\.?|рублей|р\.|р\b|rub"),
    ("USD", r"\$|usd|долл\w*|бакс\w*"),
    ("EUR", r"€|eur|евро"),
    ("GEL", r"₾|gel|лари"),
    ("KZT", r"₸|тенге|тг\b|kzt"),
    ("TRY", r"₺|tl\b|try\b|лир\w*"),
    ("AMD", r"֏|драм\w*|amd"),
    ("UZS", r"сум\b|uzs"),
    ("BYN", r"byn|бел\.?\s?руб\w*"),
    ("UAH", r"₴|грн|uah"),
]
_CUR_RE = "|".join(f"(?P<{code}>{rx})" for code, rx in _CURRENCIES)
# (?<!\d): в «RTX 3060 700 лари» число не может начаться с середины «3060» и стать «060 700»
_NUM = r"(?P<num>(?<!\d)\d{1,3}(?:[  .,]\d{3})+|(?<!\d)\d+(?:[.,]\d+)?)\s*(?P<mult>к|k|тыс\.?|т\.р\.?|тр\b|млн)?"

_AFTER = re.compile(_NUM + r"\s*(?:" + _CUR_RE + r")", re.IGNORECASE)
_BEFORE = re.compile(r"(?:" + _CUR_RE + r")\s*" + _NUM, re.IGNORECASE)
_LABEL = re.compile(r"(?:цена|стоимость|price|отдам\s+за|продам\s+за|за)\s*[:\-–—]?\s*" + _NUM, re.IGNORECASE)


@dataclass(frozen=True)
class Price:
    amount: float
    currency: str | None  # None = валюта не указана

    def __str__(self) -> str:
        amt = f"{self.amount:,.0f}".replace(",", " ")
        return f"{amt} {self.currency}" if self.currency else amt


def _to_number(num: str, mult: str | None) -> float | None:
    s = num.replace(" ", " ")
    if re.fullmatch(r"\d{1,3}(?:[ .,]\d{3})+", s):
        s = re.sub(r"[ .,]", "", s)
    else:
        s = s.replace(",", ".")
    try:
        value = float(s)
    except ValueError:
        return None
    m = (mult or "").lower().rstrip(".")
    if m in ("к", "k", "тыс", "т.р", "тр"):
        value *= 1000
    elif m == "млн":
        value *= 1_000_000
    return value


def _currency(m: re.Match) -> str | None:
    for code, _ in _CURRENCIES:
        if m.groupdict().get(code):
            return code
    return None


def parse_price(text: str) -> Price | None:
    """Первая цена с валютой; иначе число после слова «цена/за». Номера моделей (3060) без
    валюты и подписи не считаются ценой."""
    if not text:
        return None
    t = text.replace("ё", "е")
    candidates = []
    for rx in (_AFTER, _BEFORE):
        for m in rx.finditer(t):
            value = _to_number(m.group("num"), m.group("mult"))
            if value and value > 0:
                candidates.append((m.start(), Price(value, _currency(m))))
    if candidates:
        return min(candidates, key=lambda c: c[0])[1]
    m = _LABEL.search(t)
    if m:
        value = _to_number(m.group("num"), m.group("mult"))
        if value and value > 0:
            return Price(value, None)
    return None


def without_prices(text: str) -> str:
    """Текст без цен: остаются номера моделей, объём памяти и прочие числа самого товара."""
    t = (text or "").replace("ё", "е")
    for rx in (_AFTER, _BEFORE, _LABEL):
        t = rx.sub(" ", t)
    return t


def changed(new: Price | None, old: Price | None) -> bool:
    """Цена стала другой: обе известны и в одной валюте."""
    return bool(new and old and new.currency == old.currency and new.amount != old.amount)


def is_lower(new: Price | None, old: Price | None) -> bool:
    """Цена снизилась: обе известны, валюта совпадает (или не указана в обоих)."""
    if not new or not old or new.currency != old.currency:
        return False
    return new.amount < old.amount
