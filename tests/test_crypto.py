from lotmon.crypto import decrypt_file, encrypt_file, new_key
from lotmon.storage import Store


def test_roundtrip(tmp_path):
    db = tmp_path / "a.sqlite"
    s = Store(str(db))
    s.add_search("RTX", ["rtx 30*"])
    s.close()
    key = new_key()
    encrypt_file(str(db), str(tmp_path / "a.enc"), key)
    assert b"rtx" not in (tmp_path / "a.enc").read_bytes()
    decrypt_file(str(tmp_path / "a.enc"), str(tmp_path / "b.sqlite"), key)
    assert Store(str(tmp_path / "b.sqlite")).searches()[0].include == ["rtx 30*"]
