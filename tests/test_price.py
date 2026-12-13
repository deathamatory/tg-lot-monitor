import pytest

from lotmon.price import Price, is_lower, parse_price


@pytest.mark.parametrize("text,amount,cur", [
    ("RTX 3060, 25 000 ₽", 25000, "RUB"),
    ("Цена 35к руб", 35000, "RUB"),
    ("продам 4070 за 450$", 450, "USD"),
    ("$1,200 obo", 1200, "USD"),
    ("1200 лари, Тбилиси", 1200, "GEL"),
    ("Цена: 30000", 30000, None),
    ("отдам за 15 тыс", 15000, None),
    ("2.5 млн тенге", 2_500_000, "KZT"),
    ("38.500р торг", 38500, "RUB"),
])
def test_parse(text, amount, cur):
    p = parse_price(text)
    assert p == Price(amount, cur)


@pytest.mark.parametrize("text", ["RTX 3060 12gb", "Pixel 10 Pro 256", ""])
def test_no_price(text):
    assert parse_price(text) is None


def test_is_lower():
    assert is_lower(Price(100, "USD"), Price(120, "USD"))
    assert not is_lower(Price(100, "USD"), Price(120, "RUB"))
    assert not is_lower(Price(130, "USD"), Price(120, "USD"))
    assert not is_lower(None, Price(120, "USD"))
