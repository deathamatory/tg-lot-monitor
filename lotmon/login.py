"""Одноразовый вход в Telegram: получаем строку сессии TG_SESSION и ключ DB_KEY.

Запуск (например, в GitHub Codespaces): python -m lotmon login
Строка сессии даёт полный доступ к аккаунту: храни её только в секретах GitHub."""

from __future__ import annotations

import asyncio
import getpass

from telethon import TelegramClient
from telethon.sessions import StringSession

from .crypto import new_key


async def _login() -> None:
    print("Ключи берутся на https://my.telegram.org → API development tools\n")
    api_id = int(input("api_id: ").strip())
    api_hash = input("api_hash: ").strip()
    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.start(
        phone=lambda: input("Телефон в формате +79991234567: ").strip(),
        code_callback=lambda: input("Код из Telegram: ").strip(),
        password=lambda: getpass.getpass("Облачный пароль (2FA), если есть: "),
    )
    session = client.session.save()
    db_key = new_key()
    me = await client.get_me()
    text = (
        "Секреты для GitHub (Settings → Secrets and variables → Actions → New repository secret).\n"
        "Никому не пересылай. После того как вставишь, удали это сообщение.\n\n"
        f"TG_API_ID\n{api_id}\n\nTG_API_HASH\n{api_hash}\n\nTG_SESSION\n{session}\n\nDB_KEY\n{db_key}"
    )
    answer = input("\nОтправить секреты тебе в «Избранное», чтобы удобно скопировать с телефона? [Y/n]: ")
    if answer.strip().lower() in ("", "y", "yes", "д", "да"):
        await client.send_message("me", text)
        print(f"Готово, {me.first_name}: смотри «Избранное» в Telegram.")
    else:
        print("\n" + text)
    await client.disconnect()


def main() -> None:
    asyncio.run(_login())
