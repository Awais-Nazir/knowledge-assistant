import os
from unittest import IsolatedAsyncioTestCase, skipUnless
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models import Bot, BotSource, Document, User

TEST_DATABASE_URL = os.environ.get("FOLIO_TEST_DATABASE_URL")


@skipUnless(TEST_DATABASE_URL, "Requires a migrated PostgreSQL test database")
class BotSourceOwnershipTests(IsolatedAsyncioTestCase):
    async def test_source_links_require_both_records_to_belong_to_the_owner(self):
        engine = create_async_engine(TEST_DATABASE_URL)
        self.addAsyncCleanup(engine.dispose)

        # Closing this session rolls back the test fixtures.
        async with AsyncSession(engine) as db:
            first = User(
                email=f"{uuid4()}@example.com",
                full_name="First owner",
                hashed_password="unused-test-fixture",
            )
            second = User(
                email=f"{uuid4()}@example.com",
                full_name="Second owner",
                hashed_password="unused-test-fixture",
            )
            db.add_all([first, second])
            await db.flush()

            bot = Bot(user_id=first.id)
            owned_document = self.document_owned_by(first)
            other_document = self.document_owned_by(second)
            db.add_all([bot, owned_document, other_document])
            await db.flush()

            self.assertFalse(bot.is_enabled)
            self.assertFalse(bot.hosted_link_enabled)
            self.assertFalse(bot.widget_enabled)
            for owner_id, document_id, constraint in (
                (first.id, other_document.id, "fk_bot_sources_owned_document"),
                (second.id, other_document.id, "fk_bot_sources_owned_bot"),
            ):
                with self.assertRaisesRegex(IntegrityError, constraint):
                    async with db.begin_nested():
                        db.add(
                            BotSource(
                                user_id=owner_id, bot_id=bot.id, document_id=document_id
                            )
                        )
                        await db.flush()

            db.add(
                BotSource(
                    user_id=first.id, bot_id=bot.id, document_id=owned_document.id
                )
            )
            await db.flush()
            source_query = select(BotSource.document_id).where(
                BotSource.bot_id == bot.id
            )
            self.assertEqual(await db.scalar(source_query), owned_document.id)

            await db.delete(owned_document)
            await db.flush()
            self.assertIsNone(await db.scalar(source_query))

    @staticmethod
    def document_owned_by(user: User) -> Document:
        return Document(
            user_id=user.id,
            filename="fixture.pdf",
            original_name="fixture.pdf",
            mime_type="application/pdf",
            file_size=1,
            storage_path="fixture.pdf",
        )
