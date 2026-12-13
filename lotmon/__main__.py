"""python -m lotmon run | login | check "шаблон" "текст" | encrypt SRC DST | decrypt SRC DST"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lotmon")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="запустить монитор")
    run.add_argument("--seconds", type=int, help="сколько работать (0 = всегда), иначе RUN_SECONDS")
    sub.add_parser("login", help="войти в Telegram и получить TG_SESSION")
    chk = sub.add_parser("check", help="проверить шаблон на тексте")
    chk.add_argument("pattern")
    chk.add_argument("text")
    for name in ("encrypt", "decrypt"):
        p = sub.add_parser(name, help=f"{name} файла БД ключом DB_KEY")
        p.add_argument("src")
        p.add_argument("dst")
    args = parser.parse_args(argv)

    if args.cmd == "run":
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        logging.getLogger("telethon").setLevel(logging.WARNING)
        logging.getLogger("aiogram").setLevel(logging.WARNING)
        from .app import run as run_app
        from .config import Config
        cfg = Config.from_env()
        if args.seconds is not None:
            cfg.run_seconds = args.seconds
        os.makedirs(os.path.dirname(cfg.db_path) or ".", exist_ok=True)
        asyncio.run(run_app(cfg))
    elif args.cmd == "login":
        from .login import main as login
        login()
    elif args.cmd == "check":
        from .matcher import PatternError, normalize, parse_pattern
        try:
            ok = parse_pattern(args.pattern).matches(normalize(args.text))
        except PatternError as e:
            print(f"Ошибка: {e}")
            return 2
        print("совпало" if ok else "не совпало")
        return 0 if ok else 1
    else:
        from .crypto import decrypt_file, encrypt_file
        key = os.environ.get("DB_KEY", "").strip()
        if not key:
            print("Не задан DB_KEY", file=sys.stderr)
            return 2
        (encrypt_file if args.cmd == "encrypt" else decrypt_file)(args.src, args.dst, key)
    return 0


if __name__ == "__main__":
    sys.exit(main())
