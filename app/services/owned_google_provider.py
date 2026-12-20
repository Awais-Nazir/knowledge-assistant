"""Pinned Google endpoints + Authlib OIDC validation. No provider tokens are stored."""

import asyncio
import math
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx
from authlib.oauth2.client import OAuth2Client
from authlib.oidc.core import CodeIDToken
from joserfc import jwt
from joserfc.jwk import KeySet
from joserfc.jws import JWSRegistry

from app.services.owned_email_auth import canonical_email

AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
JWKS_ENDPOINT = "https://www.googleapis.com/oauth2/v3/certs"
ISSUER = "https://accounts.google.com"
CALLBACK_PATH = "/api/auth/google/callback"


class GoogleUnavailable(RuntimeError):
    def __init__(self):
        super().__init__("Google sign-in could not be completed; start again")


@dataclass(frozen=True)
class GoogleConfig:
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    production: bool = True

    def __post_init__(self):
        target = urlsplit(self.redirect_uri)
        if (
            not self.client_id.endswith(".apps.googleusercontent.com")
            or not self.client_secret
            or len(self.client_secret) > 4096
            or target.path != CALLBACK_PATH
            or not target.hostname
            or target.username
            or target.password
            or target.query
            or target.fragment
            or (
                target.scheme != "https"
                and not (
                    not self.production
                    and target.scheme == "http"
                    and target.hostname in {"localhost", "127.0.0.1"}
                )
            )
        ):
            raise ValueError("Configure the Google web client and exact callback URI")

    @classmethod
    def from_settings(cls, settings):
        return cls(
            settings.GOOGLE_CLIENT_ID,
            settings.GOOGLE_CLIENT_SECRET.get_secret_value(),
            settings.GOOGLE_REDIRECT_URI,
            production=settings.is_production,
        )


@dataclass(frozen=True)
class GoogleIdentity:
    subject: str
    email: str
    name: str
    authoritative_email: bool


class GoogleProvider:
    def __init__(self, config: GoogleConfig, *, transport=None):
        self.config = config
        self.transport = transport  # server/test injection only; never request input
        self._jwks = None
        self._jwks_until = 0
        self._jwks_lock = asyncio.Lock()

    def authorization_url(self, *, state: str, nonce: str, verifier: str) -> str:
        # Use protocol primitives directly; avoids Authlib's deprecated httpx shim.
        client = OAuth2Client(
            None,
            client_id=self.config.client_id,
            redirect_uri=self.config.redirect_uri,
            scope="openid email profile",
            code_challenge_method="S256",
        )
        url, _ = client.create_authorization_url(
            AUTHORIZE,
            state=state,
            code_verifier=verifier,
            nonce=nonce,
            prompt="select_account",
        )
        return url

    async def _json(self, client, method, url, **kwargs):
        # Stream bounds apply even to an unexpectedly large upstream error body.
        async with client.stream(method, url, **kwargs) as response:
            response.raise_for_status()
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content.extend(chunk)
                if len(content) > 65536:
                    raise GoogleUnavailable()
            import json

            result = json.loads(content)
            if not isinstance(result, dict):
                raise GoogleUnavailable()
            return result

    async def _keyset(self, client, kid):
        async with self._jwks_lock:
            if (
                self._jwks is None
                or time.monotonic() >= self._jwks_until
                or not any(k.get("kid") == kid for k in self._jwks["keys"])
            ):
                raw = await self._json(client, "GET", JWKS_ENDPOINT)
                keys = raw.get("keys")
                if not isinstance(keys, list) or not 1 <= len(keys) <= 16:
                    raise GoogleUnavailable()
                self._jwks = {
                    "keys": [
                        k
                        for k in keys
                        if isinstance(k, dict)
                        and k.get("kty") == "RSA"
                        and k.get("use", "sig") == "sig"
                        and k.get("alg", "RS256") == "RS256"
                    ]
                }
                self._jwks_until = time.monotonic() + 3600
            return KeySet.import_key_set(self._jwks)

    async def exchange(
        self, *, code: str, verifier: str, nonce: str, now: int
    ) -> GoogleIdentity:
        """One exchange attempt; errors never include provider bodies or credentials."""
        try:
            async with httpx.AsyncClient(
                transport=self.transport,
                follow_redirects=False,
                timeout=httpx.Timeout(10, connect=5),
                trust_env=False,
            ) as client:
                token = await self._json(
                    client,
                    "POST",
                    TOKEN_ENDPOINT,
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "client_id": self.config.client_id,
                        "client_secret": self.config.client_secret,
                        "redirect_uri": self.config.redirect_uri,
                        "code_verifier": verifier,
                    },
                )
                encoded, access = token.get("id_token"), token.get("access_token")
                if (
                    not isinstance(encoded, str)
                    or len(encoded) > 16384
                    or not isinstance(access, str)
                    or not 1 <= len(access) <= 8192
                    or str(token.get("token_type", "")).lower() != "bearer"
                ):
                    raise GoogleUnavailable()
                # Header decoding here selects a pinned-server key only. It grants
                # no identity; joserfc verifies signature/algorithm before claims use.
                import base64
                import json

                header_part = encoded.split(".", 1)[0]
                header = json.loads(
                    base64.urlsafe_b64decode(
                        header_part + "=" * (-len(header_part) % 4)
                    )
                )
                kid = header.get("kid")
                if not isinstance(kid, str) or not 1 <= len(kid) <= 255:
                    raise GoogleUnavailable()
                keyset = await self._keyset(client, kid)
                verified = jwt.decode(
                    encoded, keyset, registry=JWSRegistry(algorithms=["RS256"])
                )
                claims = CodeIDToken(
                    verified.claims,
                    verified.header,
                    options={
                        "iss": {"values": [ISSUER, "accounts.google.com"]},
                        "aud": {"essential": True, "value": self.config.client_id},
                    },
                    params={
                        "client_id": self.config.client_id,
                        "nonce": nonce,
                        "access_token": access,
                    },
                )
                claims.validate(now=now, leeway=30)
                for name in ("iat", "exp"):
                    value = claims[name]
                    if type(value) not in {int, float} or not math.isfinite(value):
                        raise GoogleUnavailable()
                if claims["iat"] < now - 330 or claims["exp"] <= claims["iat"]:
                    raise GoogleUnavailable()
                subject, email = claims.get("sub"), claims.get("email")
                if (
                    not isinstance(subject, str)
                    or not 1 <= len(subject) <= 255
                    or not isinstance(email, str)
                    or claims.get("email_verified") is not True
                ):
                    raise GoogleUnavailable()
                email = canonical_email(email)
                hd = claims.get("hd")
                authoritative = email.endswith("@gmail.com") or (
                    isinstance(hd, str) and bool(hd)
                )
                name = claims.get("name")
                return GoogleIdentity(
                    subject,
                    email,
                    name.strip()[:255]
                    if isinstance(name, str) and name.strip()
                    else "Folio owner",
                    authoritative,
                )
        except Exception:
            raise GoogleUnavailable() from None
