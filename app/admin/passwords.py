"""PBKDF2-HMAC-SHA256 password hashes for the admin login.

The environment stores the hash, never the password. A missing or malformed
hash fails closed in the login route.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

MIN_ITERATIONS = 100_000
DEFAULT_ITERATIONS = 600_000
MAX_ITERATIONS = 2_000_000
_PREFIX = "pbkdf2_sha256"
_DIGEST_LENGTH = 32
_DUMMY_SALT = bytes.fromhex("5e" * 16)


def hash_password(password: str, *, iterations: int = DEFAULT_ITERATIONS) -> str:
    """Return a self-describing hash. The password is not retained."""
    if not isinstance(password, str) or password == "" or len(password) > 256:
        raise ValueError("Password must be 1 to 256 characters")
    if iterations < MIN_ITERATIONS or iterations > MAX_ITERATIONS:
        raise ValueError(f"iterations must be between {MIN_ITERATIONS} and {MAX_ITERATIONS}")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{_PREFIX}${iterations}${_b64encode(salt)}${_b64encode(digest)}"


def password_hash_is_valid(stored: object) -> bool:
    """True when ``stored`` parses as a hash this module will verify."""
    return _parse(stored) is not None


def verify_password(password: str, stored: str | None) -> bool:
    """Return True only for a well-formed hash of ``password``.

    Missing, blank, oversized, and malformed hashes are False. A dummy
    derivation runs on those paths so a missing hash is not obviously faster
    than a real check.
    """
    parsed = _parse(stored)
    if (
        parsed is None
        or not isinstance(password, str)
        or password == ""
        or len(password) > 256
    ):
        iterations = parsed[0] if parsed is not None else DEFAULT_ITERATIONS
        _burn(iterations)
        return False
    iterations, salt, expected = parsed
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(digest, expected)


def _parse(stored: object) -> tuple[int, bytes, bytes] | None:
    if not isinstance(stored, str) or stored.count("$") != 3:
        return None
    prefix, raw_iterations, raw_salt, raw_digest = stored.split("$")
    if prefix != _PREFIX:
        return None
    try:
        iterations = int(raw_iterations)
        salt = _b64decode(raw_salt)
        digest = _b64decode(raw_digest)
    except (ValueError, TypeError):
        return None
    if iterations < MIN_ITERATIONS or iterations > MAX_ITERATIONS:
        return None
    if not (8 <= len(salt) <= 64) or len(digest) != _DIGEST_LENGTH:
        return None
    return iterations, salt, digest


def _burn(iterations: int) -> None:
    count = iterations if MIN_ITERATIONS <= iterations <= MAX_ITERATIONS else DEFAULT_ITERATIONS
    hashlib.pbkdf2_hmac("sha256", b"unconfigured", _DUMMY_SALT, count)


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64decode(data: str) -> bytes:
    if not data or any(char.isspace() for char in data):
        raise ValueError("invalid base64")
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


def main() -> None:
    import getpass

    password = getpass.getpass("Password: ")
    confirm = getpass.getpass("Confirm: ")
    if not password or password != confirm:
        raise SystemExit("Passwords did not match.")
    print(hash_password(password))


if __name__ == "__main__":
    main()
