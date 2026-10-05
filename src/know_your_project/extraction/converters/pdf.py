import asyncio
import importlib.util
import threading
from io import BytesIO
from typing import Any

from pypdf import PdfReader

from know_your_project.extraction.converters import DocumentConversionError
from know_your_project.extraction.converters.suffixes import PDF_SUFFIXES
from know_your_project.infrastructure.logging import audit

_NO_TEXT_NOTE = "(no extractable text: scanned PDF; enable Docling OCR via the documents extra)"

# Untrusted PDFs can have thousands of pages; to_thread work cannot be cancelled once
# started, so bound how much is extracted.
_MAX_PAGES = 200


def docling_available() -> bool:
    return importlib.util.find_spec("docling") is not None


def _pypdf_markdown(data: bytes) -> str:
    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted:
        raise DocumentConversionError("PDF is encrypted")
    total = len(reader.pages)
    sections: list[str] = []
    for number in range(min(total, _MAX_PAGES)):
        text = (reader.pages[number].extract_text() or "").strip()
        # A page without a text layer would only add an empty heading.
        if text:
            sections.append(f"## Page {number + 1}\n\n{text}")
    if sections and total > _MAX_PAGES:
        sections.append(f"({total - _MAX_PAGES} more pages not shown)")
    return "\n\n".join(sections)


class PdfConverter:
    suffixes = PDF_SUFFIXES

    def __init__(self, *, use_docling: bool) -> None:
        self._use_docling = use_docling
        self._docling: Any = None
        self._docling_lock = threading.Lock()

    def _docling_converter(self) -> Any:
        # Built once: constructing it loads the layout and OCR models, which costs
        # seconds per PDF. Conversions run in worker threads, hence the lock.
        with self._docling_lock:
            if self._docling is None:
                import docling.document_converter as converter  # type: ignore[import-not-found,unused-ignore]

                self._docling = converter.DocumentConverter()
            return self._docling

    async def convert(self, data: bytes, name: str) -> str:
        try:
            text = await asyncio.to_thread(self._convert, data, name)
        except DocumentConversionError:
            raise
        except Exception as error:  # pypdf and Docling raise many unrelated types
            raise DocumentConversionError(f"Cannot read PDF {name!r}: {error}") from error
        if not text.strip():
            audit("pdf_no_text")
            return _NO_TEXT_NOTE
        return text

    def _convert(self, data: bytes, name: str) -> str:
        if self._use_docling:
            return self._docling_markdown(data, name)
        return _pypdf_markdown(data)

    def _docling_markdown(self, data: bytes, name: str) -> str:
        # Imported here so the heavy optional dependency loads only when Docling is enabled.
        # unused-ignore: the ignore is needed only where the optional extra is not installed.
        import docling.datamodel.base_models as models  # type: ignore[import-not-found,unused-ignore]

        stream = models.DocumentStream(name=name, stream=BytesIO(data))
        result = self._docling_converter().convert(stream)
        return str(result.document.export_to_markdown())
