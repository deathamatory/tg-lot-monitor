"""Реестр настроек. Каждая настройка описана здесь один раз: ключ, где действует,
значение по умолчанию и допустимые значения. Меню бота строится по этому списку,
хранилище проверяет значения по нему же.

Новая настройка = одна запись здесь + место в коде, где она применяется."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

GLOBAL = "global"
SEARCH = "search"


@dataclass(frozen=True)
class Setting:
    key: str
    scope: str                       # GLOBAL | SEARCH
    title: str
    default: Any
    choices: tuple[tuple[Any, str], ...] = ()   # пусто = вкл/выкл
    in_menu: bool = True             # False — переключается в другом месте (например, пауза)
    hint: str = ""

    @property
    def is_bool(self) -> bool:
        return not self.choices

    def label(self, value: Any) -> str:
        if self.is_bool:
            return "да" if value else "нет"
        return dict(self.choices).get(value, str(value))

    def validate(self, value: Any) -> Any:
        if self.is_bool:
            if not isinstance(value, bool):
                raise ValueError(f"{self.key}: ожидается да/нет")
            return value
        if value not in dict(self.choices):
            raise ValueError(f"{self.key}: недопустимое значение {value!r}")
        return value


REGISTRY: tuple[Setting, ...] = (
    # --- общие -------------------------------------------------------------
    Setting("paused", GLOBAL, "Пауза", False, in_menu=False),
    Setting("include_private", GLOBAL, "Искать в личных переписках", False),
    Setting("dedup_days", GLOBAL, "Помнить объявления для поиска повторов", 30,
            ((7, "7 дн"), (30, "30 дн"), (90, "90 дн"))),
    Setting("history_days", GLOBAL, "Хранить историю находок", 90,
            ((30, "30 дн"), (90, "90 дн"), (180, "180 дн"))),
    # --- для каждого поиска ---------------------------------------------------
    Setting("backfill_hours", SEARCH, "Проверять прошлые объявления при создании", 24,
            ((0, "нет"), (24, "сутки"), (72, "3 дня")),
            hint="Новый поиск один раз просматривает сообщения за этот срок."),
)

_BY_KEY = {s.key: s for s in REGISTRY}


def get(key: str) -> Setting:
    try:
        return _BY_KEY[key]
    except KeyError:
        raise KeyError(f"Неизвестная настройка {key!r}") from None


def of_scope(scope: str, menu_only: bool = False) -> list[Setting]:
    return [s for s in REGISTRY if s.scope == scope and (s.in_menu or not menu_only)]


def max_choice(key: str) -> Any:
    return max(v for v, _ in get(key).choices)
