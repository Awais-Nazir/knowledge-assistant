import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.exceptions import AppException
from app.services import whatsapp as meta
from app.services import whatsapp_dialog as dialog
from app.services.whatsapp_copy import language


def test_tenant_mapping_and_event_filter():
    phone = "123456789"
    number = meta.Number(bot=uuid4(), token=SecretStr("test"))
    mapping = {phone: number}
    msg = {
        "timestamp": str(int(time.time())),
        "id": "wamid.1",
        "from": "923001234567",
        "type": "text",
        "text": {"body": "Hello"},
    }
    value = {"metadata": {"phone_number_id": phone}, "messages": [msg]}
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"field": "messages", "value": value}]}],
    }
    assert not list(meta.inbound(payload, {}))
    (event,) = meta.inbound(payload, mapping)
    assert event["bot"] == str(number.bot)
    msg["timestamp"] = str(int(time.time()) - 86500)
    assert not list(meta.inbound(payload, mapping))
    value["statuses"] = [{"status": "delivered"}]
    assert not list(meta.inbound(payload, mapping))
    value["statuses"] = [{"status": "failed"}]
    assert list(meta.inbound(payload, mapping)) == [
        {"failed": True, "bot": str(number.bot)}
    ]
    entry = {"bot": str(number.bot), "token": "dummy"}
    with patch.multiple(
        settings,
        WHATSAPP_APP_SECRET=SecretStr("local"),
        WHATSAPP_VERIFY_TOKEN=SecretStr("verify"),
        WHATSAPP_NUMBERS=SecretStr(json.dumps({phone: entry, "654321": entry})),
    ):
        assert not meta.numbers()


@pytest.mark.asyncio
async def test_send_text_only():
    phone = "123456789"
    number = meta.Number(bot=uuid4(), token=SecretStr("dummy"))

    async def verify(req):
        assert req.url.host == "graph.facebook.com"
        assert req.url.path.endswith("/123456789/messages")
        assert req.headers["authorization"] == "Bearer dummy"
        content = json.loads(req.content)
        assert content["to"] == "923001234567"
        assert content["text"] == {"body": "شکریہ", "preview_url": False}
        return httpx.Response(200, json={"messages": [{"id": "wamid.1"}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(verify))
    with patch.object(meta.httpx, "AsyncClient", return_value=client):
        await meta.send(phone, number, "923001234567", "شکریہ")


@pytest.mark.asyncio
async def test_required_fields_hidden_phone_and_consent():
    target = SimpleNamespace(bot=SimpleNamespace(hosted_slug="s" * 43), owner=None)
    profile = {
        "capture_leads": True,
        "retention_days": 7,
        "lead_form": {
            "name": "hidden",
            "phone": "hidden",
            "email": "optional",
            "message": "hidden",
            "revision": "r",
            "questions": [
                {
                    "id": "course",
                    "label": "Course",
                    "required": True,
                    "options": ["Maths", "English"],
                }
            ],
        },
    }
    state = {"session": "t" * 43}

    async def chat(text):
        return await dialog.turn(None, target, state, "923001234567", text, "test")

    with (
        patch.object(dialog, "public_profile", return_value=profile),
        patch.object(dialog, "save_lead", new_callable=AsyncMock) as save,
    ):
        assert "email" in await chat("CALL")
        assert "Course" in await chat("abc@example.com")
        assert "try again" in await chat("3")
        assert "7 days" in await chat("2")
        save.assert_not_called()
        await chat("YES")
        data = save.await_args.args[0]
        assert data.phone is None and data.answers == {"course": "English"}
        assert data.consent and data.retention_days == 7
        await chat("CALL")
        profile["lead_form"]["revision"] = "changed"
        assert "start again" in await chat("new@example.com")
        assert "draft" not in state


@pytest.mark.asyncio
async def test_conflict_refresh_without_false_confirmation():
    target = SimpleNamespace(bot=None, owner=None)
    state = {"session": "s" * 43}
    slot = {"id": uuid4(), "starts_at": datetime.now(UTC) + timedelta(days=1)}

    async def chat(text):
        return await dialog.turn(None, target, state, "923001234567", text, "test")

    with (
        patch.object(dialog, "public_profile", return_value={"capture_leads": False}),
        patch.object(dialog, "availability", side_effect=[[slot], []]),
        patch.object(
            dialog, "reserve", side_effect=AppException("taken", 409, "SLOT_TAKEN")
        ) as reserve,
    ):
        assert "PKT" in await chat("BOOK")
        for message in ["1", "Ali", "ali@example.com", "Admissions"]:
            await chat(message)
        reserve.assert_not_called()
        assert "no longer free" in await chat("YES")
        assert "booked" not in state and "draft" not in state


def test_language():
    assert language("Can I book tomorrow?") == 0
    assert language("ملاقات کب ہو سکتی ہے؟") == 1
    assert language("Mujhe appointment chahiye") == 2
    assert language("BOOK", 2) == 2


@pytest.mark.asyncio
async def test_cloud_signup_registration():
    from app.services import whatsapp_signup as signup

    link = SimpleNamespace(waba="123456", phone="987654", coexist=False, ready=False)
    calls = []
    factory = httpx.AsyncClient

    def graph(request):
        assert request.headers["authorization"] == "Bearer fixture"
        assert "fixture" not in str(request.url)
        calls.append(request.url.path.split("/")[-1])
        if calls[-1] == "register":
            assert json.loads(request.content) == {
                "messaging_product": "whatsapp",
                "pin": "012345",
            }
        return httpx.Response(200, json={"success": True})

    with patch.object(
        httpx,
        "AsyncClient",
        side_effect=lambda **kw: factory(transport=httpx.MockTransport(graph), **kw),
    ):
        await signup.provision(link, "fixture", SecretStr("012345"), False)
        assert link.ready
        await signup.provision(link, "fixture", None, True)
    assert calls == ["subscribed_apps", "register", "subscribed_apps"]
