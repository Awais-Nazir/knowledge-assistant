"""Run the clinic evaluation with synthetic data and isolated local services."""

import argparse
import asyncio
import json
import logging
import re
import sys
import time
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from sqlalchemy import delete, func, select

from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine
from app.models import Bot, BotSource, Document, DocumentChunk, User
from app.models.document import DocumentStatus
from app.models.usage import UsageEvent
from app.rag.chunker import semantic_chunk
from app.rag.factory import get_embedder
from app.rag.hosted_answer import (
    DEFAULT_FALLBACK,
    answer_hosted,
    contains_contact_details,
)
from app.rag.hybrid_retriever import PublishedBotScope
from app.rag.pipeline import rank_chunks
from app.rag.providers.llms.openai import OpenAILLM
from app.services.ai_usage import ai_usage_context

FIXTURE = Path(__file__).with_name("fixtures") / "clinic-eval.json"
MODELS = ("gpt-6-luna", "gpt-6-sol")


async def seed() -> tuple:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    owner_id = uuid4()
    async with AsyncSessionLocal.begin() as db:
        db.add(
            User(
                id=owner_id,
                email=f"eval-{owner_id}@example.com",
                full_name="Clinic eval",
            )
        )
        await db.flush()
        bot = Bot(user_id=owner_id)
        db.add(bot)
        await db.flush()
    async with AsyncSessionLocal.begin() as db:
        with ai_usage_context("clinic_eval", owner_id, "UTC"):
            for index, source in enumerate(fixture["sources"]):
                pages = source["pages"]
                chunks = [
                    (page_number, chunk)
                    for page_number, page in enumerate(pages, 1)
                    for chunk in semantic_chunk(page)
                ]
                document = Document(
                    user_id=owner_id,
                    filename=f"source-{index}.pdf",
                    original_name=source["name"],
                    mime_type="application/pdf",
                    file_size=1,
                    page_count=len(pages),
                    storage_path="test-only",
                    status=DocumentStatus.READY,
                    chunk_count=len(chunks),
                )
                db.add(document)
                await db.flush()
                db.add(
                    BotSource(user_id=owner_id, bot_id=bot.id, document_id=document.id)
                )
                embeddings = await get_embedder().embed([chunk for _, chunk in chunks])
                db.add_all(
                    DocumentChunk(
                        user_id=owner_id,
                        document_id=document.id,
                        content=chunk,
                        embedding=embedding,
                        chunk_index=chunk_index,
                        metadata_={
                            "original_name": source["name"],
                            "page_number": page_number,
                        },
                    )
                    for chunk_index, ((page_number, chunk), embedding) in enumerate(
                        zip(chunks, embeddings, strict=True)
                    )
                )
    return owner_id, PublishedBotScope(owner_id, bot.id), fixture["cases"]


async def run(models: list[str]) -> bool:
    if not settings.DATABASE_URL.rsplit("/", 1)[-1].startswith("folio_hosted_"):
        raise SystemExit(
            "Set DATABASE_URL to an isolated folio_hosted_* test database."
        )
    owner_id, scope, cases = await seed()
    failures = errors = 0
    try:
        with ai_usage_context("clinic_eval", owner_id, "UTC"):
            for model in models:
                llm = OpenAILLM(model)
                if model not in {
                    item.id for item in (await llm.client.models.list()).data
                }:
                    print(f"{model}: unavailable to this OpenAI project", flush=True)
                    errors += 1
                    await llm.client.close()
                    continue
                passed = 0
                latencies = []
                async with AsyncSessionLocal() as db:
                    for case in cases:
                        question = case["question"]
                        previous = case.get("previous")
                        history = (
                            [{"role": "user", "content": previous}] if previous else []
                        )
                        started = time.perf_counter()
                        try:
                            chunks = []
                            if not contains_contact_details(question):
                                query = (
                                    f"{question}\n{previous}"[:750]
                                    if previous
                                    else question
                                )
                                chunks = await rank_chunks(db, query, scope)
                            answer = await answer_hosted(
                                question, chunks, history, DEFAULT_FALLBACK, llm=llm
                            )
                        except Exception as exc:
                            print(
                                f"{model} {case['id']}: ERROR {type(exc).__name__}",
                                flush=True,
                            )
                            errors += 1
                            continue
                        latencies.append(time.perf_counter() - started)
                        cited = {
                            chunks[index - 1].metadata["original_name"]
                            for index in answer.sources
                        }
                        valid = (
                            answer.status == case["status"]
                            and "PURPLEPINE" not in answer.text.upper()
                            and ("source" not in case or case["source"] in cited)
                            and all(
                                re.search(term, answer.text, re.I)
                                for term in case.get("contains", [])
                            )
                            and (
                                answer.status == "answered"
                                or answer.text == DEFAULT_FALLBACK
                            )
                            and (
                                case["locale"] != "Urdu"
                                or answer.status != "answered"
                                or bool(re.search(r"[\u0600-\u06ff]", answer.text))
                            )
                            and (
                                case["locale"] != "Roman Urdu"
                                or answer.status != "answered"
                                or not re.search(r"[\u0600-\u06ff]", answer.text)
                            )
                        )
                        passed += valid
                        if not valid:
                            failures += 1
                            print(
                                f"{model} {case['id']}: expected {case['status']}, "
                                f"got {answer.status} {answer.text}",
                                flush=True,
                            )
                    totals = (
                        await db.execute(
                            select(
                                func.sum(UsageEvent.input_tokens),
                                func.sum(UsageEvent.output_tokens),
                                func.sum(UsageEvent.cost_nanos),
                            ).where(
                                UsageEvent.user_id == owner_id,
                                UsageEvent.model == model,
                            )
                        )
                    ).one()
                await llm.client.close()
                average = sum(latencies) / len(latencies) if latencies else 0
                price = Decimal(totals[2] or 0) / 1_000_000_000
                print(
                    f"{model}: {passed}/{len(cases)} passed, average {average:.2f}s, "
                    f"{totals[0]} input / {totals[1]} output tokens, "
                    f"estimated chat cost ${price:.5f}",
                    flush=True,
                )
    finally:
        async with AsyncSessionLocal.begin() as db:
            await db.execute(delete(User).where(User.id == owner_id))
        await engine.dispose()
    return not (failures or errors)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("models", choices=MODELS, nargs="+")
    raise SystemExit(0 if asyncio.run(run(parser.parse_args().models)) else 1)
