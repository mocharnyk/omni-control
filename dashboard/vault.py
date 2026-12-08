# Secret handling: reuse delta-farmer's verified encryption (lib.crypto) and redact everything
# that could leak into logs, events, API errors or the frontend.
import os
import re
from urllib.parse import urlsplit

from lib.crypto import ENC_PREFIX, decrypt_value, encrypt_value, is_encrypted
from lib.http import parse_proxy

PASSWORD_ENV = "DF_CONFIG_PASSWORD"


class SecretsUnavailable(RuntimeError):
    pass


def master_password() -> str:
    """The same password the engine uses (DF_CONFIG_PASSWORD). Required, never prompted."""
    from lib.crypto import _get_env_password

    pwd = _get_env_password()
    if not pwd:
        raise SecretsUnavailable(f"{PASSWORD_ENV} is not set")
    return pwd


def encrypt(plaintext: str) -> str:
    return encrypt_value(plaintext, password=master_password())


def decrypt(value: str) -> str:
    if not is_encrypted(value):
        raise ValueError("value is not encrypted")
    return decrypt_value(value, password=master_password())


def proxy_display(proxy: str | None) -> str | None:
    """Public, credential-free label: scheme://host:port (+ 'auth' marker)."""
    url = parse_proxy(proxy)
    if not url:
        return None
    try:
        parts = urlsplit(url)
        port = f":{parts.port}" if parts.port else ""
        auth = " auth" if parts.username or parts.password else ""
        return f"{parts.scheme}://{parts.hostname or '?'}{port}{auth}"
    except ValueError:
        return "invalid"


# MARK: Redaction

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?<!\d)\d{5,}:[A-Za-z0-9_-]{30,}"), "***tg-token***"),
    (re.compile(re.escape(ENC_PREFIX) + r"[A-Za-z0-9_\-=]+"), "enc:***"),
    (re.compile(r"(?<![0-9a-fA-F])(0x)?[0-9a-fA-F]{64}(?![0-9a-fA-F])"), "***key***"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^\s/@:]+:[^\s/@]+@"), r"\1***:***@"),
    (re.compile(r"(?i)\b([\w.\-]+:\d{2,5}):[^\s:]+:[^\s:]+\b"), r"\1:***:***"),
    (
        re.compile(
            r"(?i)(vr-token|cf_clearance|__cf_bm|authorization|cookie|clientKey|captcha_key|token)"
            r"([\"']?\s*[:=]\s*[\"']?)[^\s\"',;}]+"
        ),
        r"\1\2***",
    ),
]


def redact(text: str, extra: list[str] | None = None) -> str:
    """Remove private keys, encrypted blobs, proxy credentials, cookies and tokens from text."""
    if not text:
        return text
    for secret in extra or []:
        if secret and len(secret) >= 6:
            text = text.replace(secret, "***")
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


def known_secrets_from_env() -> list[str]:
    values = [os.getenv(PASSWORD_ENV) or "", os.getenv("CAPTCHA_KEY") or ""]
    return [v for v in values if v]
