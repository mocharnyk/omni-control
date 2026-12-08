from lib.crypto import encrypt_value
from lib.models import AccountConfig

KEY = "0x" + "11" * 32


def test_proxy_plaintext_is_kept():
    acc = AccountConfig.model_validate({"name": "a", "privkey": KEY, "proxy": "http://h:1"})
    assert acc.proxy == "http://h:1"


def test_proxy_missing_is_none():
    acc = AccountConfig.model_validate({"name": "a", "privkey": KEY})
    assert acc.proxy is None


def test_encrypted_proxy_is_decrypted():
    proxy = "http://user:pass@host:8080"
    enc = encrypt_value(proxy, password="pw")
    acc_enc = encrypt_value(KEY, password="pw")

    import lib.crypto as crypto

    setattr(crypto._get_encryption_password, "cached_password", "pw")
    try:
        acc = AccountConfig.model_validate({"name": "a", "privkey": acc_enc, "proxy": enc})
    finally:
        delattr(crypto._get_encryption_password, "cached_password")

    assert acc.proxy == proxy
    assert acc.privkey.get_secret_value() == KEY
