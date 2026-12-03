import io
import zlib
from zipfile import BadZipFile, ZipFile

from lxml import etree

PDF_MIME_TYPE = "application/pdf"
DOCX_MIME_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)
DOCUMENT_TYPES = {".pdf": PDF_MIME_TYPE, ".docx": DOCX_MIME_TYPE, ".txt": "text/plain"}
CHARACTERS_PER_PAGE = 3000


def _word_text(content: bytes) -> str:
    # Read only the main document. Never unpack attachments or follow relationships.
    try:
        with ZipFile(io.BytesIO(content)) as archive:

            def xml_part(name: str, limit: int):
                info = archive.getinfo(name)
                if info.file_size > limit or info.flag_bits & 1:
                    raise ValueError("This Word document is too large or encrypted.")
                parser = etree.XMLParser(resolve_entities=False, no_network=True)
                root = etree.fromstring(archive.read(info), parser)
                if root.getroottree().docinfo.doctype:
                    raise ValueError(
                        "This Word document contains an unsupported XML declaration."
                    )
                return root

            types = xml_part("[Content_Types].xml", 512 * 1024)
            main_type = DOCX_MIME_TYPE + ".main+xml"
            if not any(
                part.get("PartName") == "/word/document.xml"
                and part.get("ContentType") == main_type
                for part in types
            ):
                raise ValueError("Save the document as a standard Word (.docx) file.")
            root = xml_part("word/document.xml", 12 * 1024 * 1024)
            ns = etree.QName(root).namespace
            if (
                ns
                not in (
                    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
                    "http://purl.oclc.org/ooxml/wordprocessingml/main",
                )
                or root.tag != f"{{{ns}}}document"
            ):
                raise ValueError("This Word document could not be read.")
            body = root.find(f"{{{ns}}}body")
            if body is None:
                raise ValueError("This Word document has no body.")
            text_tag = f"{{{ns}}}t"
            paragraph_tag = f"{{{ns}}}p"
            spaces = {f"{{{ns}}}{tag}" for tag in ("tab", "br", "cr")}
            pieces = []
            for node in body.iter():
                if node.tag == text_tag:
                    pieces.append(node.text or "")
                elif node.tag == paragraph_tag and pieces:
                    pieces.append("\n")
                elif node.tag in spaces:
                    pieces.append(" ")
            return "".join(pieces)
    except (
        BadZipFile,
        KeyError,
        etree.XMLSyntaxError,
        OSError,
        RuntimeError,
        EOFError,
        zlib.error,
    ) as exc:
        raise ValueError("This Word document could not be read.") from exc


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
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError("Save the text file using UTF-8 encoding.") from exc
        if any(ord(char) < 32 and char not in "\t\r\n\f" for char in text):
            raise ValueError("Upload a plain text (.txt) document.")
        return [(None, text)]
    if mime_type == DOCX_MIME_TYPE:
        return [(None, _word_text(content))]
    raise ValueError("Unsupported document format")


def extract_text_from_file(content: bytes, mime_type: str) -> str:
    return "\n\n".join(text for _, text in extract_sections(content, mime_type))
