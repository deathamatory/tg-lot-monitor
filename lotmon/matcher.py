"""Сопоставление текста объявления с поисками.

Синтаксис шаблона (без учёта регистра, ё = е):
    rtx 30*             маска: слова по порядку, пробелы необязательны, * = любые буквы/цифры
    квартира + ваке     все части должны встретиться, в любом порядке (каждая часть — маска)
    /pixel\\s?1[01]/    регулярное выражение между слешами

Поиск срабатывает, если подошёл хотя бы один шаблон и не подошло ни одно исключение.
Новые виды условий добавляются классом с методом ``matches(text)`` и веткой в ``parse_pattern``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Protocol


def normalize(text: str) -> str:
    return (text or "").lower().replace("ё", "е")


class Condition(Protocol):
    source: str

    def matches(self, text: str) -> bool:  # text уже нормализован
        ...


@dataclass(frozen=True)
class RegexCondition:
    source: str
    regex: re.Pattern

    def matches(self, text: str) -> bool:
        return self.regex.search(text) is not None


@dataclass(frozen=True)
class AllOf:
    source: str
    parts: tuple

    def matches(self, text: str) -> bool:
        return all(p.matches(text) for p in self.parts)


class PatternError(ValueError):
    pass


_WORD = r"[^\W_]"  # буква или цифра


def mask_to_regex(mask: str) -> str:
    """``rtx 30*`` -> регулярка: начало не внутри слова, пробелы/дефисы необязательны,
    ``*`` — любые буквы и цифры, ``?`` — один любой символ. Если маска кончается цифрой,
    следом не должна идти цифра (``pixel 10`` не совпадёт с ``pixel 100``)."""
    mask = normalize(mask).strip()
    if not mask or not mask.replace("*", "").replace("?", "").strip():
        raise PatternError("пустой шаблон")
    out: list[str] = []
    prev_space = False
    for ch in mask:
        if ch.isspace() or ch in "-_":
            if not prev_space:
                out.append(r"[\s\-_.,/]*")
            prev_space = True
            continue
        prev_space = False
        if ch == "*":
            out.append(_WORD + "*")
        elif ch == "?":
            out.append(".")
        else:
            out.append(re.escape(ch))
    body = "".join(out)
    start = rf"(?<!{_WORD})" if mask[0].isalnum() else ""
    end = r"(?!\d)" if mask[-1].isdigit() else ""
    return start + body + end




def parse_pattern(raw: str) -> Condition:
    src = (raw or "").strip()
    if not src:
        raise PatternError("пустой шаблон")
    if len(src) >= 2 and src.startswith("/") and src.endswith("/"):
        try:
            return RegexCondition(src, re.compile(src[1:-1], re.IGNORECASE))
        except re.error as e:
            raise PatternError(f"ошибка в регулярном выражении: {e}") from e
    parts = [p.strip() for p in src.split("+") if p.strip()]
    if len(parts) > 1:
        return AllOf(src, tuple(parse_pattern(p) for p in parts))
    return RegexCondition(src, re.compile(mask_to_regex(src)))


@dataclass
class SearchRule:
    id: int
    name: str
    include: list = field(default_factory=list)  # Condition
    exclude: list = field(default_factory=list)

    @classmethod
    def build(cls, id: int, name: str, include: list[str], exclude: list[str]) -> "SearchRule":
        inc, exc = [], []
        for p in include:
            try:
                inc.append(parse_pattern(p))
            except PatternError:
                continue  # битый шаблон не ломает весь поиск
        for p in exclude:
            try:
                exc.append(parse_pattern(p))
            except PatternError:
                continue
        return cls(id, name, inc, exc)

    def matches(self, text: str) -> bool:
        t = normalize(text)
        if not t or not any(c.matches(t) for c in self.include):
            return False
        return not any(c.matches(t) for c in self.exclude)


def match_searches(rules: list[SearchRule], text: str) -> list[SearchRule]:
    return [r for r in rules if r.matches(text)]
