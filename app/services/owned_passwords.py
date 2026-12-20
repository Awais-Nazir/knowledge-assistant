"""Owned password policy. Legacy JWT password helpers deliberately stay unchanged."""

import asyncio
import unicodedata

from pwdlib import PasswordHash
from pwdlib.exceptions import HashVerificationError, UnknownHashError
from pwdlib.hashers.argon2 import Argon2Hasher
from pwdlib.hashers.bcrypt import BcryptHasher

# 64 MiB per operation; at most two expensive operations per API process.
HASHER = PasswordHash((Argon2Hasher(parallelism=1), BcryptHasher()))
HASH_SLOTS = asyncio.Semaphore(2)
DUMMY_HASH = HASHER.hash("not-a-real-account-password")


def normalized_password(value: str, *, new: bool = False) -> str:
    if not isinstance(value, str) or len(value) > 128:
        raise ValueError("Use a password between 15 and 128 characters")
    value = unicodedata.normalize("NFC", value)
    if not value or len(value.encode("utf-8")) > 512 or (new and len(value) < 15):
        raise ValueError("Use a password between 15 and 128 characters")
    # A local starter blocklist, not a claim of comprehensive breach detection.
    if new and value.casefold() in {
        "passwordpassword",
        "password123456789",
        "123456789012345",
        "qwertyuiopasdfgh",
        "thisisapassword",
        "letmeinletmeinletmein",
    }:
        raise ValueError("Choose a less common password or passphrase")
    return value


async def make_password(value: str) -> str:
    value = normalized_password(value, new=True)
    async with HASH_SLOTS:
        return await asyncio.to_thread(HASHER.hash, value)


async def check_password(value: str, stored: str | None) -> tuple[bool, str | None]:
    original = value
    try:
        value = normalized_password(value)
    except ValueError:
        value, stored = "invalid-password-input", None
    async with HASH_SLOTS:
        try:
            if stored and stored.startswith(("$2a$", "$2b$", "$2y$")):
                # Historical bcrypt used the original UTF-8 spelling. Upgrade to
                # normalized Argon2 only after proving the historical password.
                valid = await asyncio.to_thread(BcryptHasher().verify, original, stored)
                return (
                    (True, await asyncio.to_thread(HASHER.hash, value))
                    if valid
                    else (False, None)
                )
            valid, upgraded = await asyncio.to_thread(
                HASHER.verify_and_update, value, stored or DUMMY_HASH
            )
            return (valid, upgraded) if stored else (False, None)
        except (HashVerificationError, UnknownHashError, ValueError, TypeError):
            # Malformed/unsupported imports fail closed, without exposing the hash.
            await asyncio.to_thread(HASHER.verify, value, DUMMY_HASH)
            return False, None
