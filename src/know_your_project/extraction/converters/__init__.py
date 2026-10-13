import importlib.util
from collections.abc import Sequence
from typing import Protocol

from know_your_project.extraction.converters.redaction import Redactor, redact
from know_your_project.extraction.converters.suffixes import PDF_SUFFIXES, SPREADSHEET_SUFFIXES
from know_your_project.infrastructure.logging import audit


class DocumentConversionError(Exception):
    """The input is corrupt or unreadable, as opposed to merely unsupported."""


class DocumentConverter(Protocol):
    # Read-only so a converter can declare a narrower tuple type, e.g. tuple[str].
    @property
    def suffixes(self) -> tuple[str, ...]: ...  # lowercase, with the leading dot

    async def convert(self, data: bytes, name: str) -> str: ...


class DocumentConverters:
    """Routes a file to the converter that owns its suffix and redacts what comes back."""

    def __init__(
        self, converters: Sequence[DocumentConverter], redactor: Redactor | None = None
    ) -> None:
        self._converters = tuple(converters)
        self._redactor = redactor or Redactor()
        # Read once per file by the collectors, so built here rather than on each access.
        self.suffixes = tuple(
            suffix for converter in self._converters for suffix in converter.suffixes
        )

    def supports(self, name: str) -> bool:
        return self._find(name) is not None

    async def convert(self, data: bytes, name: str) -> str:
        converter = self._find(name)
        if converter is None:
            raise ValueError(f"No document converter for {name!r}")
        # Redact here, not per converter, so no converter can forget it.
        return self._redactor(await converter.convert(data, name))

    async def aclose(self) -> None:
        for converter in self._converters:
            aclose = getattr(converter, "aclose", None)
            if aclose is not None:
                await aclose()

    def _find(self, name: str) -> DocumentConverter | None:
        lowered = name.lower()
        for converter in self._converters:
            if lowered.endswith(converter.suffixes):
                return converter
        return None


def _installed(*modules: str) -> bool:
    return any(importlib.util.find_spec(module) is not None for module in modules)


def default_converters(
    *,
    base_url: str,
    api_key: str,
    vision_model: str,
    timeout_seconds: float,
    max_rows_per_sheet: int,
    convert_images: bool = True,
    redactor: Redactor | None = None,
) -> DocumentConverters:
    """Every converter whose library is installed.

    The libraries live in the optional `documents` extra, so a converter whose
    library (openpyxl, pypdf) is missing is skipped and reported, and its files stay
    ignored as before, rather than failing startup. Images need no library, only a
    vision model, so `convert_images` is what switches them off.
    """
    # Each converter module is imported inside its own branch: spreadsheet and pdf
    # import their library at module level, so importing them without the extra
    # installed would raise. (It would also be circular at the top of this file,
    # since they import DocumentConversionError from here.)
    converters: list[DocumentConverter] = []
    if _installed("openpyxl"):
        from know_your_project.extraction.converters.spreadsheet import SpreadsheetConverter

        converters.append(SpreadsheetConverter(max_rows_per_sheet=max_rows_per_sheet))
    else:
        _audit_unavailable(SPREADSHEET_SUFFIXES)
    # pypdf is the baseline backend and is imported unconditionally by the PDF
    # converter; Docling is an optional upgrade on top (OCR for scanned PDFs).
    if _installed("pypdf"):
        from know_your_project.extraction.converters.pdf import PdfConverter, docling_available

        converters.append(PdfConverter(use_docling=docling_available()))
    else:
        _audit_unavailable(PDF_SUFFIXES)
    if convert_images:
        from know_your_project.extraction.converters.image import ImageConverter

        converters.append(
            ImageConverter(
                base_url=base_url,
                api_key=api_key,
                model=vision_model,
                timeout_seconds=timeout_seconds,
            )
        )
    return DocumentConverters(converters, redactor)


def _audit_unavailable(suffixes: tuple[str, ...]) -> None:
    for suffix in suffixes:
        audit("document_converter_unavailable", suffix=suffix)


__all__ = [
    "DocumentConversionError",
    "DocumentConverter",
    "DocumentConverters",
    "Redactor",
    "default_converters",
    "redact",
]
