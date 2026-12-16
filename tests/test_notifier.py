from lotmon.dedup import Verdict
from lotmon.notifier import CAPTION_LIMIT, compose, keyboard
from lotmon.pipeline import Decision, Post
from lotmon.price import Price


def _post(text):
    return Post(chat_id=-1, msg_id=5, date=0, text=text, chat_title="Барахолка <Тбилиси>",
                link="https://t.me/c/123/5", seller_key="@vasya", seller_label="Вася",
                seller_username="vasya")


def test_compose_fits_limit_after_escaping():
    d = Decision(1, ["RTX"], Verdict("price_drop", Price(500, "USD")), Price(450, "USD"))
    text = compose(d, _post("<b>&" * 2000), CAPTION_LIMIT)
    assert len(text) <= CAPTION_LIMIT
    assert "500 USD → <b>450 USD</b>" in text
    assert "&lt;Тбилиси&gt;" in text


def test_keyboard_buttons():
    kb = keyboard(7, _post("x"))
    flat = [b for row in kb.inline_keyboard for b in row]
    assert [b.callback_data for b in flat if b.callback_data] == ["ni:7", "hs:7", "hc:7"]
    assert "https://t.me/vasya" in [b.url for b in flat]
