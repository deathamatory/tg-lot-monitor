"""Одноразовый вход в Telegram: получаем строку сессии TG_SESSION и ключ DB_KEY.

Запуск (например, в GitHub Codespaces): python -m lotmon login
Строка сессии даёт полный доступ к аккаунту: храни её только в секретах GitHub."""

from __future__ import annotations

import asyncio
import getpass
from typing import Callable

from telethon import TelegramClient, errors
from telethon.sessions import StringSession

from .crypto import new_key

MAX_TRIES = 3


class LoginError(Exception):
    pass


async def sign_in_flow(client, phone: str, ask: Callable[[str], str],
                       ask_secret: Callable[[str], str]) -> None:
    """Код из Telegram, затем облачный пароль, если он включён. Пустой пароль не отправляем:
    Telethon в этом случае заново запрашивает код, а Telegram может его больше не дать."""
    try:
        sent = await client.send_code_request(phone)
    except errors.SendCodeUnavailableError as e:
        raise LoginError("Telegram сейчас не даёт отправить новый код для этого номера. "
                         "Подожди несколько часов и запусти вход снова.") from e
    except errors.FloodWaitError as e:
        raise LoginError(f"Слишком много попыток. Подожди {e.seconds // 60 + 1} мин. и запусти снова.") from e

    for _ in range(MAX_TRIES):
        code = ask("Код из Telegram: ").strip().replace(" ", "")
        if not code:
            print("Код пустой, введи ещё раз.")
            continue
        try:
            await client.sign_in(phone, code=code, phone_code_hash=sent.phone_code_hash)
            return
        except errors.SessionPasswordNeededError:
            break
        except errors.PhoneCodeInvalidError:
            print("Неверный код, попробуй ещё раз.")
        except errors.PhoneCodeExpiredError as e:
            raise LoginError("Код устарел. Запусти вход снова и введи новый код сразу.") from e
    else:
        raise LoginError("Код не подошёл несколько раз. Запусти вход снова.")

    print("\nНа аккаунте включён облачный пароль (двухэтапная аутентификация).")
    print("Введи его. Символы при вводе не отображаются, это нормально.")
    for _ in range(MAX_TRIES):
        password = ask_secret("Облачный пароль: ")
        if not password:
            print("Пароль не может быть пустым.")
            continue
        try:
            await client.sign_in(password=password)
            return
        except errors.PasswordHashInvalidError:
            print("Неверный пароль, попробуй ещё раз.")
    raise LoginError("Пароль не подошёл несколько раз. Запусти вход снова.")


async def _login() -> None:
    print("Ключи берутся на https://my.telegram.org → API development tools\n")
    api_id = int(input("api_id: ").strip())
    api_hash = input("api_hash: ").strip()
    phone = input("Телефон в формате +79991234567: ").strip()
    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()
    try:
        await sign_in_flow(client, phone, input, getpass.getpass)
        session = client.session.save()
        db_key = new_key()
        me = await client.get_me()
        text = (
            "Секреты для GitHub (Settings → Secrets and variables → Actions → New repository secret).\n"
            "Никому не пересылай. После того как вставишь, удали это сообщение.\n\n"
            f"TG_API_ID\n{api_id}\n\nTG_API_HASH\n{api_hash}\n\nTG_SESSION\n{session}\n\nDB_KEY\n{db_key}"
        )
        answer = input("\nОтправить секреты тебе в «Избранное», чтобы удобно скопировать? [Y/n]: ")
        if answer.strip().lower() in ("", "y", "yes", "д", "да"):
            await client.send_message("me", text)
            print(f"Готово, {me.first_name}: смотри «Избранное» в Telegram.")
        else:
            print("\n" + text)
    except LoginError as e:
        print(f"\nВход не удался: {e}")
        raise SystemExit(1)
    finally:
        await client.disconnect()


def main() -> None:
    asyncio.run(_login())
