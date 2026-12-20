import shutil
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.core.config import settings
from app.core.error_reporting import report_error
from app.core.exceptions import AppException
from app.core.plans import FREE_LIMITS, MAX_QUESTION_LENGTH
from app.core.rate_limit import rate_limit
from app.core.sse import encode_event
from app.rag.factory import get_llm
from app.rag.grounding import (
    GroundedAnswer,
    asks_for_model_instructions,
    grounded_answer,
)
from app.rag.hybrid_retriever import RetrievedChunk
from app.rag.prompt_builder import build_prompt
from app.services.ai_usage import ai_usage_context
from app.services.email import email_ready

router = APIRouter()
SAMPLE_DOCUMENTS = [
    {
        "name": "Travel policy — January",
        "text": (
            "Fictional policy, effective 1 January 2027. "
            "The hotel cap is $150 per night. "
            "Employees submit expense claims within 30 days. "
            "Manager approval is required for trips over $1,000. "
            "The meal allowance is $40 per day."
        ),
    },
    {
        "name": "Travel policy — April",
        "text": (
            "Fictional policy, effective 1 April 2027, superseding the January policy. "
            "The hotel cap is $180 per night. "
            "Employees submit expense claims within 14 days. "
            "Manager approval is required for trips over $800. "
            "The meal allowance remains $40 per day. "
            "This policy does not specify airfare class."
        ),
    },
]


@router.get("/product-info")
async def product_info():
    from app.services.subscriptions import plan_catalog

    return {
        "plans": plan_catalog(),
        "trial_days": 14,
        "trial_questions": 100,
        "new_signup_trials": settings.NEW_SIGNUP_TRIALS,
        "max_upload_size_mb": FREE_LIMITS.pdf_size_mb,
        "max_pdf_pages": FREE_LIMITS.stored_pdf_pages,
        "max_documents": FREE_LIMITS.stored_pdf_pages,
        "max_uploads_per_day": FREE_LIMITS.uploads_per_day,
        "max_messages_per_day": FREE_LIMITS.messages_per_day,
        "max_document_chunks": settings.MAX_DOCUMENT_CHUNKS,
        "formats": ["PDF", "DOCX", "TXT"],
        "ocr_supported": settings.ENABLE_OCR and bool(shutil.which("tesseract")),
        "ocr_max_pages": min(FREE_LIMITS.ocr_pages, settings.OCR_MAX_PAGES),
        "pricing": settings.PRICING_DESCRIPTION,
        "answer_provider": settings.LLM_PROVIDER,
        "embedding_provider": settings.EMBEDDER_PROVIDER,
        "password_recovery_available": (
            settings.AUTH_PROVIDER in {"legacy", "owned"} and email_ready("auth")
        ),
        "support_email": settings.SUPPORT_EMAIL or None,
        "demo_questions_per_hour": 10 if settings.ENABLE_LIVE_PUBLIC_DEMO else 0,
        "sample_documents": SAMPLE_DOCUMENTS,
    }


class DemoRequest(BaseModel):
    message: str = Field(min_length=1, max_length=MAX_QUESTION_LENGTH)


@router.post("/demo")
async def demo(data: DemoRequest, request: Request):
    if not settings.ENABLE_LIVE_PUBLIC_DEMO:
        raise AppException(
            "Try the sample chat on the Folio homepage.", 404, "LIVE_DEMO_DISABLED"
        )
    await rate_limit(
        "folio-demo", request.client.host if request.client else "unknown", 10, 3600
    )
    chunks = [
        RetrievedChunk(
            uuid.UUID(int=i),
            uuid.UUID(int=i),
            doc["text"],
            {"original_name": doc["name"]},
            1.0,
        )
        for i, doc in enumerate(SAMPLE_DOCUMENTS, 1)
    ]
    system, prompt = build_prompt(data.message, chunks)

    async def events():
        try:
            fallback = "I couldn't find that information in the sample documents."
            with ai_usage_context("public_demo"):
                if asks_for_model_instructions(data.message):
                    answer = GroundedAnswer("unsupported", fallback)
                else:
                    answer = await grounded_answer(
                        get_llm(), system, prompt, [c.content for c in chunks], fallback
                    )
            yield encode_event(
                {
                    "type": "sources",
                    "citations": [
                        {
                            "chunk_id": str(c.chunk_id),
                            "document_name": c.metadata["original_name"],
                            "page_number": None,
                            "content_preview": c.content,
                        }
                        for c in chunks
                        if answer.status == "answered"
                    ],
                }
            )
            yield encode_event({"type": "token", "content": answer.text})
            yield encode_event({"type": "done"})
        except Exception as exc:
            report_error("chat.public_demo", exc)
            yield encode_event(
                {
                    "type": "error",
                    "message": (
                        "The sample answer could not be completed. Please try again."
                    ),
                }
            )

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
