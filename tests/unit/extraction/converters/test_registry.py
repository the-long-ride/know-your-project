import pytest

from know_your_project.extraction.converters import DocumentConverters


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
