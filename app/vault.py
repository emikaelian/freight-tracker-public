"""Encrypts API keys before they go into the database (Fernet / AES). The key is APP_ENCRYPTION_KEY in .env."""
from cryptography.fernet import Fernet, InvalidToken

from . import config


def available() -> bool:
    return _fernet() is not None


def _fernet():
    k = config.APP_ENCRYPTION_KEY
    if not k:
        return None
    try:
        return Fernet(k.encode())
    except (ValueError, TypeError):
        return None


def encrypt(plain: str) -> str:
    f = _fernet()
    if not f:
        raise RuntimeError("APP_ENCRYPTION_KEY is missing or not valid")
    return f.encrypt(plain.encode()).decode()


def decrypt(token: str | None) -> str | None:
    f = _fernet()
    if not f or not token:
        return None
    try:
        return f.decrypt(token.encode()).decode()
    except InvalidToken:
        return None


def last4(plain: str) -> str:
    return plain[-4:] if plain and len(plain) >= 8 else "••••"
