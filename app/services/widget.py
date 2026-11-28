import re
from typing import Literal
from urllib.parse import urlsplit

from app.core.config import settings
from app.core.exceptions import AppException
from app.models.bot import Bot

WidgetAccent = Literal["blue", "teal", "violet", "charcoal"]
_HOSTNAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_LOOPBACK = ("localhost", "127.0.0.1")
_INVALID_ORIGIN = "Enter a website address, such as https://www.example.com."


def website_origin(value: str) -> str:
    address = value.strip()
    if address and not any(char.isspace() or ord(char) < 32 for char in address):
        try:
            url = urlsplit(address if "://" in address else f"https://{address}")
            host = (url.hostname or "").rstrip(".").encode("idna").decode().lower()
            port = url.port
            local = not settings.is_production and host in _LOOPBACK
            if (
                url.username is None
                and url.password is None
                and "\\" not in address
                and (local or ("." in host and host.rsplit(".", 1)[-1][0:1].isalpha()))
                and all(_HOSTNAME.fullmatch(label) for label in host.split("."))
            ):
                if url.scheme == "https" and port in (None, 443):
                    origin = f"https://{host}"
                elif local and url.scheme == "http":
                    origin = f"http://{host}" + (
                        f":{port}" if port not in (None, 80) else ""
                    )
                else:
                    raise ValueError
                if len(origin) <= 253:
                    return origin
        except (UnicodeError, ValueError):
            pass
    raise AppException(_INVALID_ORIGIN, 422, "WIDGET_INVALID_SITE")


def chat_accent(
    bot: Bot, field: Literal["widget_accent", "hosted_accent"]
) -> WidgetAccent:
    accent = bot.colors.get(field)
    return accent if accent in ("blue", "teal", "violet", "charcoal") else "blue"
