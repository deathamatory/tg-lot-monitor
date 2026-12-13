import asyncio

import pytest
from telethon import errors

from lotmon.login import LoginError, sign_in_flow


class FakeClient:
    def __init__(self, code="12345", password="secret", send_error=None):
        self.code, self.password, self.send_error = code, password, send_error
        self.calls = []

    async def send_code_request(self, phone):
        self.calls.append("send_code")
        if self.send_error:
            raise self.send_error
        return type("Sent", (), {"phone_code_hash": "h"})()

    async def sign_in(self, phone=None, code=None, password=None, phone_code_hash=None):
        if code is not None:
            self.calls.append("code")
            if code != self.code:
                raise errors.PhoneCodeInvalidError(request=None)
            if self.password:
                raise errors.SessionPasswordNeededError(request=None)
            return "me"
        assert password, "пустой пароль заставил бы Telethon заново запросить код"
        self.calls.append("password")
        if password != self.password:
            raise errors.PasswordHashInvalidError(request=None)
        return "me"


def answers(*items):
    it = iter(items)
    return lambda prompt: next(it)


def test_code_then_password_empty_password_reasked():
    c = FakeClient()
    asyncio.run(sign_in_flow(c, "+1", answers("12345"), answers("", "wrong", "secret")))
    assert c.calls == ["send_code", "code", "password", "password"]


def test_without_2fa():
    c = FakeClient(password=None)
    asyncio.run(sign_in_flow(c, "+1", answers("000", "12345"), answers()))
    assert c.calls == ["send_code", "code", "code"]


def test_code_never_resent():
    c = FakeClient()
    asyncio.run(sign_in_flow(c, "+1", answers("12345"), answers("secret")))
    assert c.calls.count("send_code") == 1


def test_send_code_unavailable_is_friendly():
    c = FakeClient(send_error=errors.SendCodeUnavailableError(request=None))
    with pytest.raises(LoginError, match="Подожди"):
        asyncio.run(sign_in_flow(c, "+1", answers(), answers()))
