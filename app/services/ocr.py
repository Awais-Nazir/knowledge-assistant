"""Run OCR in a separate, bounded process. The worker does not call an OCR API."""

import json
import os
import signal
import subprocess
import sys

from app.core.config import settings


def extract_ocr_sections(content: bytes) -> list[tuple[int, str]]:
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.services.ocr_worker", str(settings.OCR_MAX_PAGES)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name == "posix",
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
    )
    try:
        output, _ = proc.communicate(content, timeout=90)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
        proc.communicate()
        raise ValueError(
            "Text recognition took too long. Try fewer or clearer pages."
        ) from None
    if proc.returncode or len(output) > 300_000:
        raise ValueError(
            "Text recognition failed. Upload a clearer text-based document."
        )
    try:
        sections = json.loads(output)
        if (
            not isinstance(sections, list)
            or not 1 <= len(sections) <= settings.OCR_MAX_PAGES
            or any(
                not isinstance(row, list)
                or len(row) != 2
                or type(row[0]) is not int
                or row[0] != i + 1
                or not isinstance(row[1], str)
                for i, row in enumerate(sections)
            )
            or sum(len(row[1]) for row in sections) > 60_000
            or not any(row[1].strip() for row in sections)
        ):
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError(
            "No reliable text was found. Upload a clearer document."
        ) from None
    return [(page, text) for page, text in sections]
