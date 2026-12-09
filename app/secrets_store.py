"""Encryption for tenant secrets (e.g. a tenant's own SocialCrawl API key).

The key comes from APP_SECRET_KEY. Without it, a random key is created once in
var/secret.key (readable only by the owner) so local runs work; in production set
APP_SECRET_KEY, because losing the key makes stored secrets unreadable.
"""
from __future__ import annotations

import base64
import hashlib
import os
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from . import db


@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    secret = os.getenv("APP_SECRET_KEY", "")
    if not secret:
        path = db.DB_PATH.parent / "secret.key"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(base64.urlsafe_b64encode(os.urandom(32)).decode())
        secret = path.read_text().strip()
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        return ""  # key changed: treat the secret as not set
