"""Isolated PDF rendering and local English/Urdu text recognition."""

import json
import os
import sys


def main() -> None:
    if os.name == "posix":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (60, 60))
        resource.setrlimit(resource.RLIMIT_FSIZE, (32 * 1024 * 1024,) * 2)
    import pypdfium2
    import pytesseract

    limit = int(sys.argv[1])
    content = sys.stdin.buffer.read(11 * 1024 * 1024)
    pdf = pypdfium2.PdfDocument(content)
    try:
        if not 1 <= len(pdf) <= limit:
            raise ValueError("OCR page limit")
        result = []
        total = 0
        for index in range(len(pdf)):
            page = pdf[index]
            try:
                textpage = page.get_textpage()
                try:
                    text = textpage.get_text_range()
                finally:
                    textpage.close()
                if len(text.strip()) < 20:
                    width, height = page.get_size()
                    if min(width, height) <= 0:
                        raise ValueError("Invalid page size")
                    scale = min(2.0, 1600 / max(width, height))
                    bitmap = page.render(scale=scale)
                    try:
                        image = bitmap.to_pil()
                        try:
                            text = pytesseract.image_to_string(
                                image, lang="eng+urd", config="--psm 6", timeout=12
                            )
                        finally:
                            image.close()
                    finally:
                        bitmap.close()
                total += len(text)
                if total > 60_000:
                    raise ValueError("OCR text limit")
                result.append([index + 1, text])
            finally:
                page.close()
        print(json.dumps(result))
    finally:
        pdf.close()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(1)
