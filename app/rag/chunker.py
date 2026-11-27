import io


def semantic_chunk(
    text: str, max_chunk_size: int = 512, overlap: int = 50
) -> list[str]:
    if max_chunk_size < 1 or not 0 <= overlap < max_chunk_size:
        raise ValueError("Invalid chunk size or overlap")
    text = text.strip()
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + max_chunk_size, len(text))
        if end < len(text):
            boundary = max(
                text.rfind("\n", start + max_chunk_size // 2, end),
                text.rfind(" ", start + max_chunk_size // 2, end),
            )
            if boundary > start:
                end = boundary
        part = text[start:end].strip()
        if part:
            chunks.append(part)
        if end == len(text):
            break
        start = max(start + 1, end - overlap)
    return chunks


def extract_sections(
    content: bytes, mime_type: str, max_pdf_pages: int = 500
) -> list[tuple[int | None, str]]:
    if mime_type == "application/pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted:
            raise ValueError(
                "Password-protected PDFs are not supported. Upload an unlocked copy."
            )
        if len(reader.pages) > max_pdf_pages:
            raise ValueError(f"PDF exceeds the {max_pdf_pages}-page limit.")
        return [
            (number, page.extract_text() or "")
            for number, page in enumerate(reader.pages, 1)
        ]
    if mime_type == "text/plain":
        return [(None, content.decode("utf-8", errors="replace"))]
    if "wordprocessingml" in mime_type:
        from docx import Document

        document = Document(io.BytesIO(content))
        paragraphs = [p.text for p in document.paragraphs if p.text.strip()]
        for table in document.tables:
            paragraphs.extend(
                " | ".join(cell.text for cell in row.cells) for row in table.rows
            )
        return [(None, "\n\n".join(paragraphs))]
    raise ValueError("Unsupported document format")


def extract_text_from_file(content: bytes, mime_type: str) -> str:
    return "\n\n".join(text for _, text in extract_sections(content, mime_type))
