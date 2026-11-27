import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from app.api.routers.documents import document_passages
from app.core.exceptions import NotFoundError


class PreviewAccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_unowned_document_never_queries_passages(self):
        db = SimpleNamespace(execute=AsyncMock())
        with patch("app.repositories.document_repo.document_repo.get_by_id_and_user", new=AsyncMock(return_value=None)):
            with self.assertRaises(NotFoundError):
                await document_passages(uuid.uuid4(), 0, db, SimpleNamespace(id=uuid.uuid4()))
        db.execute.assert_not_awaited()

    async def test_preview_is_scoped_and_paginated(self):
        document_id, user_id = uuid.uuid4(), uuid.uuid4()
        chunks = [SimpleNamespace(id=uuid.uuid4(), content=str(i), metadata_={"page_number": i + 1}, chunk_index=i) for i in range(21)]
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: chunks))))
        with patch("app.repositories.document_repo.document_repo.get_by_id_and_user", new=AsyncMock(return_value=SimpleNamespace(original_name="test.txt"))):
            result = await document_passages(document_id, 0, db, SimpleNamespace(id=user_id))
        self.assertEqual(len(result["passages"]), 20)
        self.assertEqual(result["next_offset"], 20)
        params = db.execute.call_args.args[0].compile().params
        self.assertIn(document_id, params.values())
        self.assertIn(user_id, params.values())
