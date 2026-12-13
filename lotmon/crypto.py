"""Шифрование файла БД между запусками в GitHub Actions (репозиторий публичный)."""

from __future__ import annotations

import gzip
from pathlib import Path

from cryptography.fernet import Fernet


def new_key() -> str:
    return Fernet.generate_key().decode()


def encrypt_file(src: str, dst: str, key: str) -> None:
    data = gzip.compress(Path(src).read_bytes())
    Path(dst).write_bytes(Fernet(key.encode()).encrypt(data))


def decrypt_file(src: str, dst: str, key: str) -> None:
    data = Fernet(key.encode()).decrypt(Path(src).read_bytes())
    Path(dst).write_bytes(gzip.decompress(data))
