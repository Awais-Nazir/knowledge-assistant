import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from app.rag.grounding import grounded_answer
from app.rag.hybrid_retriever import PrivateDocumentScope, RetrievedChunk
from app.rag.pipeline import run_rag_pipeline


class AnswerQualityTests(IsolatedAsyncioTestCase):
    async def test_only_cited_passages_are_returned_and_numbers_follow_display_order(
        self,
    ):
        unused = RetrievedChunk(
            uuid4(),
            uuid4(),
            "An unrelated old policy.",
            {"original_name": "Policy.pdf", "page_number": 1},
            1.0,
        )
        used = RetrievedChunk(
            uuid4(),
            uuid4(),
            "Header. Meal allowance: 40 dollars per day. Other material.",
            {"original_name": "Policy [2026].pdf", "page_number": 2},
            1.0,
        )

        async def generate(**kwargs):
            yield json.dumps(
                {
                    "status": "answered",
                    "answer": "The daily meal allowance is **40 dollars**. [Source 2]",
                    "evidence": [
                        {"source": 2, "quote": "Meal allowance: 40 dollars per day."}
                    ],
                }
            )

        citations = []
        with (
            patch(
                "app.rag.pipeline.rank_chunks", AsyncMock(return_value=[unused, used])
            ),
            patch(
                "app.rag.pipeline.get_llm",
                return_value=SimpleNamespace(generate=generate),
            ),
        ):
            stream = await run_rag_pipeline(
                None,
                "Meal allowance?",
                scope=PrivateDocumentScope(uuid4()),
                citations=citations,
            )
            text = "".join([part async for part in stream])
        self.assertEqual(text, "The daily meal allowance is **40 dollars**. [Source 1]")
        self.assertEqual(len(citations), 1)
        self.assertEqual(citations[0]["page_number"], 2)
        self.assertEqual(citations[0]["document_name"], "Policy [2026].pdf")
        self.assertEqual(
            citations[0]["content_preview"], "Meal allowance: 40 dollars per day."
        )

    async def test_multilingual_and_multiline_answers_keep_verbatim_evidence(self):
        source = "The deadline is 14 days. The meal allowance is 40 dollars."
        for answer in [
            (
                "- Submit within 14 days. [Source 1]\n"
                "- The meal allowance is 40 dollars. [Source 1]"
            ),
            "درخواست 14 دن میں جمع کرائیں۔ [Source 1]",
            "14 din ke andar jama karain. [Source 1]",
        ]:

            async def generate(**kwargs):
                yield json.dumps(
                    {
                        "status": "answered",
                        "answer": answer,
                        "evidence": [
                            {
                                "source": 1,
                                "quote": source
                                if "\n" in answer
                                else "The deadline is 14 days.",
                            }
                        ],
                    }
                )

            result = await grounded_answer(
                SimpleNamespace(generate=generate), "", "", [source], "Not found."
            )
            self.assertEqual(result.text, answer)
            self.assertEqual(
                result.quotes,
                ((1, source if "\n" in answer else "The deadline is 14 days."),),
            )

    async def test_mismatched_quote_cannot_become_a_readable_answer(self):
        async def generate(**kwargs):
            yield json.dumps(
                {
                    "status": "answered",
                    "answer": "You have 90 days. [Source 1]",
                    "evidence": [{"source": 1, "quote": "The deadline is 90 days."}],
                }
            )

        result = await grounded_answer(
            SimpleNamespace(generate=generate),
            "",
            "",
            ["The deadline is 14 days."],
            "Not found.",
        )
        self.assertEqual(result.status, "unsupported")
        self.assertEqual(result.quotes, ())
