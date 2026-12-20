import json
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from fastapi import BackgroundTasks
from app.rag.chunker import extract_sections, semantic_chunk
from app.rag.hybrid_retriever import PrivateDocumentScope, hybrid_retrieve
from app.services.chat_service import ChatService
from app.schemas.chat import ChatRequest
from app.core.exceptions import ValidationError
from app.core.security import password_version, hash_password
from app.api.routers.recovery import forgot_password, reset_password, ForgotRequest, ResetRequest


class ChunkTests(unittest.TestCase):
    def test_real_pdf_page_locations(self):
        data = Path(__file__).with_name("fixtures").joinpath("policy-pages.pdf").read_bytes()
        sections = extract_sections(data, "application/pdf")
        self.assertEqual([p for p, _ in sections], [1, 2])
        self.assertIn("150 dollars", sections[0][1])
        self.assertIn("180 dollars", sections[1][1])
        with self.assertRaisesRegex(ValueError, "page limit"):
            extract_sections(data, "application/pdf", max_pdf_pages=1)

    def test_large_unbroken_text_has_bounded_chunks(self):
        chunks = semantic_chunk("x" * 100000)
        self.assertGreater(len(chunks), 100)
        self.assertTrue(all(0 < len(c) <= 512 for c in chunks))


class ScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_library_cannot_start_chat(self):
        service = ChatService()
        service.get_or_create_session = AsyncMock()
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(first=lambda: None)))
        with self.assertRaisesRegex(ValidationError, "no ready documents"):
            await service.chat(db, SimpleNamespace(id=uuid.uuid4()), ChatRequest(message="Hello"))
        service.get_or_create_session.assert_not_awaited()

    async def test_unowned_document_cannot_be_selected(self):
        with patch("app.repositories.document_repo.document_repo.get_by_id_and_user", new=AsyncMock(return_value=None)):
            with self.assertRaises(ValidationError):
                await ChatService().chat(None, SimpleNamespace(id=uuid.uuid4()), ChatRequest(message="Hi", document_ids=[uuid.uuid4()]))

    async def test_both_retrieval_queries_are_bounded_and_scoped(self):
        user_id, doc_id = uuid.uuid4(), uuid.uuid4()
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(fetchall=lambda: [])))
        await hybrid_retrieve(
            db,
            SimpleNamespace(embed_query=AsyncMock(return_value=[0.1])),
            "policy changes",
            scope=PrivateDocumentScope(user_id, (doc_id,)),
        )
        self.assertEqual(db.execute.await_count, 2)
        for call in db.execute.call_args_list:
            sql, params = call.args
            self.assertIn("LIMIT", str(sql))
            self.assertEqual(params["limit"],20)
            self.assertEqual(params["user_id"],str(user_id))
            self.assertEqual(params["document_ids"],[str(doc_id)])


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_link_cannot_modify_account(self):
        redis = AsyncMock();redis.getdel.return_value = None
        manager = AsyncMock();manager.__aenter__.return_value = redis
        db = SimpleNamespace(execute=AsyncMock())
        with patch("app.api.routers.recovery.rate_limit", new=AsyncMock()), patch("app.api.routers.recovery.Redis.from_url", return_value=manager):
            with self.assertRaises(ValidationError):
                await reset_password(ResetRequest(token="x"*32,password="NewSecret123"),SimpleNamespace(client=None),db)
        db.execute.assert_not_awaited()

    async def test_reset_invalidates_old_password_version_and_refresh_tokens(self):
        old = hash_password("OldSecret123")
        user=SimpleNamespace(id=uuid.uuid4(),is_active=True,hashed_password=old)
        redis=AsyncMock();redis.getdel.return_value=json.dumps({"user_id":str(user.id),"version":password_version(old)})
        manager=AsyncMock();manager.__aenter__.return_value=redis
        db=SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda:user)),commit=AsyncMock())
        with patch("app.api.routers.recovery.rate_limit",new=AsyncMock()), patch("app.api.routers.recovery.Redis.from_url",return_value=manager), patch("app.api.routers.recovery.refresh_token_repo.revoke_all_for_user",new=AsyncMock()) as revoke:
            await reset_password(ResetRequest(token="x"*32,password="NewSecret123"),SimpleNamespace(client=None),db)
            revoke.assert_awaited_once_with(db,user.id)
        self.assertNotEqual(password_version(old),password_version(user.hashed_password))
        db.commit.assert_awaited_once()

    async def test_unknown_email_returns_generic_response_without_delivery(self):
        tasks=BackgroundTasks()
        with patch("app.api.routers.recovery.settings.SMTP_HOST","mail.example.test"), patch("app.api.routers.recovery.settings.SMTP_FROM","test@example.test"), patch("app.api.routers.recovery.rate_limit",new=AsyncMock()), patch("app.api.routers.recovery.user_repo.get_by_email",new=AsyncMock(return_value=None)):
            result=await forgot_password(ForgotRequest(email="nobody@example.com"),SimpleNamespace(client=None),tasks,None)
        self.assertIn("If an eligible account",result["message"])
        self.assertEqual(tasks.tasks,[])
