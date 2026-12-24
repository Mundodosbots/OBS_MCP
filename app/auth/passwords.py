"""Senhas com Argon2id."""

from __future__ import annotations

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

MIN_PASSWORD_LENGTH = 10

_hasher = PasswordHasher()  # Argon2id com parâmetros recomendados

# Hash de uma senha qualquer, usado para gastar o mesmo tempo quando o usuário não existe.
_DUMMY_HASH = _hasher.hash("senha-ficticia-para-tempo-constante")


class WeakPassword(ValueError):
    pass


def validate_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise WeakPassword(f"A senha precisa ter pelo menos {MIN_PASSWORD_LENGTH} caracteres.")
    if password.strip() != password:
        raise WeakPassword("A senha não pode começar nem terminar com espaço.")


def hash_password(password: str) -> str:
    validate_password(password)
    return _hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    try:
        return _hasher.verify(password_hash or _DUMMY_HASH, password) and password_hash is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return False
