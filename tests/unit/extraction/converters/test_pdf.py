import sys
from types import ModuleType, SimpleNamespace

import pytest

from know_your_project.extraction.converters import DocumentConversionError, pdf
from know_your_project.extraction.converters.pdf import PdfConverter, docling_available

_NO_TEXT_NOTE = "(no extractable text: scanned PDF; enable Docling OCR via the documents extra)"


def _pdf(pages: list[str]) -> bytes:
    """Build a PDF with one page per string and a correct xref table."""
    first_page = 4  # objects 1-3 are catalog, page tree and font
    kids = " ".join(f"{first_page + 2 * index} 0 R" for index in range(len(pages)))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for index, text in enumerate(pages):
        content_id = first_page + 2 * index + 1
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode() if text else b""
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode()
        )
        objects.append(
            f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream"
        )

    body = b"%PDF-1.4\n"
    offsets: list[int] = []
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(body))
        body += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref_at = len(body)
    body += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    body += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    body += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n"
    ).encode()
    return body


def _minimal_pdf(text: str) -> bytes:
    return _pdf([text])


async def test_text_pdf_renders_pages() -> None:
    text = await PdfConverter(use_docling=False).convert(_minimal_pdf("Retry policy"), "a.pdf")

    assert "## Page 1" in text
    assert "Retry policy" in text


async def test_pdf_without_text_layer_returns_note(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(pdf, "audit", lambda event, **f: events.append((event, f)))

    text = await PdfConverter(use_docling=False).convert(_minimal_pdf(""), "scan.pdf")

    assert text == _NO_TEXT_NOTE
    # File names can contain personal names, so the audit event carries none.
    assert events == [("pdf_no_text", {})]


async def test_corrupt_pdf_raises_conversion_error() -> None:
    with pytest.raises(DocumentConversionError):
        await PdfConverter(use_docling=False).convert(b"%PDF-garbage", "bad.pdf")


async def test_pages_beyond_cap_are_noted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pdf, "_MAX_PAGES", 2)

    text = await PdfConverter(use_docling=False).convert(
        _pdf(["One", "Two", "Three", "Four", "Five"]), "long.pdf"
    )

    assert "## Page 2" in text
    assert "Three" not in text
    assert text.endswith("(3 more pages not shown)")


async def test_docling_path_is_used_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PdfConverter, "_docling_markdown", lambda self, data, name: "# Docling")

    text = await PdfConverter(use_docling=True).convert(_minimal_pdf("ignored"), "a.pdf")

    assert text == "# Docling"


async def test_docling_failure_is_mapped_to_conversion_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(self: PdfConverter, data: bytes, name: str) -> str:
        raise RuntimeError("model crashed")

    monkeypatch.setattr(PdfConverter, "_docling_markdown", fail)

    with pytest.raises(DocumentConversionError):
        await PdfConverter(use_docling=True).convert(_minimal_pdf("x"), "a.pdf")


async def test_docling_models_are_loaded_once_for_many_pdfs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[object] = []

    class FakeDocument:
        def export_to_markdown(self) -> str:
            return "# Docling"

    class FakeDoclingConverter:
        def __init__(self) -> None:
            built.append(self)

        def convert(self, stream: object) -> SimpleNamespace:
            return SimpleNamespace(document=FakeDocument())

    base_models = ModuleType("docling.datamodel.base_models")
    base_models.DocumentStream = lambda name, stream: object()  # type: ignore[attr-defined]
    document_converter = ModuleType("docling.document_converter")
    document_converter.DocumentConverter = FakeDoclingConverter  # type: ignore[attr-defined]
    datamodel = ModuleType("docling.datamodel")
    datamodel.base_models = base_models  # type: ignore[attr-defined]
    package = ModuleType("docling")
    package.datamodel = datamodel  # type: ignore[attr-defined]
    package.document_converter = document_converter  # type: ignore[attr-defined]
    for module_name, module in {
        "docling": package,
        "docling.datamodel": datamodel,
        "docling.datamodel.base_models": base_models,
        "docling.document_converter": document_converter,
    }.items():
        monkeypatch.setitem(sys.modules, module_name, module)

    converter = PdfConverter(use_docling=True)
    for _ in range(3):
        assert await converter.convert(b"%PDF", "a.pdf") == "# Docling"

    assert len(built) == 1


def test_docling_available_reports_a_bool() -> None:
    assert isinstance(docling_available(), bool)
