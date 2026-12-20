"""Versioned, purpose/row-bound authenticated encryption for temporary auth data."""

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass, field
from uuid import UUID

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


@dataclass(frozen=True)
class AuthKeys:
    active_id: str
    keys: dict[str, bytes] = field(repr=False)
    rate_key: bytes = field(repr=False)

    def __post_init__(self):
        if (
            self.active_id not in self.keys
            or not self.keys
            or len(self.rate_key) != 32
            or any(not k or len(k) > 64 or len(v) != 32 for k, v in self.keys.items())
        ):
            raise ValueError("Configure versioned 256-bit authentication keys")

    def key(self, key_id: str, purpose: str) -> bytes:
        return HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=("folio-auth-v1:" + purpose).encode(),
        ).derive(self.keys[key_id])

    def seal(self, value: dict, *, purpose: str, row_id: UUID) -> tuple[bytes, str]:
        nonce = secrets.token_bytes(12)
        aad = (purpose + ":" + str(row_id)).encode()
        ciphertext = AESGCM(self.key(self.active_id, "encryption")).encrypt(
            nonce, json.dumps(value).encode(), aad
        )
        return nonce + ciphertext, self.active_id

    def open(
        self, ciphertext: bytes, key_id: str, *, purpose: str, row_id: UUID
    ) -> dict:
        aad = (purpose + ":" + str(row_id)).encode()
        value = AESGCM(self.key(key_id, "encryption")).decrypt(
            ciphertext[:12], ciphertext[12:], aad
        )
        return json.loads(value)

    def code_digest(self, code: str, *, purpose: str, row_id: UUID, key_id: str) -> str:
        message = (purpose + ":" + str(row_id) + ":" + code).encode()
        return hmac.new(
            self.key(key_id, "challenge"), message, hashlib.sha256
        ).hexdigest()

    def bucket(self, value: str) -> UUID:
        return UUID(
            bytes=hmac.new(self.rate_key, value.encode(), hashlib.sha256).digest()[:16]
        )

    @classmethod
    def from_settings(cls, settings):
        try:
            encoded = json.loads(settings.OWNED_AUTH_KEYS_JSON.get_secret_value())

            def decode(value):
                return base64.b64decode(value, altchars=b"-_", validate=True)

            if not isinstance(encoded, dict) or not 1 <= len(encoded) <= 10:
                raise ValueError
            return cls(
                settings.OWNED_AUTH_ACTIVE_KEY_ID,
                {key: decode(value) for key, value in encoded.items()},
                decode(settings.OWNED_AUTH_RATE_KEY.get_secret_value()),
            )
        except Exception:
            raise ValueError(
                "Configure protected authentication key material"
            ) from None
