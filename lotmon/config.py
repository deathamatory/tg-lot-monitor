"""Настройки из переменных окружения (в GitHub — секреты репозитория)."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _req(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Не задана переменная окружения {name}")
    return value


@dataclass
class Config:
    api_id: int
    api_hash: str
    session: str
    bot_token: str
    owner_id: int | None
    db_path: str
    run_seconds: int           # 0 = работать бесконечно (сервер)
    max_catchup_hours: float   # насколько назад догонять пропущенное
    backfill_hours: float      # новый поиск сразу проверяет объявления за это время
    verbose: bool              # печатать тексты в лог (на публичном GitHub — нельзя)

    @classmethod
    def from_env(cls) -> "Config":
        owner = os.environ.get("OWNER_ID", "").strip()
        return cls(
            api_id=int(_req("TG_API_ID")),
            api_hash=_req("TG_API_HASH"),
            session=_req("TG_SESSION"),
            bot_token=_req("BOT_TOKEN"),
            owner_id=int(owner) if owner else None,
            db_path=os.environ.get("DB_PATH", "data/lotmon.sqlite"),
            run_seconds=int(os.environ.get("RUN_SECONDS", "0")),
            max_catchup_hours=float(os.environ.get("MAX_CATCHUP_HOURS", "6")),
            backfill_hours=float(os.environ.get("BACKFILL_HOURS", "24")),
            verbose=os.environ.get("VERBOSE", "0") == "1",
        )
