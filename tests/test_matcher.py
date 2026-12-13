import pytest

from lotmon.matcher import PatternError, SearchRule, parse_pattern, normalize


def m(pattern, text):
    return parse_pattern(pattern).matches(normalize(text))


@pytest.mark.parametrize("text", [
    "Продам RTX3060 12gb", "rtx 3080 ti б/у", "Видеокарта RTX-3070", "rTx 3090", "RTX 30 серии",
])
def test_mask_rtx30(text):
    assert m("rtx 30*", text)


@pytest.mark.parametrize("text", ["RTX 4060", "GTX 1060", "artx3060", "rtx2060"])
def test_mask_rtx30_negative(text):
    assert not m("rtx 30*", text)


def test_star_matches_suffix_and_cyrillic():
    assert m("30*", "3070ти в идеале")
    assert m("квартир*", "Сдаётся квартира")
    assert m("сдается", "Сдаётся квартира")  # ё = е


def test_digit_end_boundary():
    assert m("pixel 10", "Pixel 10 Pro 256")
    assert not m("pixel 10", "pixel 100")
    assert m("pixel 1?", "pixel 11")


def test_all_parts_any_order():
    assert m("квартира + ваке", "Ваке, сдам квартиру... нет: квартира 2 комнаты")
    assert not m("квартира + ваке", "квартира в Сабуртало")


def test_regex():
    assert m(r"/pixel\s?1[01]\b/", "PIXEL11 pro")
    with pytest.raises(PatternError):
        parse_pattern("/([/")


def test_search_rule_exclusions():
    rule = SearchRule.build(1, "RTX", ["rtx 30*", "rtx 40*"], ["куплю", "ремонт*"])
    assert rule.matches("Продам RTX 4070 Super")
    assert not rule.matches("Куплю rtx 3060")
    assert not rule.matches("RTX 3080 в ремонте")
    assert not rule.matches("Продам велосипед")


def test_broken_pattern_ignored():
    rule = SearchRule.build(1, "x", ["/([/", "pixel 10"], [])
    assert rule.matches("pixel 10")
