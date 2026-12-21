"""Simulated Meta media and transcription boundary tests."""

import hashlib
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.services.voice import LIMIT, read_note
from app.services.whatsapp import Number


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "foreign",
        "redirect",
        "size",
        "overflow",
        "hash",
        "confidence",
        "mime",
        "bad_header",
    ],
)
async def test_voice_boundary(case, caplog):
    caplog.set_level("INFO", logger="httpx")
    media = b"OggS" + b"OpusHead" + bytes(32)
    calls = []

    def respond(req):
        calls.append(req.url.host)
        if req.url.host == "graph.facebook.com":
            assert req.url.params["phone_number_id"] == "123456"
            return httpx.Response(
                200,
                json={
                    "id": "555555",
                    "url": "https://lookaside.fbsbx.com"
                    + (".invalid" if case == "foreign" else "")
                    + "/file",
                    "mime_type": "audio/mpeg" if case == "mime" else "audio/ogg",
                    "file_size": LIMIT + 1 if case == "size" else len(media),
                    "sha256": "abc"
                    if case == "hash"
                    else hashlib.sha256(media).hexdigest(),
                },
            )
        if req.url.host == "lookaside.fbsbx.com":
            assert req.headers["Authorization"] == "Bearer fixture"
            if case == "redirect":
                return httpx.Response(302, headers={"location": "https://example.org"})
            return httpx.Response(
                200,
                content=bytes(len(media))
                if case == "bad_header"
                else media + (b"x" if case == "overflow" else b""),
            )
        assert req.url.host == "api.openai.com"
        assert b"fixture" not in req.content and media in req.content
        assert req.headers["Authorization"] != "Bearer fixture"
        return httpx.Response(
            200,
            json={
                "text": "Aap kab khultay hain?",
                "logprobs": [{"logprob": -3 if case == "confidence" else -0.1}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        try:
            text = await read_note(
                client,
                {"audio": "555555", "phone": "123456"},
                Number(bot=uuid4(), token=SecretStr("fixture")),
            )
        except httpx.HTTPStatusError:
            assert case == "redirect"
            text = ""
    assert text == ("Aap kab khultay hain?" if case == "ok" else "")
    assert "lookaside.fbsbx.com" not in caplog.text
    assert ("api.openai.com" in calls) == (case in {"ok", "confidence"})
