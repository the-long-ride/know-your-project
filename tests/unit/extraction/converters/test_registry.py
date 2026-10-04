import importlib.util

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


def _without(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    real = importlib.util.find_spec

    def find_spec(name: str, package: str | None = None) -> object:
        return None if name in names else real(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", find_spec)


def test_default_converters_include_every_format_when_libraries_are_installed() -> None:
    assert {".xlsx", ".pdf", ".png"} <= set(_defaults().suffixes)


def test_default_converters_skips_missing_libraries(monkeypatch: pytest.MonkeyPatch) -> None:
    _without(monkeypatch, "openpyxl")
    events: list[tuple[str, dict[str, object]]] = []

    def listener(event: str, fields: dict[str, object]) -> None:
        events.append((event, fields))

    add_audit_listener(listener)
    try:
        converters = _defaults()
    finally:
        remove_audit_listener(listener)

    assert ".xlsx" not in converters.suffixes
    assert ".pdf" in converters.suffixes
    assert ("document_converter_unavailable", {"suffix": ".xlsx"}) in events


def test_default_converters_skips_pdf_without_docling_or_pypdf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _without(monkeypatch, "docling", "pypdf")
    assert ".pdf" not in _defaults().suffixes
