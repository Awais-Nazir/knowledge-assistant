"""Bounded public HTTPS-page import. No redirects, proxies or secondary resources."""

import asyncio
import hashlib
import ipaddress
import socket
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx
import jwt
from lxml import html

from app.core.config import settings
from app.core.exceptions import AppException

MAX_BYTES = 1_000_000
MAX_TEXT = 20_000
_import_slots = asyncio.Semaphore(2)


def checked_url(value: str) -> tuple[str, str]:
    try:
        if any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value:
            raise ValueError
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
            or len(value) > 2048
        ):
            raise ValueError
        host = parsed.hostname.encode("idna").decode("ascii")
    except (ValueError, UnicodeError):
        raise AppException(
            "Use a public HTTPS page without credentials or a custom port.", 422
        ) from None
    if host.endswith(".") or host.endswith((".localhost", ".local", ".internal")):
        raise AppException("This website address cannot be imported.", 422)
    return host, parsed.path or "/"


def public_ipv4(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return (
        isinstance(ip, ipaddress.IPv4Address)
        and ip.is_global
        and not (
            ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_private
        )
    )


def resolve_public(host: str) -> str:
    records = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
    addresses = sorted({row[4][0] for row in records})
    if not addresses or not all(public_ipv4(ip) for ip in addresses):
        raise AppException("Use a website with a public internet address.", 422)
    return addresses[0]


def extract_page(content: bytes) -> tuple[str, str]:
    try:
        tree = html.fromstring(content, parser=html.HTMLParser(no_network=True))
    except (ValueError, html.etree.ParserError):
        raise AppException("This page could not be read.", 422) from None
    title = (
        " ".join(tree.xpath("//title/text()")).strip()[:120] or "Imported website page"
    )
    for element in tree.xpath(
        "//script|//style|//nav|//footer|//header|//form|//noscript|//svg"
    ):
        element.drop_tree()
    text = " ".join(tree.text_content().split())
    if not 20 <= len(text) <= MAX_TEXT:
        raise AppException(
            "This page has too little or too much readable text. "
            "Upload a document instead.",
            422,
        )
    return title, text


async def fetch_page(url: str) -> tuple[str, str]:
    host, path = checked_url(url)
    query = urlsplit(url).query
    try:
        async with _import_slots, asyncio.timeout(15):
            address = await asyncio.to_thread(resolve_public, host)
            # Pin the validated IP for the connection; validate TLS against the host.
            # Avoid a second DNS lookup that could rebind to a private address.
            target = f"https://{address}{path}" + (f"?{query}" if query else "")
            async with httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=8,
            ) as client:
                async with client.stream(
                    "GET",
                    target,
                    headers={
                        "Host": host,
                        "Accept": "text/html",
                        "Accept-Encoding": "identity",
                    },
                    extensions={"sni_hostname": host},
                ) as response:
                    if response.is_redirect:
                        raise AppException(
                            "Use the final HTTPS page URL; redirects are not followed.",
                            422,
                        )
                    if response.status_code != 200:
                        raise AppException(
                            "The website did not return a readable public page.", 422
                        )
                    if (
                        response.headers.get("content-encoding", "identity").lower()
                        != "identity"
                    ):
                        raise AppException(
                            "This page uses an unsupported transfer encoding.", 422
                        )
                    mime = (
                        response.headers.get("content-type", "")
                        .split(";", 1)[0]
                        .lower()
                    )
                    if mime not in ("text/html", "text/plain"):
                        raise AppException(
                            "Import an HTML page, or upload the file instead.", 422
                        )
                    data = bytearray()
                    async for chunk in response.aiter_raw():
                        if len(data) + len(chunk) > MAX_BYTES:
                            raise AppException("This page is too large to import.", 422)
                        data.extend(chunk)
            return extract_page(bytes(data))
    except (httpx.HTTPError, OSError, TimeoutError):
        raise AppException(
            "The website could not be reached securely. Upload a document instead.", 422
        ) from None


def preview_token(owner_id, url: str, title: str, text: str) -> str:
    return jwt.encode(
        {
            "sub": str(owner_id),
            "aud": "folio-website-import",
            "url": url,
            "title": title,
            "digest": hashlib.sha256(text.encode()).hexdigest(),
            "exp": datetime.now(UTC) + timedelta(minutes=10),
        },
        settings.SECRET_KEY,
        algorithm="HS256",
    )


def verify_preview(owner_id, token: str, text: str) -> dict:
    try:
        data = jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=["HS256"],
            audience="folio-website-import",
            options={"require": ["exp", "sub", "aud"]},
        )
        if (
            data["sub"] != str(owner_id)
            or data["digest"] != hashlib.sha256(text.encode()).hexdigest()
        ):
            raise ValueError
        checked_url(data["url"])
        return data
    except (jwt.PyJWTError, ValueError, KeyError):
        raise AppException(
            "This import preview changed or expired. Fetch the page again.", 422
        ) from None
