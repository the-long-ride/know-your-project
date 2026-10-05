import importlib.util
import sys

import pytest

from know_your_project.extraction.converters import DocumentConverters, default_converters
from know_your_project.infrastructure.logging import (
    add_audit_listener,
    remove_audit_listener,
)


class _FakeConverter:
    suffixes = (".xlsx",)

    def __init__(self, output: str = "ola@example.no") -> None:
        self._output = output
        self.closed = False

    async def convert(self, data: bytes, name: str) -> str:
        return self._output

    async def aclose(self) -> None:
        self.closed = True


def test_supports_is_case_insensitive() -> None:
    converters = DocumentConverters([_FakeConverter()])
    assert converters.supports("Budget.XLSX") is True
    assert converters.supports("a.csv") is False


def test_suffixes_lists_every_converter_suffix() -> None:
    assert DocumentConverters([_FakeConverter()]).suffixes == (".xlsx",)


async def test_convert_redacts_output() -> None:
    converters = DocumentConverters([_FakeConverter()])
    assert await converters.convert(b"", "budget.xlsx") == "[email]"


async def test_convert_unsupported_raises_value_error() -> None:
    converters = DocumentConverters([_FakeConverter()])
    with pytest.raises(ValueError):
        await converters.convert(b"", "notes.csv")


async def test_aclose_closes_converters_that_support_it() -> None:
    fake = _FakeConverter()
    await DocumentConverters([fake]).aclose()
    assert fake.closed is True


def _defaults() -> DocumentConverters:
    return default_converters(
        base_url="http://llm/v1",
        api_key="local",
        vision_model="vision",
        timeout_seconds=30,
        max_rows_per_sheet=500,
    )


def _block_library(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """Make `names` neither findable nor importable, as in an install without the extra."""
    real = importlib.util.find_spec

    def find_spec(name: str, package: str | None = None) -> object:
        return None if name in names else real(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", find_spec)
    for name in names:
        monkeypatch.setitem(sys.modules, name, None)
    # Already-imported converter modules would hide a missing library; force the
    # import to be attempted again.
    for module in ("spreadsheet", "pdf"):
        monkeypatch.delitem(
            sys.modules, f"know_your_project.extraction.converters.{module}", raising=False
        )


def _build_recording_audit() -> tuple[DocumentConverters, list[tuple[str, dict[str, object]]]]:
    events: list[tuple[str, dict[str, object]]] = []

    def listener(event: str, fields: dict[str, object]) -> None:
        events.append((event, fields))

    add_audit_listener(listener)
    try:
        return _defaults(), events
    finally:
        remove_audit_listener(listener)


async def test_default_converters_include_every_format_when_libraries_are_installed() -> None:
    converters = _defaults()
    try:
        assert {".xlsx", ".pdf", ".png"} <= set(converters.suffixes)
    finally:
        await converters.aclose()


async def test_images_can_be_switched_off() -> None:
    converters = default_converters(
        base_url="http://llm/v1",
        api_key="local",
        vision_model="vision",
        timeout_seconds=30,
        max_rows_per_sheet=500,
        convert_images=False,
    )
    try:
        assert not converters.supports("shot.png")
        assert converters.supports("sheet.xlsx")
    finally:
        await converters.aclose()


async def test_suffix_constants_match_the_converter_classes() -> None:
    # The registry reads the constants because a converter's module cannot be imported
    # when its library is missing; the classes must not drift from them.
    from know_your_project.extraction.converters import suffixes
    from know_your_project.extraction.converters.image import ImageConverter
    from know_your_project.extraction.converters.pdf import PdfConverter
    from know_your_project.extraction.converters.spreadsheet import SpreadsheetConverter

    assert SpreadsheetConverter.suffixes == suffixes.SPREADSHEET_SUFFIXES
    assert PdfConverter.suffixes == suffixes.PDF_SUFFIXES
    assert ImageConverter.suffixes == suffixes.IMAGE_SUFFIXES


async def test_default_converters_skips_spreadsheet_without_openpyxl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_library(monkeypatch, "openpyxl")

    converters, events = _build_recording_audit()
    try:
        assert ".xlsx" not in converters.suffixes
        assert {".pdf", ".png", ".jpg", ".jpeg"} <= set(converters.suffixes)
        assert ("document_converter_unavailable", {"suffix": ".xlsx"}) in events
    finally:
        await converters.aclose()


async def test_default_converters_skips_pdf_without_pypdf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_library(monkeypatch, "pypdf")

    converters, events = _build_recording_audit()
    try:
        assert ".pdf" not in converters.suffixes
        assert {".xlsx", ".png", ".jpg", ".jpeg"} <= set(converters.suffixes)
        assert ("document_converter_unavailable", {"suffix": ".pdf"}) in events
    finally:
        await converters.aclose()


async def test_pdf_guard_follows_pypdf_not_docling(monkeypatch: pytest.MonkeyPatch) -> None:
    """The PDF converter imports pypdf unconditionally, so Docling alone is not enough."""
    _block_library(monkeypatch, "pypdf")
    blocked_find_spec = importlib.util.find_spec

    def docling_present(name: str, package: str | None = None) -> object:
        return object() if name == "docling" else blocked_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", docling_present)

    converters, _ = _build_recording_audit()
    try:
        assert ".pdf" not in converters.suffixes
    finally:
        await converters.aclose()


async def test_default_converters_keep_only_images_when_the_extra_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_library(monkeypatch, "openpyxl", "pypdf", "docling")

    converters, _ = _build_recording_audit()
    try:
        assert set(converters.suffixes) == {".png", ".jpg", ".jpeg"}
    finally:
        await converters.aclose()
